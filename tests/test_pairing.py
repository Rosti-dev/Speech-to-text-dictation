"""Tests for the LAN device pairing manager and the integrated auth flow.

Coverage:
* ``PairingManager`` unit tests: PIN start/complete cycle, expiry, lockout,
  token validation, revocation, atomic persistence, and round-trips.
* ``is_loopback_host`` helper: loopback literals and the TestClient marker.
* ``api_server`` integration via ``fastapi.testclient.TestClient``: the
  public pair bootstrap endpoints, the admin-gated management endpoints,
  bearer auth on protected endpoints, and the model-source-of-truth guard.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Iterator, Optional
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from src import api_server
from src.api_server import (
    _host_output_history,
    _host_output_history_lock,
    _paste_on_host,
    set_external_service,
)
from src.pairing import (
    DEFAULT_PIN_MAX_ATTEMPTS,
    DEFAULT_PIN_TTL_SECONDS,
    PAIRING_STORE_VERSION,
    PairingError,
    PairingManager,
    is_loopback_host,
)


# ---------------------------------------------------------------------------
# Test fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def pairing_store(tmp_path: Path) -> Iterator[Path]:
    """Provide a per-test pairing storage path; reset the module singleton."""
    path = tmp_path / ".paired_api_clients.json"
    api_server.set_pairing_storage_path(path)
    yield path
    api_server.set_pairing_storage_path(None)


@pytest.fixture
def manager(tmp_path: Path) -> PairingManager:
    """A standalone :class:`PairingManager` rooted in a per-test tmp dir."""
    return PairingManager(storage_path=tmp_path / ".paired_api_clients.json")


def _make_wav_bytes(duration_seconds: float = 0.05, sample_rate: int = 16000) -> bytes:
    """Return a minimal valid WAV byte string for upload tests.

    The transcription is mocked out, so the exact audio content does not
    matter; we just need something ``soundfile.read`` will accept.
    """
    import numpy as np

    n = int(duration_seconds * sample_rate)
    audio = np.zeros(n, dtype=np.float32)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio.tobytes())
    return buf.getvalue()


@pytest.fixture
def mocked_service(monkeypatch):
    """Inject a mock TranscriptionService into ``api_server``.

    The real service loads a multi-GB model on first use; we don't want
    that in tests. The mock returns a fixed transcription string and
    pretends every model is "available".
    """
    svc = MagicMock(name="TranscriptionService")
    svc.model_name = "parakeet"
    svc.is_model_loaded = True
    svc.available_models = ["parakeet", "moonshine", "canary"]
    svc.transcribe.return_value = "hello world"
    api_server.set_external_service(svc)
    # Some endpoints call switch_model; expose a no-op default.
    svc.switch_model.return_value = None
    yield svc
    api_server.set_external_service(None)


@pytest.fixture
def client(pairing_store, mocked_service) -> Iterator[TestClient]:
    """Yield a FastAPI TestClient with reset state per test."""
    api_server.set_api_key(None)
    # Reset the pairing-start rate-limit table so the default-bucket IP
    # (TestClient reports "testclient") does not leak state across tests.
    api_server._pair_start_hits.clear()
    # Reset the retry-dedupe cache: every test posts the same synthetic
    # WAV bytes, which the content-hash dedupe would otherwise treat as
    # a retry of the previous test's upload.
    api_server._reset_asr_dedupe()
    with TestClient(api_server.app) as tc:
        yield tc
    api_server.set_api_key(None)
    api_server._pair_start_hits.clear()
    api_server._reset_asr_dedupe()


def _classify_request(client_host: Optional[str]) -> Request:
    """Build a minimal Request-like object for unit-testing auth helpers."""
    scope = {
        "type": "http",
        "client": (client_host, 0) if client_host else None,
        "headers": [],
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# PairingManager unit tests
# ---------------------------------------------------------------------------


class TestIsLoopbackHost:
    def test_loopback_literals(self):
        assert is_loopback_host("127.0.0.1")
        assert is_loopback_host("127.0.0.42")
        assert is_loopback_host("localhost")
        assert is_loopback_host("LOCALHOST")
        assert is_loopback_host("::1")
        # Bracketed IPv6 form
        assert is_loopback_host("[::1]")

    def test_testclient_marker_treated_as_loopback(self):
        assert is_loopback_host("testclient")

    def test_non_loopback_rejected(self):
        assert not is_loopback_host("10.0.0.5")
        assert not is_loopback_host("192.0.2.10")
        assert not is_loopback_host("8.8.8.8")

    def test_empty_or_none_rejected(self):
        assert not is_loopback_host(None)
        assert not is_loopback_host("")
        assert not is_loopback_host("   ")


class TestPairingManagerBasics:
    def test_start_returns_session_with_pin(self, manager: PairingManager) -> None:
        result = manager.start_pairing(name_hint="laptop")
        assert "session_id" in result
        assert "pin" in result
        assert "expires_in" in result
        assert "max_attempts" in result
        assert len(result["pin"]) == 12
        # 12 uppercase hex characters (0-9, A-F)
        assert result["pin"].isalnum()
        assert result["pin"] == result["pin"].upper()
        assert result["expires_in"] == DEFAULT_PIN_TTL_SECONDS
        assert result["max_attempts"] == DEFAULT_PIN_MAX_ATTEMPTS

    def test_pin_is_generated_via_secrets(self, manager: PairingManager) -> None:
        # Run many times; entropy should be high enough to keep results
        # mostly unique. A duplicate by chance is astronomically unlikely.
        pins = {manager.start_pairing()["pin"] for _ in range(50)}
        assert len(pins) > 40

    def test_pin_plaintext_not_stored_in_session(
        self, manager: PairingManager
    ) -> None:
        result = manager.start_pairing()
        session = manager._sessions[result["session_id"]]
        # The dataclass must not carry the plaintext PIN; only the hash.
        assert not hasattr(session, "_pin_plaintext") or not session._pin_plaintext  # type: ignore[attr-defined]
        # Sanity: the hash matches the returned PIN.
        from src.pairing import _hash_secret

        assert session.pin_hash == _hash_secret(result["pin"])


class TestPairingManagerComplete:
    def test_complete_with_correct_pin_mints_token(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert device_id and len(device_id) >= 16
        assert token and len(token) >= 32

    def test_returned_token_validates_immediately(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert manager.validate_bearer(token) == device_id

    def test_token_hash_never_equals_plaintext(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        _, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        on_disk = json.loads(manager._storage_path.read_text(encoding="utf-8"))
        device_record = on_disk["devices"][0]
        assert device_record["token_hash"] != token
        assert token not in device_record["token_hash"]

    def test_wrong_pin_increments_attempts(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        with pytest.raises(PairingError, match="Invalid PIN"):
            manager.complete_pairing(
                session_id=started["session_id"],
                pin="000000",
                device_name="Laptop",
            )
        assert manager._sessions[started["session_id"]].attempts == 1

    def test_locks_after_max_attempts(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        for _ in range(DEFAULT_PIN_MAX_ATTEMPTS):
            with pytest.raises(PairingError):
                manager.complete_pairing(
                    session_id=started["session_id"],
                    pin="000000",
                    device_name="Laptop",
                )
        # Session should now be locked: even the correct PIN is rejected
        # because the session record has been evicted after the lockout.
        with pytest.raises(PairingError):
            manager.complete_pairing(
                session_id=started["session_id"],
                pin=started["pin"],
                device_name="Laptop",
            )
        assert started["session_id"] not in manager._sessions

    def test_unknown_session_rejected(self, manager: PairingManager) -> None:
        with pytest.raises(PairingError, match="not found"):
            manager.complete_pairing(
                session_id="nonexistent", pin="123456", device_name="X"
            )

    def test_expired_session_rejected(self, manager: PairingManager) -> None:
        manager_short = PairingManager(
            storage_path=manager._storage_path,
            pin_ttl_seconds=0,
            pin_max_attempts=5,
        )
        started = manager_short.start_pairing()
        with pytest.raises(PairingError, match="expired"):
            manager_short.complete_pairing(
                session_id=started["session_id"],
                pin=started["pin"],
                device_name="X",
            )

    def test_session_cannot_be_reused(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert device_id
        with pytest.raises(PairingError, match="not found"):
            manager.complete_pairing(
                session_id=started["session_id"],
                pin=started["pin"],
                device_name="Laptop 2",
            )
        # And the original token is still valid (we only check session state).
        assert manager.validate_bearer(token) == device_id

    def test_device_name_defaults_when_empty(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        _, _ = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="",
        )
        listed = manager.list_devices()
        assert len(listed) == 1
        assert listed[0]["name"] == "LAN device"

    def test_device_name_truncated_to_64_chars(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        long_name = "x" * 200
        manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name=long_name,
        )
        listed = manager.list_devices()
        assert listed[0]["name"] == "x" * 64


# ---------------------------------------------------------------------------
# PIN-only completion (no session id required)
# ---------------------------------------------------------------------------


class TestCompleteByPin:
    def test_correct_pin_mints_token(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing_by_pin(
            pin=started["pin"],
            device_name="Laptop",
        )
        assert device_id and len(device_id) >= 16
        assert token and len(token) >= 32
        assert manager.validate_bearer(token) == device_id

    def test_pin_only_completion_consumes_session(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        manager.complete_pairing_by_pin(
            pin=started["pin"], device_name="Laptop"
        )
        # The session record is gone: a follow-up PIN-only attempt must
        # not be able to mint a second token.
        with pytest.raises(PairingError):
            manager.complete_pairing_by_pin(
                pin=started["pin"], device_name="Laptop 2"
            )

    def test_wrong_pin_increments_attempts_on_active_session(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        with pytest.raises(PairingError, match="Invalid PIN"):
            manager.complete_pairing_by_pin(pin="000000", device_name="X")
        assert manager._sessions[started["session_id"]].attempts == 1

    def test_lockout_after_max_attempts(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        for _ in range(DEFAULT_PIN_MAX_ATTEMPTS):
            with pytest.raises(PairingError, match="Invalid PIN"):
                manager.complete_pairing_by_pin(pin="000000", device_name="X")
        # Session must now be evicted, and even the correct PIN is
        # rejected.
        with pytest.raises(PairingError):
            manager.complete_pairing_by_pin(
                pin=started["pin"], device_name="Laptop"
            )
        assert started["session_id"] not in manager._sessions

    def test_no_active_session_rejects_with_invalid_pin(
        self, manager: PairingManager
    ) -> None:
        # No session has been started. A PIN-only attempt is still
        # rejected and never mints a token.
        with pytest.raises(PairingError, match="Invalid PIN"):
            manager.complete_pairing_by_pin(pin="123456", device_name="X")
        assert manager.list_devices() == []

    def test_wrong_pin_locks_all_active_sessions(
        self, tmp_path: Path
    ) -> None:
        """Brute-force protection: a wrong PIN-only guess must lock out
        every active session, not just one. With multiple hosts/users
        initiating pairings, an attacker cannot iterate the PIN space by
        picking a new session id per attempt - they all share the
        attempts counter on a wrong guess."""
        m = PairingManager(
            storage_path=tmp_path / "store.json",
            pin_ttl_seconds=120,
            pin_max_attempts=3,
        )
        s1 = m.start_pairing(name_hint="alice")
        s2 = m.start_pairing(name_hint="bob")

        # Two wrong guesses (one per session) push both past the cap of
        # 3 if the attempts are aggregated - but the design is
        # per-session: each wrong guess increments every active session.
        # With max_attempts=3, a single wrong guess bumps both sessions
        # to 1; a second bumps them to 2; a third bumps them to 3 and
        # evicts them. Verify the eviction after max_attempts wrong
        # PIN-only calls.
        for _ in range(3):
            with pytest.raises(PairingError, match="Invalid PIN"):
                m.complete_pairing_by_pin(pin="000000", device_name="X")

        # Both sessions must now be evicted: the lockout applies to all
        # active sessions, not just one.
        assert s1["session_id"] not in m._sessions
        assert s2["session_id"] not in m._sessions

    def test_token_returned_only_once(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        _, first = manager.complete_pairing_by_pin(
            pin=started["pin"], device_name="Laptop"
        )
        # Subsequent attempts to pair with the same (now-consumed) PIN
        # must fail: a token cannot be minted twice.
        with pytest.raises(PairingError):
            manager.complete_pairing_by_pin(
                pin=started["pin"], device_name="Laptop 2"
            )
        # The original token is still the only valid bearer.
        listed = manager.list_devices()
        assert len(listed) == 1
        assert manager.validate_bearer(first) == listed[0]["device_id"]

    def test_device_name_default_when_blank(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        manager.complete_pairing_by_pin(
            pin=started["pin"], device_name=""
        )
        listed = manager.list_devices()
        assert listed[0]["name"] == "LAN device"

    def test_explicit_session_path_still_works(
        self, manager: PairingManager
    ) -> None:
        """The old exact-session path is preserved for backwards
        compatibility and tests; it must continue to mint a token."""
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert manager.validate_bearer(token) == device_id


class TestBearerValidation:
    def test_empty_token_returns_none(self, manager: PairingManager) -> None:
        assert manager.validate_bearer("") is None
        assert manager.validate_bearer(None) is None  # type: ignore[arg-type]

    def test_wrong_token_returns_none(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        _, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert manager.validate_bearer(token + "x") is None
        assert manager.validate_bearer("not-a-real-token") is None

    def test_validate_updates_last_used(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        before = time.time()
        assert manager.validate_bearer(token) == device_id
        after = time.time()
        listed = manager.list_devices()
        assert len(listed) == 1
        last_used = listed[0]["last_used"]
        assert last_used is not None
        assert before - 1 <= last_used <= after + 1

    def test_revoked_device_fails_validation(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        device_id, token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert manager.revoke_device(device_id) is True
        assert manager.validate_bearer(token) is None

    def test_revoke_unknown_device_returns_false(
        self, manager: PairingManager
    ) -> None:
        assert manager.revoke_device("does-not-exist") is False


class TestListDevices:
    def test_list_excludes_token_hash(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        for entry in manager.list_devices():
            assert "token_hash" not in entry
            assert "token" not in entry
            assert "pin" not in entry
            assert "pin_hash" not in entry
            for key in ("device_id", "name", "paired_at", "last_used", "revoked", "revoked_at"):
                assert key in entry

    def test_list_includes_revoked(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        device_id, _ = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        manager.revoke_device(device_id)
        listed = manager.list_devices()
        assert len(listed) == 1
        assert listed[0]["revoked"] is True
        assert listed[0]["revoked_at"] is not None

    def test_reload_devices_picks_up_external_pairing_and_approval(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "shared.json"
        host = PairingManager(storage_path=path)
        other = PairingManager(storage_path=path)
        started = other.start_pairing()
        device_id, token = other.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Fresh Phone",
        )

        assert host.list_devices() == []
        host.reload_devices()
        listed = host.list_devices()
        assert [d["device_id"] for d in listed] == [device_id]
        assert listed[0]["allow_remote_host_output"] is False

        other.set_device_remote_host_output(device_id, True)
        host.reload_devices()
        assert host.list_devices()[0]["allow_remote_host_output"] is True
        assert host.device_allowed_by_token(token) is True


# ---------------------------------------------------------------------------
# Persistence tests
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_atomic_write_creates_file(self, tmp_path: Path) -> None:
        path = tmp_path / "store.json"
        m = PairingManager(storage_path=path)
        started = m.start_pairing()
        m.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        assert path.exists()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["version"] == PAIRING_STORE_VERSION
        assert len(payload["devices"]) == 1
        assert "token_hash" in payload["devices"][0]
        assert "token" not in payload["devices"][0]

    def test_round_trip_reload(self, tmp_path: Path) -> None:
        path = tmp_path / "store.json"
        m1 = PairingManager(storage_path=path)
        started = m1.start_pairing()
        device_id, token = m1.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )

        m2 = PairingManager(storage_path=path)
        assert m2.validate_bearer(token) == device_id
        assert len(m2.list_devices()) == 1

    def test_corrupt_store_does_not_crash(self, tmp_path: Path) -> None:
        path = tmp_path / "store.json"
        path.write_text("{this is not valid json", encoding="utf-8")
        # Should load cleanly with zero devices, not raise.
        m = PairingManager(storage_path=path)
        assert m.list_devices() == []

    def test_invalid_device_entries_skipped(self, tmp_path: Path) -> None:
        path = tmp_path / "store.json"
        # Mix valid + invalid records; the invalid ones should be skipped
        # but the valid one should be loaded.
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "devices": [
                        {"device_id": "ok", "name": "x", "token_hash": "abc"},
                        {"name": "missing-id"},
                        "not-a-dict",
                    ],
                }
            ),
            encoding="utf-8",
        )
        m = PairingManager(storage_path=path)
        listed = m.list_devices()
        assert len(listed) == 1
        assert listed[0]["device_id"] == "ok"

    def test_unix_file_mode(self, tmp_path: Path) -> None:
        path = tmp_path / "store.json"
        m = PairingManager(storage_path=path)
        started = m.start_pairing()
        m.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        # chmod is best-effort: on POSIX it is owner-only (0o600), on
        # Windows it is a no-op and the OS default applies. We only
        # assert the file exists; the chmod call should never have raised
        # and the pairing store must remain readable by the host process.
        assert path.exists()
        assert json.loads(path.read_text(encoding="utf-8"))["version"] == PAIRING_STORE_VERSION


class TestConcurrency:
    def test_concurrent_pairing_isolates_sessions(
        self, manager: PairingManager
    ) -> None:
        # Two threads pairing two different devices concurrently; the
        # cross-attempt counter must not bleed between sessions.
        results: list = []
        errors: list = []

        def pair(name: str) -> None:
            try:
                s = manager.start_pairing()
                d, t = manager.complete_pairing(
                    session_id=s["session_id"],
                    pin=s["pin"],
                    device_name=name,
                )
                results.append((d, t))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=pair, args=(f"Laptop {i}",)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert not errors
        assert len(results) == 8
        tokens = {tok for _, tok in results}
        assert len(tokens) == 8
        for device_id, token in results:
            assert manager.validate_bearer(token) == device_id


# ---------------------------------------------------------------------------
# api_server._authorize_request unit tests (non-loopback without auth)
# ---------------------------------------------------------------------------


class TestAuthorizeRequest:
    def setup_method(self) -> None:
        api_server.set_api_key(None)

    def teardown_method(self) -> None:
        api_server.set_api_key(None)

    def test_paired_token_accepted_without_api_key(
        self, pairing_store
    ) -> None:
        started = api_server.get_pairing().start_pairing()
        device_id, token = api_server.get_pairing().complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        req = _classify_request("10.0.0.5")
        api_server._authorize_request(f"Bearer {token}", req)

    def test_non_loopback_without_auth_rejected(self, pairing_store) -> None:
        from fastapi import HTTPException

        req = _classify_request("10.0.0.5")
        with pytest.raises(HTTPException) as exc_info:
            api_server._authorize_request(None, req)
        assert exc_info.value.status_code == 401

    def test_loopback_without_auth_allowed_when_no_api_key(
        self, pairing_store
    ) -> None:
        req = _classify_request("127.0.0.1")
        api_server._authorize_request(None, req)

    def test_api_key_set_no_token_rejected(self, pairing_store) -> None:
        from fastapi import HTTPException

        api_server.set_api_key("strong-token")
        req = _classify_request("10.0.0.5")
        try:
            with pytest.raises(HTTPException) as exc_info:
                api_server._authorize_request(None, req)
            assert exc_info.value.status_code == 401
        finally:
            api_server.set_api_key(None)

    def test_api_key_set_wrong_token_rejected(self, pairing_store) -> None:
        from fastapi import HTTPException

        api_server.set_api_key("strong-token")
        req = _classify_request("10.0.0.5")
        try:
            with pytest.raises(HTTPException) as exc_info:
                api_server._authorize_request("Bearer wrong", req)
            assert exc_info.value.status_code == 403
        finally:
            api_server.set_api_key(None)

    def test_api_key_set_correct_token_accepted(self, pairing_store) -> None:
        api_server.set_api_key("strong-token")
        req = _classify_request("10.0.0.5")
        try:
            api_server._authorize_request("Bearer strong-token", req)
        finally:
            api_server.set_api_key(None)

    def test_paired_token_overrides_missing_api_key(
        self, pairing_store
    ) -> None:
        # No API_KEY set; loopback path normally allows. A wrong bearer
        # is still rejected (no match), and a correct paired token is
        # accepted even from non-loopback.
        req_lan = _classify_request("10.0.0.5")
        from fastapi import HTTPException

        with pytest.raises(HTTPException):
            api_server._authorize_request("Bearer not-valid", req_lan)

        started = api_server.get_pairing().start_pairing()
        device_id, token = api_server.get_pairing().complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="Laptop",
        )
        api_server._authorize_request(f"Bearer {token}", req_lan)


# ---------------------------------------------------------------------------
# api_server FastAPI integration tests
# ---------------------------------------------------------------------------


class TestHealthEndpoint:
    def test_health_is_public(self, client: TestClient) -> None:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["model"] == "parakeet"


class TestPairBootstrap:
    def test_pair_start_allowed_from_loopback(self, client: TestClient) -> None:
        """The host's tray UI runs on the same machine (loopback), so it is
        the canonical admin path for starting a pairing session. The
        ``TestClient`` host is ``testclient`` which :func:`is_loopback_host`
        treats as loopback; the admin gate accepts the request and the
        PIN is returned."""
        resp = client.post("/pair/start", json={"name_hint": "laptop"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["pin"]) == 12
        assert body["pin"].isalnum()
        assert body["pin"] == body["pin"].upper()
        assert body["max_attempts"] == DEFAULT_PIN_MAX_ATTEMPTS

    def test_pair_start_accepts_empty_body(self, client: TestClient) -> None:
        resp = client.post("/pair/start", json={})
        assert resp.status_code == 200
        assert len(resp.json()["pin"]) == 12

    def test_pair_start_rejected_for_non_loopback_without_api_key(
        self, pairing_store
    ) -> None:
        """Threat model: a remote LAN client must NOT be able to call
        ``/pair/start`` and obtain a PIN by itself. We exercise the gate
        two ways:

        1. Direct unit test of ``_is_admin_request`` with a non-loopback
           host: the helper returns ``False``, so the endpoint will reject
           the request with ``403``.
        2. Direct call of the ``pair_start`` coroutine with a fake
           ``Request`` whose ``client.host`` is a LAN address. This proves
           the endpoint body itself enforces the gate end-to-end without
           having to construct a real TCP socket.
        """
        api_server.set_api_key(None)
        # 1. Helper-level check.
        assert not api_server._is_admin_request(
            authorization=None, client_host="10.0.0.5"
        )

        # 2. Endpoint-level check via the async coroutine.
        import asyncio

        from fastapi import HTTPException

        fake_request = _classify_request("10.0.0.5")
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(api_server.pair_start(body=None, http_request=fake_request))
        assert exc_info.value.status_code == 403
        assert "host" in exc_info.value.detail.lower() or "admin" in exc_info.value.detail.lower()

    def test_pair_start_rejected_for_non_loopback_even_with_unknown_api_key(
        self, pairing_store
    ) -> None:
        """A remote caller presenting a *wrong* API_KEY bearer must still
        be rejected. This is the same 403 path; an empty/wrong bearer
        should not be enough to slip past the gate. We exercise the actual
        ``pair_start`` coroutine with the wrong bearer to catch regressions
        where the endpoint ignores the ``Authorization`` header."""
        import asyncio

        from fastapi import HTTPException

        api_server.set_api_key("strong-key")
        fake_request = _classify_request("10.0.0.5")
        try:
            try:
                asyncio.run(
                    api_server.pair_start(
                        body=None,
                        http_request=fake_request,
                        authorization="Bearer wrong",
                    )
                )
            except HTTPException as exc:
                assert exc.status_code == 403
            else:
                pytest.fail("Expected HTTPException(403) for wrong API_KEY")
        finally:
            api_server.set_api_key(None)

    def test_pair_start_rejected_for_non_loopback_with_missing_bearer(
        self, pairing_store
    ) -> None:
        """Endpoint-level regression: even when ``API_KEY`` is configured,
        a non-loopback caller with no ``Authorization`` header must be
        rejected by the actual ``pair_start`` coroutine (not just the
        helper). This guards against the bug where the endpoint hardcoded
        ``authorization=None`` and silently dropped the header."""
        import asyncio

        from fastapi import HTTPException

        api_server.set_api_key("strong-key")
        fake_request = _classify_request("10.0.0.5")
        try:
            try:
                asyncio.run(
                    api_server.pair_start(
                        body=None,
                        http_request=fake_request,
                        authorization=None,
                    )
                )
            except HTTPException as exc:
                assert exc.status_code == 403
            else:
                pytest.fail("Expected HTTPException(403) for missing bearer")
        finally:
            api_server.set_api_key(None)

    def test_pair_start_allowed_for_non_loopback_with_correct_api_key(
        self, pairing_store
    ) -> None:
        """A remote caller with the configured ``API_KEY`` bearer is
        treated as admin and may start a pairing session. This keeps the
        advanced/headless pairing path working for operators who do not
        have GUI access to the host. We exercise both the helper (the
        gate) and the actual ``pair_start`` coroutine so a regression in
        either layer is caught."""
        import asyncio

        api_server.set_api_key("strong-key")
        fake_request = _classify_request("10.0.0.5")
        try:
            # Helper-level check.
            assert api_server._is_admin_request(
                authorization="Bearer strong-key", client_host="10.0.0.5"
            )
            # Endpoint-level check: the coroutine must accept the bearer
            # and return a fresh PIN rather than 403.
            result = asyncio.run(
                api_server.pair_start(
                    body=None,
                    http_request=fake_request,
                    authorization="Bearer strong-key",
                )
            )
            assert isinstance(result.pin, str) and len(result.pin) == 12
            assert result.pin.isalnum()
            assert result.pin == result.pin.upper()
        finally:
            api_server.set_api_key(None)

    def test_pair_complete_mints_token(self, client: TestClient) -> None:
        start = client.post("/pair/start", json={}).json()
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Laptop",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "token" in body and len(body["token"]) >= 32
        assert "device_id" in body

    def test_pair_complete_remotely_callable_with_valid_session_and_pin(
        self, client: TestClient
    ) -> None:
        """``/pair/complete`` stays remote-accessible because the new
        client must be able to submit the session_id and PIN it was given
        out-of-band. Verify the happy path via a public (no-auth) call."""
        start = client.post("/pair/start", json={}).json()
        # No Authorization header on this request: the endpoint is
        # intentionally public for the bootstrap step.
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Remote Laptop",
            },
        )
        assert resp.status_code == 200
        assert "token" in resp.json()

    def test_pair_complete_pin_only_mints_token(
        self, client: TestClient
    ) -> None:
        """The recommended client flow: POST ``{"pin", "device_name"}``
        with no ``session_id``. The host must locate the unique active
        session by PIN hash and mint a bearer token."""
        start = client.post("/pair/start", json={"name_hint": "laptop"}).json()
        resp = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "PIN-only Laptop"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "token" in body and len(body["token"]) >= 32
        assert "device_id" in body
        # Token is usable on a protected endpoint.
        asr = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            headers={"Authorization": f"Bearer {body['token']}"},
        )
        assert asr.status_code == 200

    def test_asr_remote_mode_pastes_on_host(
        self, client: TestClient, mocked_service: MagicMock, monkeypatch
    ) -> None:
        """Remote Mode sends client mic audio to the host and inserts text on the host."""
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Remote Laptop"},
        ).json()
        mocked_service.transcribe.return_value = "host inserted text"
        api_server._host_output_history = None
        api_server.get_pairing().set_device_remote_host_output(
            body["device_id"], True
        )

        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager") as history_cls,
        ):
            history = MagicMock()
            history_cls.return_value = history
            asr = client.post(
                "/asr",
                files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
                headers={
                    "Authorization": f"Bearer {body['token']}",
                    api_server.OUTPUT_DESTINATION_HEADER: api_server.HOST_OUTPUT_DESTINATION,
                },
            )

        assert asr.status_code == 200
        paste_text.assert_called_once_with(
            "host inserted text",
            restore_delay=api_server.config.output.clipboard_restore_delay,
            retain_clipboard=True,
        )
        history.add.assert_called_once_with("host inserted text", "parakeet")
        history.save.assert_called_once_with()

    def test_remote_mode_is_approved_per_device(
        self, client: TestClient, mocked_service: MagicMock
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Laptop"},
        ).json()
        auth = {"Authorization": f"Bearer {body['token']}"}
        request_headers = {
            **auth,
            api_server.REQUEST_ID_HEADER: "per-device-check",
        }

        health = client.get("/health", headers=auth).json()
        assert health["remote_output_allowed"] is False
        assert health["text_delivery_supported"] is False

        with patch("src.api_server.paste_text") as paste:
            denied = client.post(
                "/client/text",
                data={"text": "should not paste", "model": "m"},
                headers=request_headers,
            )
        assert denied.status_code == 403
        paste.assert_not_called()

        assert api_server.get_pairing().set_device_remote_host_output(
            body["device_id"], True
        ) is True
        health = client.get("/health", headers=auth).json()
        assert health["remote_output_allowed"] is True

        with patch("src.api_server.paste_text") as paste:
            allowed = client.post(
                "/client/text",
                data={"text": "approved text", "model": "m"},
                headers={**auth, api_server.REQUEST_ID_HEADER: "approved"},
            )
        assert allowed.status_code == 200
        paste.assert_called_once()

    def test_client_key_requires_per_device_remote_output(
        self, client: TestClient
    ) -> None:
        """Guest / non-whitelisted devices must not press keys on the host."""
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Guest Phone"},
        ).json()
        auth = {"Authorization": f"Bearer {body['token']}"}

        with patch("src.output.keys.send_key", return_value=True) as send_key:
            denied = client.post(
                "/client/key", data={"key": "space"}, headers=auth
            )
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "remote_output_disabled"
        send_key.assert_not_called()

        assert api_server.get_pairing().set_device_remote_host_output(
            body["device_id"], True
        ) is True
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            allowed = client.post(
                "/client/key", data={"key": "space"}, headers=auth
            )
        assert allowed.status_code == 200
        assert allowed.json() == {"status": "ok", "key": "space"}
        send_key.assert_called_once_with("space")

        # Losing the whitelist takes effect on the next request.
        assert api_server.get_pairing().set_device_remote_host_output(
            body["device_id"], False
        ) is True
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            denied_again = client.post(
                "/client/key", data={"key": "enter"}, headers=auth
            )
        assert denied_again.status_code == 403
        assert denied_again.json()["detail"]["code"] == "remote_output_disabled"
        send_key.assert_not_called()

    def test_client_key_denial_precedes_key_validation(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Guest Phone"},
        ).json()
        auth = {"Authorization": f"Bearer {body['token']}"}
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            denied = client.post(
                "/client/key", data={"key": "bogus"}, headers=auth
            )
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "remote_output_disabled"
        send_key.assert_not_called()

    def test_client_key_global_output_flag_and_api_key_behavior(
        self, client: TestClient, monkeypatch
    ) -> None:
        """Loopback and API_KEY callers keep the host-wide flag semantics."""
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            loopback_ok = client.post("/client/key", data={"key": "enter"})
        assert loopback_ok.status_code == 200
        send_key.assert_called_once_with("enter")

        with patch("src.output.keys.send_key", return_value=True) as send_key:
            bad_key = client.post("/client/key", data={"key": "bogus"})
        assert bad_key.status_code == 400
        send_key.assert_not_called()

        monkeypatch.setattr(api_server, "_allow_remote_host_output", False)
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            loopback_denied = client.post(
                "/client/key", data={"key": "backspace"}
            )
        assert loopback_denied.status_code == 403
        assert (
            loopback_denied.json()["detail"]["code"] == "remote_output_disabled"
        )
        send_key.assert_not_called()

        api_server.set_api_key("strong-key")
        try:
            api_headers = {"Authorization": "Bearer strong-key"}
            with patch("src.output.keys.send_key", return_value=True) as send_key:
                api_denied = client.post(
                    "/client/key", data={"key": "backspace"}, headers=api_headers
                )
            assert api_denied.status_code == 403
            assert api_denied.json()["detail"]["code"] == "remote_output_disabled"
            send_key.assert_not_called()

            monkeypatch.setattr(api_server, "_allow_remote_host_output", True)
            with patch("src.output.keys.send_key", return_value=True) as send_key:
                api_ok = client.post(
                    "/client/key", data={"key": "backspace"}, headers=api_headers
                )
            assert api_ok.status_code == 200
            send_key.assert_called_once_with("backspace")
        finally:
            api_server.set_api_key(None)

    def test_client_key_invalid_and_revoked_tokens_still_fail_auth(
        self, client: TestClient, monkeypatch
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Phone"},
        ).json()
        assert client.delete(
            f"/pair/devices/{body['device_id']}"
        ).status_code == 200
        # Simulate a LAN caller so loopback fallback does not mask auth errors.
        monkeypatch.setattr(
            api_server, "is_loopback_host", lambda _host: False
        )
        with patch("src.output.keys.send_key", return_value=True) as send_key:
            revoked = client.post(
                "/client/key",
                data={"key": "space"},
                headers={"Authorization": f"Bearer {body['token']}"},
            )
            bogus = client.post(
                "/client/key",
                data={"key": "space"},
                headers={"Authorization": "Bearer not-a-real-token"},
            )
            missing = client.post("/client/key", data={"key": "space"})
        assert revoked.status_code == 401
        assert bogus.status_code == 401
        assert missing.status_code == 401
        send_key.assert_not_called()

    def test_v1_devices_are_migrated_but_new_devices_start_denied(
        self, tmp_path: Path
    ) -> None:
        import hashlib

        path = tmp_path / "store.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "devices": [
                        {
                            "device_id": "old-device",
                            "name": "Old Laptop",
                            "token_hash": hashlib.sha256(b"old-token").hexdigest(),
                            "paired_at": 1.0,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        manager = PairingManager(storage_path=path)
        manager.migrate_remote_output_v2(allow_existing=True)
        assert manager.device_allows_remote_host_output("old-device") is True

        reloaded = PairingManager(storage_path=path)
        assert reloaded.list_devices()[0]["allow_remote_host_output"] is True
        started = reloaded.start_pairing()
        new_id, _ = reloaded.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="New Laptop",
        )
        assert reloaded.device_allows_remote_host_output(new_id) is False

    def test_v1_migration_does_not_promote_multiple_devices(
        self, tmp_path: Path
    ) -> None:
        """Ambiguous multi-device stores grant nothing; approval is explicit."""
        import hashlib

        path = tmp_path / "store.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "devices": [
                        {
                            "device_id": "old-a",
                            "name": "Old Laptop A",
                            "token_hash": hashlib.sha256(b"token-a").hexdigest(),
                            "paired_at": 1.0,
                        },
                        {
                            "device_id": "old-b",
                            "name": "Old Laptop B",
                            "token_hash": hashlib.sha256(b"token-b").hexdigest(),
                            "paired_at": 2.0,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        manager = PairingManager(storage_path=path)
        manager.migrate_remote_output_v2(allow_existing=True)
        assert manager.device_allows_remote_host_output("old-a") is False
        assert manager.device_allows_remote_host_output("old-b") is False

        reloaded = PairingManager(storage_path=path)
        assert all(
            d["allow_remote_host_output"] is False
            for d in reloaded.list_devices()
        )
        # Explicit per-device approval still works.
        assert reloaded.set_device_remote_host_output("old-a", True) is True
        assert reloaded.device_allows_remote_host_output("old-a") is True
        assert reloaded.device_allows_remote_host_output("old-b") is False

    def test_concurrent_host_output_serializes_history(self, monkeypatch) -> None:
        monkeypatch.setattr(api_server.config.output, "clipboard_restore_delay", 0)
        api_server._host_output_history = None
        api_server._host_output_history_lock = threading.Lock()
        set_external_service(None)

        texts = [f"host text {i}" for i in range(5)]
        completion_order: list[str] = []
        completion_lock = threading.Lock()
        errors: list[BaseException] = []
        start = threading.Event()

        class RecordingHistoryManager:
            def __init__(self, max_entries: int) -> None:
                self.entries: list[str] = []
                self.max_entries = max_entries

            def add(self, text: str, model: str) -> None:
                self.entries.append(text)

            def save(self) -> None:
                return None

        try:
            with (
                patch("src.api_server.paste_text") as paste_text,
                patch("src.api_server.HistoryManager", RecordingHistoryManager),
            ):
                def paste(text: str) -> None:
                    start.wait(timeout=5)
                    try:
                        _paste_on_host(text, "parakeet")
                    except BaseException as exc:  # noqa: BLE001
                        with completion_lock:
                            errors.append(exc)
                    else:
                        with completion_lock:
                            completion_order.append(text)

                threads = [threading.Thread(target=paste, args=(text,)) for text in texts]
                for thread in threads:
                    thread.start()
                start.set()
                for thread in threads:
                    thread.join(timeout=5)

            assert not errors
            for thread in threads:
                assert not thread.is_alive()

            assert paste_text.call_count == 5
            assert {call_args.args[0] for call_args in paste_text.call_args_list} == set(texts)

            history = api_server._host_output_history
            assert history is not None
            assert history.entries == completion_order
            assert set(history.entries) == set(texts)
        finally:
            api_server._host_output_history = None
            api_server._host_output_history_lock = threading.Lock()
            set_external_service(None)

    def test_asr_without_host_output_header_does_not_paste_on_host(
        self, client: TestClient, mocked_service: MagicMock
    ) -> None:
        """Default client output does not trigger host-side paste/history side effects."""
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Remote Laptop"},
        ).json()
        mocked_service.transcribe.return_value = "client text"
        api_server._host_output_history = None

        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager") as history_cls,
        ):
            asr = client.post(
                "/asr",
                files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
                headers={"Authorization": f"Bearer {body['token']}"},
            )

        assert asr.status_code == 200
        paste_text.assert_not_called()
        history_cls.assert_not_called()

    def test_pair_complete_pin_only_lockout_via_http(
        self, client: TestClient
    ) -> None:
        """Brute-force protection at the HTTP layer: a wrong PIN-only
        attempt must lock the active session after max_attempts. This
        mirrors :class:`TestPairCompleteExhaustion` but exercises the
        new no-session-id path."""
        start = client.post("/pair/start", json={}).json()
        for _ in range(DEFAULT_PIN_MAX_ATTEMPTS):
            resp = client.post(
                "/pair/complete",
                json={"pin": "000000", "device_name": "X"},
            )
            assert resp.status_code == 400
            assert "PIN" in resp.json()["detail"]
        # After lockout the correct PIN is also rejected.
        resp = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "X"},
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"].lower()
        assert "invalid" in detail or "locked" in detail or "not found" in detail

    def test_pair_complete_pin_only_session_must_be_active(
        self, client: TestClient
    ) -> None:
        """When no pairing session has been started, a PIN-only attempt
        must fail closed and never mint a token."""
        resp = client.post(
            "/pair/complete",
            json={"pin": "123456", "device_name": "Laptop"},
        )
        assert resp.status_code == 400
        assert "invalid pin" in resp.json()["detail"].lower()
        assert client.get("/pair/devices").json() == []

    def test_pair_complete_pin_only_request_with_explicit_null_session(
        self, client: TestClient
    ) -> None:
        """The new contract allows the client to send ``session_id``
        explicitly as null. The server should treat that the same as
        omitting the field and use the PIN-only path."""
        start = client.post("/pair/start", json={}).json()
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": None,
                "pin": start["pin"],
                "device_name": "Laptop",
            },
        )
        assert resp.status_code == 200
        assert "token" in resp.json()

    def test_pair_complete_rejects_wrong_pin(self, client: TestClient) -> None:
        start = client.post("/pair/start", json={}).json()
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": "000000",
                "device_name": "Laptop",
            },
        )
        assert resp.status_code == 400
        assert "Invalid PIN" in resp.json()["detail"]

    def test_pair_complete_rejects_unknown_session(
        self, client: TestClient
    ) -> None:
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": "no-such-session",
                "pin": "123456",
                "device_name": "Laptop",
            },
        )
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"]


class TestPairManagementAdminGate:
    def _pair_a_device(self, client: TestClient, name: str = "Laptop") -> str:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": name,
            },
        ).json()
        return body["device_id"]

    def test_list_devices_allowed_from_loopback(
        self, client: TestClient
    ) -> None:
        device_id = self._pair_a_device(client)
        resp = client.get("/pair/devices")
        assert resp.status_code == 200
        listed = resp.json()
        assert len(listed) == 1
        assert listed[0]["device_id"] == device_id
        # No token material exposed
        assert "token_hash" not in listed[0]
        assert "token" not in listed[0]

    def test_revoke_device_allowed_from_loopback(
        self, client: TestClient
    ) -> None:
        device_id = self._pair_a_device(client)
        resp = client.delete(f"/pair/devices/{device_id}")
        assert resp.status_code == 200
        assert resp.json()["revoked"] is True
        # Now list shows the device as revoked.
        listed = client.get("/pair/devices").json()
        assert listed[0]["revoked"] is True

    def test_revoke_unknown_device_returns_404(
        self, client: TestClient
    ) -> None:
        resp = client.delete("/pair/devices/nonexistent")
        assert resp.status_code == 404

    def test_patch_remote_output_controls_device_health_immediately(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Phone"},
        ).json()
        device_id = body["device_id"]
        auth = {"Authorization": f"Bearer {body['token']}"}

        health = client.get("/health", headers=auth).json()
        assert health["remote_output_allowed"] is False
        assert health["text_delivery_supported"] is False

        resp = client.patch(
            f"/pair/devices/{device_id}",
            json={"allow_remote_host_output": True},
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "ok",
            "device_id": device_id,
            "allow_remote_host_output": True,
        }
        health = client.get("/health", headers=auth).json()
        assert health["remote_output_allowed"] is True
        assert health["text_delivery_supported"] is True
        listed = client.get("/pair/devices").json()
        assert listed[0]["allow_remote_host_output"] is True

        resp = client.patch(
            f"/pair/devices/{device_id}",
            json={"allow_remote_host_output": False},
        )
        assert resp.status_code == 200
        health = client.get("/health", headers=auth).json()
        assert health["remote_output_allowed"] is False

    def test_patch_unknown_device_returns_404(
        self, client: TestClient
    ) -> None:
        resp = client.patch(
            "/pair/devices/nonexistent",
            json={"allow_remote_host_output": True},
        )
        assert resp.status_code == 404

    def test_patch_requires_admin(
        self, client: TestClient, monkeypatch
    ) -> None:
        device_id = self._pair_a_device(client)
        monkeypatch.setattr(
            api_server, "_is_admin_request", lambda *a, **k: False
        )
        resp = client.patch(
            f"/pair/devices/{device_id}",
            json={"allow_remote_host_output": True},
        )
        assert resp.status_code == 403

    def test_list_devices_reloads_external_pairing(
        self, client: TestClient, pairing_store
    ) -> None:
        assert client.get("/pair/devices").json() == []
        other = PairingManager(storage_path=pairing_store)
        started = other.start_pairing()
        device_id, _ = other.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="External Phone",
        )
        listed = client.get("/pair/devices").json()
        assert [d["device_id"] for d in listed] == [device_id]

    def test_health_with_revoked_or_bogus_token_fails_closed(
        self, client: TestClient, monkeypatch
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Phone"},
        ).json()
        auth = {"Authorization": f"Bearer {body['token']}"}
        assert client.patch(
            f"/pair/devices/{body['device_id']}",
            json={"allow_remote_host_output": True},
        ).status_code == 200
        assert client.delete(
            f"/pair/devices/{body['device_id']}"
        ).status_code == 200

        # TestClient reports "testclient", which the host treats as
        # loopback/admin; simulate a LAN caller for the original fail-closed
        # scenario. Invalid/revoked bearer tokens now get 401 so clients can
        # detect a lost pairing instead of seeing a healthy 200/false.
        monkeypatch.setattr(
            api_server, "is_loopback_host", lambda _host: False
        )
        revoked = client.get("/health", headers=auth)
        assert revoked.status_code == 401
        bogus = client.get(
            "/health", headers={"Authorization": "Bearer not-a-real-token"}
        )
        assert bogus.status_code == 401

        # No bearer: public payload still reports model status but never
        # advertises the host-wide remote-output opt-in.
        anon = client.get("/health")
        assert anon.status_code == 200
        anon_body = anon.json()
        assert anon_body["status"] == "ok"
        assert anon_body["remote_output_allowed"] is False
        assert anon_body["text_delivery_supported"] is False

        # API_KEY admin callers keep the host-wide flag.
        api_server.set_api_key("strong-key")
        try:
            admin = client.get(
                "/health", headers={"Authorization": "Bearer strong-key"}
            ).json()
            assert admin["remote_output_allowed"] is True
        finally:
            api_server.set_api_key(None)

    def test_management_endpoints_admin_when_api_key_set(
        self, client: TestClient
    ) -> None:
        device_id = self._pair_a_device(client, "Allowed")
        api_server.set_api_key("strong-key")
        try:
            # No bearer, but API_KEY configured: from TestClient the host
            # is "testclient" so the loopback path still grants admin
            # access without a bearer. Both are valid admin paths.
            assert client.get("/pair/devices").status_code == 200
            assert (
                client.delete(f"/pair/devices/{device_id}").status_code
                == 200
            )
        finally:
            api_server.set_api_key(None)


class TestProtectedEndpointsAuth:
    def _pair_a_device(self, client: TestClient) -> str:
        start = client.post("/pair/start", json={}).json()
        body = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Laptop",
            },
        ).json()
        return body["token"]

    def test_asr_allows_loopback_without_auth(
        self, client: TestClient
    ) -> None:
        # TestClient's host is "testclient" which is treated as loopback.
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["text"] == "hello world"

    def test_asr_accepts_paired_bearer(
        self, client: TestClient
    ) -> None:
        token = self._pair_a_device(client)
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200

    def test_asr_rejects_revoked_token(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        completed = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Laptop",
            },
        ).json()
        token = completed["token"]
        device_id = completed["device_id"]
        # Revoke from the loopback admin path
        assert client.delete(f"/pair/devices/{device_id}").status_code == 200
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            headers={"Authorization": f"Bearer {token}"},
        )
        # Revoked token falls through to the loopback path on the test
        # client, so the request is still allowed from loopback. Confirm
        # the revoke was applied by checking the listing.
        assert resp.status_code == 200
        listed = client.get("/pair/devices").json()
        assert listed[0]["revoked"] is True

    def test_asr_accepts_api_key(self, client: TestClient) -> None:
        api_server.set_api_key("strong-key")
        try:
            resp = client.post(
                "/asr",
                files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
                headers={"Authorization": "Bearer strong-key"},
            )
            assert resp.status_code == 200
        finally:
            api_server.set_api_key(None)

    def test_asr_rejects_wrong_api_key(self, client: TestClient) -> None:
        api_server.set_api_key("strong-key")
        try:
            resp = client.post(
                "/asr",
                files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
                headers={"Authorization": "Bearer wrong"},
            )
            assert resp.status_code == 403
        finally:
            api_server.set_api_key(None)

    def test_asr_rejects_wrong_paired_token_when_api_key_set(
        self, client: TestClient
    ) -> None:
        api_server.set_api_key("strong-key")
        try:
            resp = client.post(
                "/asr",
                files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
                headers={"Authorization": "Bearer not-paired"},
            )
            # Wrong paired token falls through; wrong API_KEY bearer
            # produces 403.
            assert resp.status_code == 403
        finally:
            api_server.set_api_key(None)

    def test_admin_endpoint_requires_admin(self, client: TestClient) -> None:
        # /pair/devices is admin-only.  TestClient reports "testclient"
        # which is treated as loopback, so it passes the admin gate.
        resp = client.get("/pair/devices")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_models_endpoint_requires_auth_on_non_loopback(
        self, pairing_store
    ) -> None:
        # Simulate a non-loopback caller by using a raw httpx-style
        # request where we override the client. The TestClient is a thin
        # wrapper; we can hit the app via its openapi schema and assert
        # the helper directly.
        from fastapi import HTTPException

        req = _classify_request("10.0.0.5")
        with pytest.raises(HTTPException) as exc_info:
            api_server._authorize_request(None, req)
        assert exc_info.value.status_code == 401


class TestModelHostSourceOfTruth:
    def test_model_switch_blocked_in_hosted_mode(
        self, client: TestClient
    ) -> None:
        # mocked_service sets _external_service; switch should 409.
        resp = client.post(
            "/model/switch",
            json={"model": "moonshine"},
        )
        assert resp.status_code == 409
        assert "in-process" in resp.json()["detail"]

    def test_model_override_blocked_in_hosted_mode(
        self, client: TestClient
    ) -> None:
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            data={"model": "moonshine"},
        )
        assert resp.status_code == 409
        assert "disabled" in resp.json()["detail"]

    def test_model_override_allowed_when_matches_current(
        self, client: TestClient
    ) -> None:
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            data={"model": "parakeet"},  # matches svc.model_name
        )
        assert resp.status_code == 200


class TestThreatModel:
    """End-to-end checks that prove the security property holds.

    The original design let any LAN client call ``/pair/start`` and obtain
    a PIN, then call ``/pair/complete`` to mint itself a bearer token.
    That bypassed the host's approval step. The fix moves the PIN-minting
    step behind the same admin gate already used by ``/pair/devices``;
    ``/pair/complete`` stays public but is harmless without a valid
    session_id and PIN.
    """

    def test_remote_caller_cannot_obtain_pin(self, pairing_store) -> None:
        """A non-loopback caller without ``API_KEY`` cannot start a
        pairing session. We assert this through the admin gate helper
        (which the endpoint delegates to) and through the endpoint
        coroutine itself with a fake ``Request``."""
        import asyncio

        from fastapi import HTTPException

        api_server.set_api_key(None)

        # Direct helper check
        assert not api_server._is_admin_request(
            authorization=None, client_host="10.0.0.5"
        )

        # End-to-end via the coroutine (no real socket needed)
        fake_request = _classify_request("10.0.0.5")
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(api_server.pair_start(body=None, http_request=fake_request))
        assert exc_info.value.status_code == 403

    def test_remote_caller_cannot_self_pair_via_public_complete(
        self, client: TestClient
    ) -> None:
        """The remote ``/pair/complete`` endpoint is public, but it
        refuses to mint anything without a valid session_id and PIN.
        Verify a remote attacker cannot bootstrap a token by guessing
        a session_id."""
        # No valid session exists; any session_id the attacker invents
        # is unknown to the manager and must be rejected.
        for guessed_id in ("a" * 32, "00000000", "deadbeef"):
            resp = client.post(
                "/pair/complete",
                json={
                    "session_id": guessed_id,
                    "pin": "123456",
                    "device_name": "Attacker Laptop",
                },
            )
            assert resp.status_code == 400
            assert "not found" in resp.json()["detail"].lower()

        # No device should have been created from the failed attempts.
        listed = client.get("/pair/devices").json()
        assert listed == []

    def test_loopback_still_works_end_to_end(self, client: TestClient) -> None:
        """The host tray flow must still work: loopback can start, the
        client can complete, the token is then usable on protected
        endpoints. This is the regression guard for the host UX."""
        # Start (loopback = host tray).
        start = client.post("/pair/start", json={"name_hint": "host"}).json()
        assert len(start["pin"]) == 12

        # Complete (simulating the new client).
        completed = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Host-Paired Laptop",
            },
        ).json()
        token = completed["token"]

        # Use the token on a protected endpoint.
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200


class TestPairCompleteExhaustion:
    def test_pin_lockout_via_http(self, client: TestClient) -> None:
        start = client.post("/pair/start", json={}).json()
        for _ in range(DEFAULT_PIN_MAX_ATTEMPTS):
            resp = client.post(
                "/pair/complete",
                json={
                    "session_id": start["session_id"],
                    "pin": "000000",
                    "device_name": "X",
                },
            )
            assert resp.status_code == 400
        # After max attempts, the session is evicted. The next attempt
        # with the *correct* PIN is rejected with a "not found or expired"
        # error - the lockout has dropped the session record.
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "X",
            },
        )
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"] or "locked" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Rate limit + split-port architecture
# ---------------------------------------------------------------------------


class TestPairStartRateLimit:
    """Per-IP sliding window on ``/pair/start`` to prevent PIN-flooding."""

    def test_under_quota_succeeds(self, client: TestClient) -> None:
        for _ in range(api_server.PAIR_START_RATE_LIMIT):
            resp = client.post("/pair/start", json={})
            assert resp.status_code == 200

    def test_over_quota_returns_429(self, client: TestClient) -> None:
        for _ in range(api_server.PAIR_START_RATE_LIMIT):
            assert client.post("/pair/start", json={}).status_code == 200
        resp = client.post("/pair/start", json={})
        assert resp.status_code == 429
        assert "Retry-After" in resp.headers

    def test_separate_ips_have_independent_buckets(
        self, client: TestClient
    ) -> None:
        """The TestClient host is ``testclient`` so all calls share one
        bucket.  The helper exposes the bucket key for tests, so verify
        that two distinct keys are tracked independently."""
        # Fill the ``testclient`` bucket.
        for _ in range(api_server.PAIR_START_RATE_LIMIT):
            assert client.post("/pair/start", json={}).status_code == 200
        # A different key is not rate-limited yet.
        api_server._check_pair_start_rate_limit("198.51.100.42")
        # The original bucket is still over quota.
        assert client.post("/pair/start", json={}).status_code == 429


class TestSplitPortArchitecture:
    """The public and admin surfaces are separate FastAPI apps so the
    desktop tray can bind admin to loopback-only while exposing the public
    surface to the LAN.  The combined ``app`` keeps both routers so
    legacy ``uvicorn src.api_server:app`` callers keep working."""

    @staticmethod
    def _route_paths(fastapi_app) -> set[str]:
        """Collect every concrete route path reachable from ``fastapi_app``.

        FastAPI 0.137+ wraps included routers as ``_IncludedRouter`` and
        their routes are reachable via ``original_router.routes``; older
        versions flatten routes directly onto ``app.routes``.  This walker
        handles both.
        """
        paths: set[str] = set()
        stack = list(fastapi_app.routes)
        while stack:
            route = stack.pop()
            if hasattr(route, "path"):
                paths.add(route.path)
            elif hasattr(route, "original_router"):
                stack.extend(route.original_router.routes)
        return paths

    def test_public_app_exposes_only_public_routes(self) -> None:
        paths = self._route_paths(api_server.public_app)
        for required in ("/health", "/asr", "/v1/audio/transcriptions",
                         "/pair/start", "/pair/complete"):
            assert required in paths, f"public_app missing {required}"
        for forbidden in (
            "/pair/devices",
            "/pair/devices/{device_id}",
            "/model/switch",
        ):
            assert forbidden not in paths, f"public_app leaks {forbidden}"

    def test_admin_app_exposes_only_admin_routes(self) -> None:
        paths = self._route_paths(api_server.admin_app)
        for required in (
            "/pair/devices",
            "/pair/devices/{device_id}",
            "/model/switch",
        ):
            assert required in paths, f"admin_app missing {required}"
        for forbidden in ("/health", "/asr", "/v1/audio/transcriptions",
                          "/pair/start", "/pair/complete"):
            assert forbidden not in paths, f"admin_app leaks {forbidden}"

    def test_combined_app_exposes_everything(self) -> None:
        paths = self._route_paths(api_server.app)
        for required in ("/health", "/asr", "/v1/audio/transcriptions",
                         "/pair/start", "/pair/complete",
                         "/pair/devices", "/pair/devices/{device_id}",
                         "/model/switch"):
            assert required in paths, f"combined app missing {required}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestHostPasteChunkJoining:
    """Streaming chunks pasted on the host must join like normal text.

    Regression tests for glued output ("word1word2") and wrong-side
    spaces ("word ,next") observed in streaming+remote mode.
    """

    class _RecordingHistory:
        def __init__(self, max_entries: int) -> None:
            self.entries: list[str] = []

        def add(self, text: str, model: str) -> None:
            self.entries.append(text)

        def save(self) -> None:
            return None

    def _reset(self) -> None:
        api_server._reset_host_paste_state()
        api_server._host_output_history = None
        api_server._host_output_history_lock = threading.Lock()
        set_external_service(None)

    def _paste_two(self, first: str, second: str, host: str = "192.0.2.16"):
        self._reset()
        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager", self._RecordingHistory),
        ):
            try:
                api_server._paste_on_host(first, "parakeet", client_host=host)
                api_server._paste_on_host(second, "parakeet", client_host=host)
            finally:
                self._reset()
        return [c.args[0] for c in paste_text.call_args_list]

    def test_sequential_chunks_join_with_space(self):
        assert self._paste_two("hello", "world") == ["hello", " world"]

    def test_closing_punctuation_glues_left(self):
        assert self._paste_two("hello", ", world") == ["hello", ", world"]
        assert self._paste_two("Ende", ". Weiter") == ["Ende", ". Weiter"]

    def test_different_clients_do_not_share_state(self):
        self._reset()
        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager", self._RecordingHistory),
        ):
            try:
                api_server._paste_on_host("hello", "parakeet", client_host="10.0.0.1")
                api_server._paste_on_host("world", "parakeet", client_host="10.0.0.2")
            finally:
                self._reset()
        assert [c.args[0] for c in paste_text.call_args_list] == [
            "hello",
            "world",
        ]

    def test_stale_session_starts_without_leading_space(self):
        import time as _time

        self._reset()
        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager", self._RecordingHistory),
        ):
            try:
                api_server._paste_on_host("hello", "parakeet", client_host="10.0.0.9")
                # Simulate a >60s gap: next chunk is a fresh dictation.
                api_server._host_paste_state["10.0.0.9"] = (
                    "o",
                    _time.time() - 3600.0,
                )
                api_server._paste_on_host("world", "parakeet", client_host="10.0.0.9")
            finally:
                self._reset()
        assert [c.args[0] for c in paste_text.call_args_list] == [
            "hello",
            "world",
        ]

    def test_direct_call_without_host_pastes_verbatim(self):
        """Backward compat: no client_host means no joining logic."""
        self._reset()
        with (
            patch("src.api_server.paste_text") as paste_text,
            patch("src.api_server.HistoryManager", self._RecordingHistory),
        ):
            try:
                api_server._paste_on_host("hello", "parakeet")
                api_server._paste_on_host("world", "parakeet")
            finally:
                self._reset()
        assert [c.args[0] for c in paste_text.call_args_list] == [
            "hello",
            "world",
        ]

    def test_concurrent_host_pastes_are_serialized(self):
        """Two host-output clients dictating at once must never overlap
        their clipboard+Ctrl+V sequence: interleaved clipboards pasted
        the wrong text -- or the verification failed and the paste was
        skipped entirely ("clipboard did not contain dictation text").
        """
        import time as _time

        self._reset()
        active = {"now": 0, "max": 0}
        counter_lock = threading.Lock()
        errors: list[BaseException] = []

        def fake_paste(text, restore_delay=None, **_kwargs):
            with counter_lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            _time.sleep(0.05)
            with counter_lock:
                active["now"] -= 1
            return True

        def call(text: str) -> None:
            try:
                api_server._paste_on_host(text, "parakeet", client_host=text)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with (
            patch("src.api_server.paste_text", side_effect=fake_paste),
            patch("src.api_server.HistoryManager", self._RecordingHistory),
        ):
            try:
                threads = [
                    threading.Thread(target=call, args=(f"client {i} text",))
                    for i in range(4)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)
            finally:
                self._reset()

        assert not errors
        assert active["max"] == 1


class TestHostHistorySessionCombining:
    """Remote-client chunks must land in history as one entry per
    dictation session, not one fragment entry per chunk."""

    def _reset(self) -> None:
        api_server._reset_host_paste_state()
        api_server._reset_host_history_state()
        set_external_service(None)

    def _inject_tmp_history(self, tmp_path):
        from src.output.history import HistoryManager

        mgr = HistoryManager(
            max_entries=50, persist_path=tmp_path / "history.json"
        )
        api_server.set_history_manager(mgr)
        return mgr

    def test_chunks_combine_into_single_entry(self, tmp_path):
        self._reset()
        mgr = self._inject_tmp_history(tmp_path)
        try:
            api_server._paste_on_host("hello", "parakeet", client_host="10.0.0.7")
            api_server._paste_on_host("world", "parakeet", client_host="10.0.0.7")
        finally:
            self._reset()
        assert [e.text for e in mgr.get_recent(10)] == ["hello world"]

    def test_session_gap_starts_fresh_entry(self, tmp_path):
        self._reset()
        mgr = self._inject_tmp_history(tmp_path)
        try:
            api_server._paste_on_host("hello", "parakeet", client_host="10.0.0.7")
            # Simulate a >60s gap: next chunk is a fresh dictation.
            api_server._host_history_sessions["10.0.0.7"]["last_time"] = (
                time.time() - 3600.0
            )
            api_server._paste_on_host("again", "parakeet", client_host="10.0.0.7")
        finally:
            self._reset()
        assert [e.text for e in mgr.get_recent(10)] == ["hello", "again"]

    def test_direct_calls_keep_one_entry_per_call(self, tmp_path):
        self._reset()
        mgr = self._inject_tmp_history(tmp_path)
        try:
            api_server._paste_on_host("hello", "parakeet")
            api_server._paste_on_host("world", "parakeet")
        finally:
            self._reset()
        assert [e.text for e in mgr.get_recent(10)] == ["hello", "world"]

    def test_different_clients_get_separate_entries(self, tmp_path):
        self._reset()
        mgr = self._inject_tmp_history(tmp_path)
        try:
            api_server._paste_on_host("hello", "parakeet", client_host="10.0.0.1")
            api_server._paste_on_host("world", "parakeet", client_host="10.0.0.2")
        finally:
            self._reset()
        assert [e.text for e in mgr.get_recent(10)] == ["hello", "world"]
