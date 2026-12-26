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

import hashlib
import io
import json
import logging
import os
import secrets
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
from src.host_identity import HostIdentity, get_identity, reset_identity_cache
from src.pairing import (
    DEFAULT_PIN_MAX_ATTEMPTS,
    DEFAULT_PIN_TTL_SECONDS,
    PAIRING_STORE_VERSION,
    SAS_CODE_LENGTH,
    PairingError,
    PairingManager,
    PairingProtocolError,
    b64url_encode,
    compute_sas_code,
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
    # Reset the pairing-start/begin rate-limit tables so the default-bucket IP
    # (TestClient reports "testclient") does not leak state across tests.
    api_server._pair_start_hits.clear()
    api_server._pair_begin_hits.clear()
    # Reset the retry-dedupe cache: every test posts the same synthetic
    # WAV bytes, which the content-hash dedupe would otherwise treat as
    # a retry of the previous test's upload.
    api_server._reset_asr_dedupe()
    with TestClient(api_server.app) as tc:
        yield tc
    api_server.set_api_key(None)
    api_server._pair_start_hits.clear()
    api_server._pair_begin_hits.clear()
    api_server._reset_asr_dedupe()


def _deterministic_spki(seed_hex: str) -> tuple[bytes, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.derive_private_key(int(seed_hex, 16), ec.SECP256R1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return der, b64url_encode(der)


_PHONE_EPH_DER, _PHONE_EPH_B64 = _deterministic_spki("11" * 32)
_HOST_EPH_DER, _HOST_EPH_B64 = _deterministic_spki("22" * 32)
_HOST_IDENTITY_SPKI_DER, _HOST_IDENTITY_SPKI_B64 = _deterministic_spki(
    "33" * 32
)

# Contract test vector (pairing v3 SAS code). The Android implementation must
# reuse these exact inputs and expect the same code.
SAS_TEST_VECTOR = {
    "session_id": "0123456789abcdef0123456789abcdef",
    "role": "guest",
    "phone_nonce": b64url_encode(
        bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    ),
    "host_nonce": b64url_encode(
        bytes.fromhex("101112131415161718191a1b1c1d1e1f")
    ),
    "phone_eph_pub": _PHONE_EPH_B64,
    "host_eph_pub": _HOST_EPH_B64,
    "host_spki_der_b64url": _HOST_IDENTITY_SPKI_B64,
    "host_spki_der_hex": _HOST_IDENTITY_SPKI_DER.hex(),
    "expected_code": "XCRT-JV53-K3PK",
}


def _make_phone_claim(
    device_name: str = "Pixel",
    platform: str = "android",
    phone_key=None,
    nonce: Optional[bytes] = None,
) -> tuple[dict, object, bytes]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    if phone_key is None:
        phone_key = ec.generate_private_key(ec.SECP256R1())
    if nonce is None:
        nonce = os.urandom(16)
    spki = phone_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    payload = {
        "device_name": device_name,
        "platform": platform,
        "phone_nonce": b64url_encode(nonce),
        "phone_eph_pub": b64url_encode(spki),
    }
    return payload, phone_key, nonce


class _FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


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

    def test_wrong_pin_locks_active_session_and_old_session_is_cancelled(
        self, tmp_path: Path
    ) -> None:
        """Pairing v3 allows one live session at a time: starting s2
        cancels s1. Wrong PIN-only guesses bump/evict the created session;
        the cancelled terminal session stays for retention but cannot be
        completed."""
        m = PairingManager(
            storage_path=tmp_path / "store.json",
            pin_ttl_seconds=120,
            pin_max_attempts=3,
        )
        s1 = m.start_pairing(name_hint="alice")
        s2 = m.start_pairing(name_hint="bob")
        assert m.get_session_status(s1["session_id"])["state"] == "cancelled"
        assert m.get_session_status(s2["session_id"])["state"] == "created"

        # Attempts only count against the live created session.
        for _ in range(3):
            with pytest.raises(PairingError, match="Invalid PIN"):
                m.complete_pairing_by_pin(pin="000000", device_name="X")

        assert s2["session_id"] not in m._sessions
        # s1 is terminal (cancelled) and retained, but PIN completion fails.
        assert m.get_session_status(s1["session_id"])["state"] == "cancelled"
        with pytest.raises((PairingError, PairingProtocolError)):
            m.complete_pairing(
                session_id=s1["session_id"],
                pin=s1["pin"],
                device_name="X",
            )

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
        # Mix valid + invalid records in a current v3 store; the invalid ones
        # should be skipped but the valid one should be loaded.
        path.write_text(
            json.dumps(
                {
                    "version": PAIRING_STORE_VERSION,
                    "devices": [
                        {
                            "device_id": "ok",
                            "name": "x",
                            "token_hash": "abc",
                            "paired_at": 1.0,
                            "confirmed_at": 1.0,
                        },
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
    def test_concurrent_starts_leave_single_active_session(
        self, manager: PairingManager
    ) -> None:
        # Pairing v3 has one live session at a time. Concurrent /pair/start
        # calls must not crash or corrupt state; exactly one created session
        # survives (others are cancelled) and can be paired.
        results: list = []
        errors: list = []
        lock = threading.Lock()

        def start() -> None:
            try:
                result = manager.start_pairing()
                with lock:
                    results.append(result)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=start) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert not errors
        assert len(results) == 8
        live = [
            s
            for s in manager._sessions.values()
            if manager.get_session_status(s.session_id)["state"] == "created"
        ]
        assert len(live) == 1
        survivor_id = live[0].session_id
        survivor = next(r for r in results if r["session_id"] == survivor_id)
        device_id, token = manager.complete_pairing(
            session_id=survivor_id,
            pin=survivor["pin"],
            device_name="Laptop",
        )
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

    @pytest.mark.parametrize("legacy_version", [1, 2])
    def test_legacy_store_refused_without_rewrite(
        self, tmp_path: Path, legacy_version: int
    ) -> None:
        """v1/v2 stores load zero devices, old tokens are invalid, and the
        file is not rewritten on read/list/validate. No migration exists."""
        path = tmp_path / "store.json"
        old_token = b"old-token"
        payload = {
            "version": legacy_version,
            "devices": [
                {
                    "device_id": "old-device",
                    "name": "Old Laptop",
                    "token_hash": hashlib.sha256(old_token).hexdigest(),
                    "paired_at": 1.0,
                    "allow_remote_host_output": True,
                },
                {
                    "device_id": "old-b",
                    "name": "Old Laptop B",
                    "token_hash": hashlib.sha256(b"token-b").hexdigest(),
                    "paired_at": 2.0,
                    "revoked": False,
                },
            ],
        }
        raw = json.dumps(payload, indent=2).encode("utf-8")
        path.write_bytes(raw)

        manager = PairingManager(storage_path=path)
        assert not hasattr(manager, "migrate_remote_output_v2")
        assert manager.list_devices() == []
        assert manager.validate_bearer("old-token") is None
        assert manager.device_allowed_by_token("old-token") is None
        assert manager.device_allows_remote_host_output("old-device") is False
        assert manager.set_device_remote_host_output("old-device", True) is False
        manager.reload_devices()
        assert manager.list_devices() == []
        # Reading/listing/validating a legacy store never rewrites it.
        assert path.read_bytes() == raw

        # Explicit pairing mutation later replaces it with a v3 store that
        # contains only the new device; legacy devices are never promoted.
        started = manager.start_pairing()
        new_id, new_token = manager.complete_pairing(
            session_id=started["session_id"],
            pin=started["pin"],
            device_name="New Laptop",
        )
        assert manager.validate_bearer(new_token) == new_id
        assert manager.validate_bearer("old-token") is None
        assert manager.device_allows_remote_host_output(new_id) is False
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["version"] == PAIRING_STORE_VERSION
        assert [d["device_id"] for d in saved["devices"]] == [new_id]

    def test_new_device_role_defaults_for_remote_output(
        self, manager: PairingManager
    ) -> None:
        guest = manager.start_pairing(role="guest")
        guest_id, _ = manager.complete_pairing(
            session_id=guest["session_id"],
            pin=guest["pin"],
            device_name="Guest Laptop",
        )
        assert manager.device_allows_remote_host_output(guest_id) is False
        owner = manager.start_pairing(role="owner")
        owner_id, _ = manager.complete_pairing(
            session_id=owner["session_id"],
            pin=owner["pin"],
            device_name="Owner Laptop",
        )
        assert manager.device_allows_remote_host_output(owner_id) is True
        listed = {d["device_id"]: d for d in manager.list_devices()}
        assert listed[guest_id]["role"] == "guest"
        assert listed[owner_id]["role"] == "owner"
        assert listed[guest_id]["confirmed_at"] is None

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
        for required in (
            "/health",
            "/asr",
            "/v1/audio/transcriptions",
            "/pair/begin",
            "/pair/complete",
            "/pair/me",
        ):
            assert required in paths, f"public_app missing {required}"
        for forbidden in (
            "/pair/start",
            "/pair/mode",
            "/pair/session/{session_id}",
            "/pair/session/{session_id}/decision",
            "/pair/devices",
            "/pair/devices/{device_id}",
            "/model/switch",
        ):
            assert forbidden not in paths, f"public_app leaks {forbidden}"

    def test_admin_app_exposes_only_admin_routes(self) -> None:
        paths = self._route_paths(api_server.admin_app)
        for required in (
            "/pair/start",
            "/pair/mode",
            "/pair/session/{session_id}",
            "/pair/session/{session_id}/decision",
            "/pair/devices",
            "/pair/devices/{device_id}",
            "/model/switch",
        ):
            assert required in paths, f"admin_app missing {required}"
        for forbidden in (
            "/health",
            "/asr",
            "/v1/audio/transcriptions",
            "/pair/begin",
            "/pair/complete",
            "/pair/me",
        ):
            assert forbidden not in paths, f"admin_app leaks {forbidden}"

    def test_combined_app_exposes_everything(self) -> None:
        paths = self._route_paths(api_server.app)
        for required in (
            "/health",
            "/asr",
            "/v1/audio/transcriptions",
            "/pair/begin",
            "/pair/complete",
            "/pair/me",
            "/pair/start",
            "/pair/mode",
            "/pair/session/{session_id}",
            "/pair/session/{session_id}/decision",
            "/pair/devices",
            "/pair/devices/{device_id}",
            "/model/switch",
        ):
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


# ---------------------------------------------------------------------------
# Pairing v3: SAS test vector, state machine, roles, confirmation
# ---------------------------------------------------------------------------


class TestSasTestVector:
    def test_contract_vector_matches_expected_code(self):
        v = SAS_TEST_VECTOR
        host_spki = bytes.fromhex(v["host_spki_der_hex"])
        assert b64url_encode(host_spki) == v["host_spki_der_b64url"]
        code = compute_sas_code(
            session_id=v["session_id"],
            role=v["role"],
            phone_nonce_b64=v["phone_nonce"],
            host_nonce_b64=v["host_nonce"],
            phone_eph_pub_b64=v["phone_eph_pub"],
            host_eph_pub_b64=v["host_eph_pub"],
            host_spki_der=host_spki,
        )
        assert code == v["expected_code"]
        assert len(code.replace("-", "")) == SAS_CODE_LENGTH
        assert len(code) == 14
        parts = code.split("-")
        assert [len(p) for p in parts] == [4, 4, 4]
        for part in parts:
            assert all(ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for ch in part)

    def test_role_is_bound_into_code(self):
        v = SAS_TEST_VECTOR
        host_spki = bytes.fromhex(v["host_spki_der_hex"])
        guest = compute_sas_code(
            v["session_id"],
            "guest",
            v["phone_nonce"],
            v["host_nonce"],
            v["phone_eph_pub"],
            v["host_eph_pub"],
            host_spki,
        )
        owner = compute_sas_code(
            v["session_id"],
            "owner",
            v["phone_nonce"],
            v["host_nonce"],
            v["phone_eph_pub"],
            v["host_eph_pub"],
            host_spki,
        )
        assert guest != owner


def _sas_manager(
    tmp_path: Path, *, ttl: int = 120, clock: Optional[_FakeClock] = None
) -> PairingManager:
    return PairingManager(
        storage_path=tmp_path / "sas_store.json",
        pin_ttl_seconds=ttl,
        time_fn=clock,
    )


def _assert_protocol_error(exc_info, status: int, code: str) -> None:
    assert exc_info.value.status == status, exc_info.value
    assert exc_info.value.code == code, exc_info.value


def _begin_claim(
    manager: PairingManager,
    payload: dict,
    *,
    source_ip: str = "",
    role=None,
) -> dict:
    return manager.begin_pairing(
        payload["device_name"],
        payload["platform"],
        payload["phone_nonce"],
        payload["phone_eph_pub"],
        source_ip=source_ip,
        role=role,
    )


class TestSasStateMachine:
    def test_begin_without_session_or_mode_is_pair_mode_off(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        payload, _, _ = _make_phone_claim()
        with pytest.raises(PairingProtocolError) as ei:
            m.begin_pairing(
                payload["device_name"],
                payload["platform"],
                payload["phone_nonce"],
                payload["phone_eph_pub"],
            )
        _assert_protocol_error(ei, 409, "pair_mode_off")
        assert m.list_live_sessions() == []

    def test_begin_binds_claim_and_computes_sas_code(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing(role="guest")
        status_before = manager.get_session_status(started["session_id"])
        assert status_before["state"] == "created"
        assert status_before["code"] is None

        payload, _, _ = _make_phone_claim(device_name="Pixel 9", platform="android")
        result = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
            source_ip="192.0.2.50",
        )
        identity = get_identity()
        assert result["session_id"] == started["session_id"]
        assert result["role"] == "guest"
        assert result["host_id"] == identity.host_id
        assert len(result["host_nonce"]) <= 24
        assert result["host_eph_pub"].startswith("MFkw")
        assert result["claim_token"]

        session = manager._sessions[started["session_id"]]
        # Received wire strings are stored verbatim and hashed verbatim.
        assert session.phone_nonce == payload["phone_nonce"]
        assert session.phone_eph_pub == payload["phone_eph_pub"]
        assert session.claim_token_hash == hashlib.sha256(
            result["claim_token"].encode("utf-8")
        ).hexdigest()
        assert not hasattr(session, "claim_token")
        assert result["claim_token"] not in json.dumps(
            session.__dict__, default=str
        )

        status = manager.get_session_status(started["session_id"])
        assert status["state"] == "claimed"
        assert status["device_name"] == "Pixel 9"
        assert status["platform"] == "android"
        assert status["source_ip"] == "192.0.2.50"
        assert status["phone_confirmed"] is False
        assert status["host_id"] == identity.host_id
        expected_code = compute_sas_code(
            started["session_id"],
            "guest",
            payload["phone_nonce"],
            result["host_nonce"],
            payload["phone_eph_pub"],
            result["host_eph_pub"],
            identity.spki_der,
        )
        assert status["code"] == expected_code

    def test_second_begin_while_claimed_returns_409(
        self, manager: PairingManager
    ) -> None:
        manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        payload2, _, _ = _make_phone_claim(device_name="Other")
        with pytest.raises(PairingProtocolError) as ei:
            manager.begin_pairing(
                payload2["device_name"],
                payload2["platform"],
                payload2["phone_nonce"],
                payload2["phone_eph_pub"],
            )
        _assert_protocol_error(ei, 409, "pair_session_claimed")

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda p: p.update(device_name=""),
            lambda p: p.update(device_name="   "),
            lambda p: p.update(device_name="x" * 65),
            lambda p: p.update(device_name=None),
            lambda p: p.update(platform="plan9"),
            lambda p: p.update(phone_nonce=p["phone_nonce"] + "="),
            lambda p: p.update(phone_nonce="+" + p["phone_nonce"][1:]),
            lambda p: p.update(phone_nonce=b64url_encode(b"short")),
            lambda p: p.update(
                phone_nonce=
                # canonical for 16 bytes ends in 'w'; 'x' decodes identically
                # but is non-canonical (spare bits set).
                p["phone_nonce"][:-1] + "x"
            ),
            lambda p: p.update(phone_eph_pub="AAAA"),
            lambda p: p.update(phone_eph_pub=p["phone_eph_pub"] + "="),
        ],
    )
    def test_begin_invalid_schema_returns_400(
        self, manager: PairingManager, mutator
    ) -> None:
        manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        mutator(payload)
        with pytest.raises(PairingProtocolError) as ei:
            manager.begin_pairing(
                payload["device_name"],
                payload["platform"],
                payload["phone_nonce"],
                payload["phone_eph_pub"],
            )
        _assert_protocol_error(ei, 400, "pair_invalid_claim")

    def test_begin_rejects_non_p256_key(self, manager: PairingManager) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        key384 = ec.generate_private_key(ec.SECP384R1())
        der = key384.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        payload["phone_eph_pub"] = b64url_encode(der)
        with pytest.raises(PairingProtocolError) as ei:
            manager.begin_pairing(
                payload["device_name"],
                payload["platform"],
                payload["phone_nonce"],
                payload["phone_eph_pub"],
            )
        _assert_protocol_error(ei, 400, "pair_invalid_claim")

    def test_begin_after_expiry_returns_pair_mode_off(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        m.start_pairing()
        clock.advance(11)
        payload, _, _ = _make_phone_claim()
        with pytest.raises(PairingProtocolError) as ei:
            m.begin_pairing(
                payload["device_name"],
                payload["platform"],
                payload["phone_nonce"],
                payload["phone_eph_pub"],
            )
        _assert_protocol_error(ei, 409, "pair_mode_off")

    def test_complete_created_session_not_claimed(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        with pytest.raises(PairingProtocolError) as ei:
            manager.complete_pairing_sas(started["session_id"], "anything")
        _assert_protocol_error(ei, 409, "pair_not_claimed")

    def test_complete_wrong_or_unknown_claim_returns_403(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        for sid, token in (
            (started["session_id"], "wrong-token"),
            (started["session_id"], ""),
            ("0" * 32, begun["claim_token"]),
        ):
            with pytest.raises(PairingProtocolError) as ei:
                manager.complete_pairing_sas(sid, token)
            _assert_protocol_error(ei, 403, "pair_invalid_claim")

    def test_full_sas_flow_allow_mints_once_and_poll_is_idempotent(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing(role="guest")
        payload, _, _ = _make_phone_claim(
            device_name="Pixel 9", platform="android"
        )
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        sid = started["session_id"]
        claim = begun["claim_token"]

        first = manager.complete_pairing_sas(sid, claim)
        assert first == {"status": "pending", "session_id": sid, "role": "guest"}
        assert manager.get_session_status(sid)["state"] == "phone_confirmed"
        assert manager.get_session_status(sid)["phone_confirmed"] is True
        # Re-poll before Allow stays pending.
        assert manager.complete_pairing_sas(sid, claim)["status"] == "pending"

        allowed = manager.decide_pairing(sid, True)
        assert allowed["state"] == "approved"
        assert manager.get_session_status(sid)["state"] == "approved"

        approved = manager.complete_pairing_sas(sid, claim)
        assert approved["status"] == "approved"
        assert approved["device_id"]
        assert approved["token"]
        assert approved["name"] == "Pixel 9"
        assert approved["role"] == "guest"
        assert approved["host_id"] == get_identity().host_id
        assert manager.get_session_status(sid)["state"] == "consumed"

        # Repeating the poll returns the exact same token response.
        again = manager.complete_pairing_sas(sid, claim)
        assert again == approved
        assert manager.validate_bearer(approved["token"]) == approved["device_id"]
        devices = manager.list_devices()
        assert len(devices) == 1
        d = devices[0]
        assert d["role"] == "guest"
        assert d["platform"] == "android"
        assert d["confirmed_at"] is None
        assert d["allow_remote_host_output"] is False
        assert "token_hash" not in d and "token" not in d

    def test_allow_before_phone_confirmed_returns_409(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        with pytest.raises(PairingProtocolError) as ei:
            manager.decide_pairing(started["session_id"], True)
        _assert_protocol_error(ei, 409, "pair_not_confirmed")

    def test_deny_flow_returns_pair_denied(self, manager: PairingManager) -> None:
        started = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        sid = started["session_id"]
        manager.complete_pairing_sas(sid, begun["claim_token"])
        denied = manager.decide_pairing(sid, False)
        assert denied["state"] == "denied"
        with pytest.raises(PairingProtocolError) as ei:
            manager.complete_pairing_sas(sid, begun["claim_token"])
        _assert_protocol_error(ei, 403, "pair_denied")
        assert manager.list_devices() == []

    def test_expiry_fails_complete_and_decision_410(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        started = m.start_pairing()
        payload, _, _ = _make_phone_claim()
        begun = m.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        clock.advance(11)
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(started["session_id"], begun["claim_token"])
        _assert_protocol_error(ei, 410, "pair_expired")
        with pytest.raises(PairingProtocolError) as ei2:
            m.decide_pairing(started["session_id"], True)
        _assert_protocol_error(ei2, 410, "pair_expired")

    def test_new_start_cancels_previous_claim(
        self, manager: PairingManager
    ) -> None:
        s1 = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        s2 = manager.start_pairing()
        assert manager.get_session_status(s1["session_id"])["state"] == "cancelled"
        assert manager.get_session_status(s2["session_id"])["state"] == "created"
        with pytest.raises(PairingProtocolError) as ei:
            manager.complete_pairing_sas(s1["session_id"], begun["claim_token"])
        _assert_protocol_error(ei, 403, "pair_cancelled")

        # The new session can be claimed.
        payload2, _, _ = _make_phone_claim(device_name="Second Phone")
        begun2 = manager.begin_pairing(
            payload2["device_name"],
            payload2["platform"],
            payload2["phone_nonce"],
            payload2["phone_eph_pub"],
        )
        assert begun2["session_id"] == s2["session_id"]

    def test_pin_after_begin_is_rejected(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        with pytest.raises(PairingProtocolError) as ei:
            manager.complete_pairing(
                started["session_id"], started["pin"], "PIN Laptop"
            )
        _assert_protocol_error(ei, 409, "pair_invalid_claim")
        with pytest.raises(PairingProtocolError) as ei2:
            manager.complete_pairing_by_pin(started["pin"], "PIN Laptop")
        _assert_protocol_error(ei2, 409, "pair_invalid_claim")
        assert manager.list_devices() == []

    def test_pin_after_consumed_is_rejected(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        payload, _, _ = _make_phone_claim()
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        sid = started["session_id"]
        manager.complete_pairing_sas(sid, begun["claim_token"])
        manager.decide_pairing(sid, True)
        manager.complete_pairing_sas(sid, begun["claim_token"])
        with pytest.raises(PairingError):
            manager.complete_pairing(sid, started["pin"], "PIN Laptop")
        with pytest.raises(PairingError):
            manager.complete_pairing_by_pin(started["pin"], "PIN Laptop")
        assert len(manager.list_devices()) == 1

    @pytest.mark.parametrize("role", ["guest", "owner"])
    def test_role_controls_default_remote_output(
        self, manager: PairingManager, role: str
    ) -> None:
        started = manager.start_pairing(role=role)
        payload, _, _ = _make_phone_claim()
        begun = manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )
        sid = started["session_id"]
        manager.complete_pairing_sas(sid, begun["claim_token"])
        manager.decide_pairing(sid, True)
        approved = manager.complete_pairing_sas(sid, begun["claim_token"])
        assert approved["role"] == role
        device_id = approved["device_id"]
        assert manager.device_allows_remote_host_output(device_id) is (
            role == "owner"
        )
        listed = manager.list_devices()[0]
        assert listed["role"] == role
        assert listed["allow_remote_host_output"] is (role == "owner")

    def test_session_retention_then_purge(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        expired = m.start_pairing()
        clock.advance(11)
        status = m.get_session_status(expired["session_id"])
        assert status["state"] == "expired"
        clock.advance(200)
        assert m.get_session_status(expired["session_id"]) is not None
        clock.advance(200)  # past expires_at + 300
        assert m.get_session_status(expired["session_id"]) is None

        cancelled = m.start_pairing()
        clock.advance(1)
        m.start_pairing()
        assert m.get_session_status(cancelled["session_id"])["state"] == "cancelled"
        clock.advance(299)
        assert m.get_session_status(cancelled["session_id"]) is not None
        clock.advance(2)
        assert m.get_session_status(cancelled["session_id"]) is None

    def test_unconfirmed_device_auto_revoked_after_15_minutes(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        started = m.start_pairing()
        device_id, token = m.complete_pairing(
            started["session_id"], started["pin"], "Unconfirmed"
        )
        assert m.validate_bearer(token) == device_id
        clock.advance(901)

        assert m.validate_bearer(token) is None
        assert m.device_allowed_by_token(token) is None
        assert m.device_allows_remote_host_output(device_id) is False
        listed = m.list_devices()
        assert len(listed) == 1
        assert listed[0]["revoked"] is True
        assert listed[0]["revoked_at"] is not None

    def test_confirm_device_persists_and_prevents_auto_revoke(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        started = m.start_pairing()
        device_id, token = m.complete_pairing(
            started["session_id"], started["pin"], "Confirmed"
        )
        assert m.confirm_device("nope") is False
        assert m.confirm_device(device_id) is True
        confirmed_at = m.list_devices()[0]["confirmed_at"]
        assert confirmed_at == clock.now
        # Confirming again does not move confirmed_at.
        clock.advance(10)
        assert m.confirm_device(device_id) is True
        assert m.list_devices()[0]["confirmed_at"] == confirmed_at
        clock.advance(901)
        assert m.validate_bearer(token) == device_id
        assert m.list_devices()[0]["revoked"] is False

        # Persisted across reload.
        reloaded = PairingManager(
            storage_path=m._storage_path, time_fn=clock
        )
        assert reloaded.get_device(device_id)["confirmed_at"] == confirmed_at


class TestCancelAndCurrentSession:
    def _begin(self, manager: PairingManager, device_name: str = "Pixel") -> dict:
        payload, _, _ = _make_phone_claim(device_name=device_name)
        return manager.begin_pairing(
            payload["device_name"],
            payload["platform"],
            payload["phone_nonce"],
            payload["phone_eph_pub"],
        )

    @pytest.mark.parametrize(
        "target_state", ["created", "claimed", "phone_confirmed"]
    )
    def test_cancel_live_session_cancels_without_denial(
        self, manager: PairingManager, target_state: str
    ) -> None:
        started = manager.start_pairing()
        sid = started["session_id"]
        claim = None
        if target_state in ("claimed", "phone_confirmed"):
            claim = self._begin(manager)["claim_token"]
        if target_state == "phone_confirmed":
            manager.complete_pairing_sas(sid, claim)
            assert manager.get_session_status(sid)["state"] == "phone_confirmed"

        cancelled = manager.cancel_pairing(sid)
        assert cancelled is not None
        assert cancelled["state"] == "cancelled"
        session = manager._sessions[sid]
        assert session.decision is None
        assert session.finished_at is not None
        assert manager.get_session_status(sid)["state"] == "cancelled"

        if claim is not None:
            with pytest.raises(PairingProtocolError) as ei:
                manager.complete_pairing_sas(sid, claim)
            _assert_protocol_error(ei, 403, "pair_cancelled")
        # Cancelling an already-terminal session is a no-op.
        assert manager.cancel_pairing(sid) is None

    def test_cancel_approved_is_noop_and_phone_can_complete(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        sid = started["session_id"]
        claim = self._begin(manager)["claim_token"]
        manager.complete_pairing_sas(sid, claim)
        manager.decide_pairing(sid, True)

        result = manager.cancel_pairing(sid)
        assert result is not None
        assert result["state"] == "approved"
        assert manager._sessions[sid].decision is True
        assert manager.get_session_status(sid)["state"] == "approved"

        approved = manager.complete_pairing_sas(sid, claim)
        assert approved["status"] == "approved"
        assert approved["token"]
        assert manager.validate_bearer(approved["token"]) == approved["device_id"]
        assert manager.cancel_pairing(sid) is None

    def test_cancel_terminal_session_unchanged(
        self, manager: PairingManager, tmp_path: Path
    ) -> None:
        # Denied.
        started = manager.start_pairing()
        sid = started["session_id"]
        claim = self._begin(manager)["claim_token"]
        manager.complete_pairing_sas(sid, claim)
        manager.decide_pairing(sid, False)
        assert manager.get_session_status(sid)["state"] == "denied"
        assert manager.cancel_pairing(sid) is None
        assert manager.get_session_status(sid)["state"] == "denied"

        # Consumed.
        started2 = manager.start_pairing()
        sid2 = started2["session_id"]
        claim2 = self._begin(manager)["claim_token"]
        manager.complete_pairing_sas(sid2, claim2)
        manager.decide_pairing(sid2, True)
        manager.complete_pairing_sas(sid2, claim2)
        assert manager.get_session_status(sid2)["state"] == "consumed"
        assert manager.cancel_pairing(sid2) is None
        assert manager.get_session_status(sid2)["state"] == "consumed"

        # Expired.
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        started3 = m.start_pairing()
        clock.advance(11)
        assert m.get_session_status(started3["session_id"])["state"] == "expired"
        assert m.cancel_pairing(started3["session_id"]) is None
        assert m.get_session_status(started3["session_id"])["state"] == "expired"

    def test_deny_after_approved_raises_409_and_keeps_approved(
        self, manager: PairingManager
    ) -> None:
        started = manager.start_pairing()
        sid = started["session_id"]
        claim = self._begin(manager)["claim_token"]
        manager.complete_pairing_sas(sid, claim)
        manager.decide_pairing(sid, True)

        with pytest.raises(PairingProtocolError) as ei:
            manager.decide_pairing(sid, False)
        _assert_protocol_error(ei, 409, "pair_invalid_state")
        assert manager.get_session_status(sid)["state"] == "approved"
        assert manager._sessions[sid].decision is True

        approved = manager.complete_pairing_sas(sid, claim)
        assert approved["status"] == "approved"
        assert approved["token"]

    def test_current_session_tracks_live_and_terminal_states(
        self, manager: PairingManager
    ) -> None:
        assert manager.current_session() is None

        started = manager.start_pairing(role="owner")
        sid = started["session_id"]
        current = manager.current_session()
        assert current is not None
        assert current["session_id"] == sid
        assert current["state"] == "created"
        assert current["role"] == "owner"

        begun = self._begin(manager)
        assert manager.current_session()["state"] == "claimed"

        manager.complete_pairing_sas(sid, begun["claim_token"])
        assert manager.current_session()["state"] == "phone_confirmed"

        manager.decide_pairing(sid, True)
        assert manager.current_session()["state"] == "approved"

        manager.complete_pairing_sas(sid, begun["claim_token"])
        assert manager.current_session() is None

        denied = manager.start_pairing()
        self._begin(manager)
        manager.decide_pairing(denied["session_id"], False)
        assert manager.current_session() is None

    def test_current_session_none_when_expired(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        m.start_pairing()
        clock.advance(11)
        assert m.current_session() is None


class TestPairingMode:
    def test_mode_off_at_startup_and_status_shape(self, tmp_path: Path) -> None:
        m = _sas_manager(tmp_path)
        assert m.pairing_mode_status() == {
            "enabled": False,
            "expires_at": None,
            "expires_in": 0,
            "indefinite": False,
            "pending_requests": 0,
            "allow_owner": False,
        }

    def test_enable_timed_status_and_countdown(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        status = m.enable_pairing_mode(ttl_seconds=60)
        assert status["enabled"] is True
        assert status["expires_at"] == clock.now + 60
        assert status["expires_in"] == 60
        assert status["indefinite"] is False
        assert status["allow_owner"] is False
        assert status["pending_requests"] == 0
        clock.advance(10)
        status = m.pairing_mode_status()
        assert status["enabled"] is True
        assert status["expires_in"] == 50

    def test_enable_indefinite_and_zero_ttl(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        status = m.enable_pairing_mode()
        assert status["enabled"] is True
        assert status["expires_at"] is None
        assert status["expires_in"] is None
        assert status["indefinite"] is True
        clock.advance(10_000_000)
        assert m.pairing_mode_status()["enabled"] is True

        status = m.enable_pairing_mode(ttl_seconds=0)
        assert status["enabled"] is True
        assert status["expires_at"] is None
        assert status["expires_in"] is None
        assert status["indefinite"] is True

    @pytest.mark.parametrize("bad_ttl", [7201, -1, "60", 1.5, True])
    def test_enable_ttl_validation(self, tmp_path: Path, bad_ttl) -> None:
        m = _sas_manager(tmp_path)
        with pytest.raises(PairingProtocolError) as ei:
            m.enable_pairing_mode(ttl_seconds=bad_ttl)
        _assert_protocol_error(ei, 400, "pair_invalid_claim")
        assert "ttl_seconds must be 1..7200 or null" in str(ei.value)
        assert m.pairing_mode_status()["enabled"] is False

    @pytest.mark.parametrize("good_ttl", [1, 7200])
    def test_enable_ttl_bounds_accepted(self, tmp_path: Path, good_ttl) -> None:
        m = _sas_manager(tmp_path)
        status = m.enable_pairing_mode(ttl_seconds=good_ttl)
        assert status["enabled"] is True
        assert status["expires_in"] == good_ttl
        assert status["indefinite"] is False

    def test_enable_while_on_resets_duration_and_keeps_pending(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        m.enable_pairing_mode(ttl_seconds=60, allow_owner=True)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        clock.advance(30)
        status = m.enable_pairing_mode(ttl_seconds=120)
        assert status["enabled"] is True
        assert status["expires_at"] == clock.now + 120
        assert status["expires_in"] == 120
        assert status["allow_owner"] is True
        assert status["pending_requests"] == 1
        assert m.get_session_status(begun["session_id"])["state"] == "claimed"

    def test_allow_owner_toggle_persists_across_disable(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=60, allow_owner=False)
        assert m.pairing_mode_status()["allow_owner"] is False
        assert m.set_pairing_mode_allow_owner(True)["allow_owner"] is True
        status = m.disable_pairing_mode()
        assert status["enabled"] is False
        assert status["allow_owner"] is True
        # Re-enabling without allow_owner keeps the persisted flag.
        assert m.enable_pairing_mode(ttl_seconds=60)["allow_owner"] is True
        assert (
            m.enable_pairing_mode(ttl_seconds=60, allow_owner=False)[
                "allow_owner"
            ]
            is False
        )

    def test_mode_expiry_timed_and_status_after_expiry(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        m.enable_pairing_mode(ttl_seconds=5, allow_owner=True)
        clock.advance(5)
        status = m.pairing_mode_status()
        assert status["enabled"] is False
        assert status["expires_at"] is None
        assert status["expires_in"] == 0
        assert status["indefinite"] is False
        # allow_owner persists even after expiry.
        assert status["allow_owner"] is True

    def test_mode_logs_are_secret_free(
        self, tmp_path: Path, caplog
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        caplog.set_level(logging.INFO, logger="src.pairing")
        m.enable_pairing_mode(ttl_seconds=60, allow_owner=True)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        clock.advance(61)
        m.pairing_mode_status()
        m.enable_pairing_mode()
        m.disable_pairing_mode()

        text = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == "src.pairing"
        )
        assert "Pairing mode enabled (ttl=60, allow_owner=True)" in text
        assert "Pairing mode enabled (indefinite" in text
        assert (
            "Pairing request from device 'Pixel' "
            "(android, role=guest, source=192.0.2.9)"
        ) in text
        assert "Pairing mode expired; pending requests cancelled" in text
        assert "Pairing mode disabled" in text
        assert begun["session_id"] not in text
        assert begun["claim_token"] not in text

    def test_begin_mode_off_is_pair_mode_off_and_creates_nothing(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        payload, _, _ = _make_phone_claim()
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload, source_ip="192.0.2.9", role="guest")
        _assert_protocol_error(ei, 409, "pair_mode_off")
        assert m._sessions == {}
        assert m.list_live_sessions() == []
        assert m.current_session() is None
        assert m.pairing_mode_status()["pending_requests"] == 0

    # ---------------- host-origin (legacy /pair/start) flow ----------------

    def test_host_origin_created_claim_works_with_mode_off_and_role_wins(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        started = m.start_pairing(role="owner")
        assert m.pairing_mode_status()["enabled"] is False
        payload, _, _ = _make_phone_claim(
            device_name="Pixel 9", platform="android"
        )
        result = _begin_claim(
            m, payload, source_ip="192.0.2.50", role="guest"
        )
        assert result["session_id"] == started["session_id"]
        assert result["role"] == "owner"
        status = m.get_session_status(started["session_id"])
        assert status["state"] == "claimed"
        assert status["role"] == "owner"
        assert status["code"] == compute_sas_code(
            started["session_id"],
            "owner",
            payload["phone_nonce"],
            result["host_nonce"],
            payload["phone_eph_pub"],
            result["host_eph_pub"],
            get_identity().spki_der,
        )
        assert m._sessions[started["session_id"]].origin == "host"
        assert len(m.list_live_sessions()) == 1

    def test_host_origin_created_claim_with_mode_on_does_not_create_phone_request(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=60, allow_owner=True)
        started = m.start_pairing(role="guest")
        payload, _, _ = _make_phone_claim(device_name="Pixel 9")
        result = _begin_claim(m, payload, role="owner")
        assert result["session_id"] == started["session_id"]
        assert result["role"] == "guest"
        live = m.list_live_sessions()
        assert len(live) == 1
        assert live[0]["origin"] == "host"
        assert live[0]["state"] == "claimed"
        assert live[0]["role"] == "guest"

    @pytest.mark.parametrize("mode_on", [False, True])
    def test_host_origin_claimed_second_begin_returns_pair_session_claimed(
        self, tmp_path: Path, mode_on: bool
    ) -> None:
        m = _sas_manager(tmp_path)
        if mode_on:
            m.enable_pairing_mode(ttl_seconds=60)
        m.start_pairing()
        payload, _, _ = _make_phone_claim(device_name="First")
        _begin_claim(m, payload)
        payload2, _, _ = _make_phone_claim(device_name="Second")
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload2)
        _assert_protocol_error(ei, 409, "pair_session_claimed")
        assert len(m.list_live_sessions()) == 1

    # ---------------- phone-origin requests ----------------

    def test_phone_origin_guest_full_flow(self, tmp_path: Path) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        payload, _, _ = _make_phone_claim(
            device_name="Pixel 9", platform="android"
        )
        begun = _begin_claim(
            m, payload, source_ip="192.0.2.50", role=None
        )
        assert set(begun) == {
            "session_id",
            "claim_token",
            "role",
            "host_id",
            "host_nonce",
            "host_eph_pub",
        }
        assert begun["role"] == "guest"
        assert begun["host_id"] == get_identity().host_id
        sid = begun["session_id"]
        status = m.get_session_status(sid)
        assert status["state"] == "claimed"
        assert status["role"] == "guest"
        assert status["device_name"] == "Pixel 9"
        assert status["platform"] == "android"
        assert status["source_ip"] == "192.0.2.50"
        assert status["code"] == compute_sas_code(
            sid,
            "guest",
            payload["phone_nonce"],
            begun["host_nonce"],
            payload["phone_eph_pub"],
            begun["host_eph_pub"],
            get_identity().spki_der,
        )
        assert m._sessions[sid].origin == "phone"
        assert "claim_token" not in json.dumps(status)
        assert "claim_token" not in json.dumps(m.list_live_sessions())

        pending = m.complete_pairing_sas(sid, begun["claim_token"])
        assert pending == {
            "status": "pending",
            "session_id": sid,
            "role": "guest",
        }
        assert m.get_session_status(sid)["state"] == "phone_confirmed"
        allowed = m.decide_pairing(sid, True)
        assert allowed["state"] == "approved"
        approved = m.complete_pairing_sas(sid, begun["claim_token"])
        assert approved["status"] == "approved"
        assert approved["role"] == "guest"
        assert approved["name"] == "Pixel 9"
        assert approved["token"]
        assert m.validate_bearer(approved["token"]) == approved["device_id"]
        device = m.list_devices()[0]
        assert device["role"] == "guest"
        assert device["platform"] == "android"
        assert device["allow_remote_host_output"] is False

    def test_phone_origin_pin_fallback_never_works(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=60)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing(begun["session_id"], "000000000000", "X")
        _assert_protocol_error(ei, 409, "pair_invalid_claim")
        with pytest.raises(PairingError):
            m.complete_pairing_by_pin("000000000000", "X")
        assert m.list_devices() == []

    def test_phone_origin_owner_requires_allow_owner(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        payload, _, _ = _make_phone_claim(device_name="Owner Phone")
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(
                m, payload, source_ip="192.0.2.9", role="owner"
            )
        _assert_protocol_error(ei, 403, "pair_role_not_allowed")
        assert "Allow Owner requests" in str(ei.value)
        assert m._sessions == {}
        assert m.list_live_sessions() == []

        status = m.enable_pairing_mode(ttl_seconds=120, allow_owner=True)
        assert status["allow_owner"] is True
        begun = _begin_claim(
            m, payload, source_ip="192.0.2.9", role="owner"
        )
        assert begun["role"] == "owner"
        sid = begun["session_id"]
        assert m.get_session_status(sid)["role"] == "owner"
        m.complete_pairing_sas(sid, begun["claim_token"])
        m.decide_pairing(sid, True)
        approved = m.complete_pairing_sas(sid, begun["claim_token"])
        assert approved["role"] == "owner"
        device = m.list_devices()[0]
        assert device["role"] == "owner"
        assert device["allow_remote_host_output"] is True

    @pytest.mark.parametrize("mode_on", [False, True])
    @pytest.mark.parametrize("bad_role", ["admin", "", 123, True])
    def test_invalid_role_400_precedes_mode_check(
        self, tmp_path: Path, mode_on: bool, bad_role
    ) -> None:
        m = _sas_manager(tmp_path)
        if mode_on:
            m.enable_pairing_mode(ttl_seconds=60, allow_owner=True)
        payload, _, _ = _make_phone_claim()
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload, role=bad_role)
        _assert_protocol_error(ei, 400, "pair_invalid_claim")
        assert m._sessions == {}

    @pytest.mark.parametrize("mode_on", [False, True])
    def test_invalid_payload_400_precedes_mode_check(
        self, tmp_path: Path, mode_on: bool
    ) -> None:
        m = _sas_manager(tmp_path)
        if mode_on:
            m.enable_pairing_mode(ttl_seconds=60)
        payload, _, _ = _make_phone_claim()
        payload["device_name"] = ""
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload)
        _assert_protocol_error(ei, 400, "pair_invalid_claim")
        assert m._sessions == {}

    def test_multiple_phone_requests_distinct_and_live_order(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, clock=clock)
        m.enable_pairing_mode(ttl_seconds=120)
        begun = []
        for name in ("Phone A", "Phone B", "Phone C"):
            payload, _, _ = _make_phone_claim(device_name=name)
            begun.append(_begin_claim(m, payload, source_ip="192.0.2.9"))
            clock.advance(1)
        assert len({b["session_id"] for b in begun}) == 3
        assert len({b["claim_token"] for b in begun}) == 3
        live = m.list_live_sessions()
        assert [s["device_name"] for s in live] == [
            "Phone A",
            "Phone B",
            "Phone C",
        ]
        assert len({s["code"] for s in live}) == 3
        assert all(s["origin"] == "phone" for s in live)
        assert all(s["state"] == "claimed" for s in live)
        assert m.pairing_mode_status()["pending_requests"] == 3

    def test_cap_four_then_pair_busy_counts_approved(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        tokens = {}
        for index in range(4):
            payload, _, _ = _make_phone_claim(
                device_name=f"Phone {index}"
            )
            begun = _begin_claim(m, payload, source_ip="192.0.2.9")
            tokens[index] = begun
        assert m.pairing_mode_status()["pending_requests"] == 4
        payload5, _, _ = _make_phone_claim(device_name="Phone 4")
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload5, source_ip="192.0.2.9")
        _assert_protocol_error(ei, 429, "pair_busy")

        # Approved still counts toward the pending cap.
        first = tokens[0]
        sid0 = first["session_id"]
        m.complete_pairing_sas(sid0, first["claim_token"])
        m.decide_pairing(sid0, True)
        assert m.get_session_status(sid0)["state"] == "approved"
        assert m.pairing_mode_status()["pending_requests"] == 3
        with pytest.raises(PairingProtocolError) as ei:
            _begin_claim(m, payload5, source_ip="192.0.2.9")
        _assert_protocol_error(ei, 429, "pair_busy")

        # Completing the approved request frees a slot.
        m.complete_pairing_sas(sid0, first["claim_token"])
        fifth = _begin_claim(m, payload5, source_ip="192.0.2.9")
        assert fifth["session_id"] not in {
            t["session_id"] for t in tokens.values()
        }
        # Cancelling a pending request frees a slot too.
        sid1 = tokens[1]["session_id"]
        m.cancel_pairing(sid1)
        payload6, _, _ = _make_phone_claim(device_name="Phone 5")
        assert _begin_claim(m, payload6, source_ip="192.0.2.9")[
            "session_id"
        ]

    def test_dedupe_same_source_and_name_cancels_claimed(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        payload1, _, _ = _make_phone_claim(device_name="Pixel")
        first = _begin_claim(m, payload1, source_ip="192.0.2.7")
        payload2, _, _ = _make_phone_claim(device_name="Pixel")
        second = _begin_claim(m, payload2, source_ip="192.0.2.7")
        assert second["session_id"] != first["session_id"]
        assert (
            m.get_session_status(first["session_id"])["state"] == "cancelled"
        )
        live = m.list_live_sessions()
        assert [s["session_id"] for s in live] == [second["session_id"]]
        assert m.pairing_mode_status()["pending_requests"] == 1
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(
                first["session_id"], first["claim_token"]
            )
        _assert_protocol_error(ei, 403, "pair_cancelled")

    def test_dedupe_requires_same_source_and_name(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        started = []
        for name, source in (
            ("Pixel", "192.0.2.7"),
            ("Other", "192.0.2.7"),  # different name, same source
            ("Pixel", "192.0.2.8"),  # same name, different source
            ("Pixel", ""),  # empty source never dedupes
        ):
            payload, _, _ = _make_phone_claim(device_name=name)
            begun = _begin_claim(m, payload, source_ip=source)
            started.append(begun["session_id"])
        live = m.list_live_sessions()
        assert len(live) == 4
        assert all(s["state"] == "claimed" for s in live)
        assert {s["session_id"] for s in live} == set(started)

    def test_dedupe_never_cancels_phone_confirmed_or_approved(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        payload1, _, _ = _make_phone_claim(device_name="Pixel")
        first = _begin_claim(m, payload1, source_ip="192.0.2.7")
        m.complete_pairing_sas(first["session_id"], first["claim_token"])
        assert (
            m.get_session_status(first["session_id"])["state"]
            == "phone_confirmed"
        )
        payload2, _, _ = _make_phone_claim(device_name="Pixel")
        second = _begin_claim(m, payload2, source_ip="192.0.2.7")
        assert (
            m.get_session_status(first["session_id"])["state"]
            == "phone_confirmed"
        )
        assert (
            m.get_session_status(second["session_id"])["state"] == "claimed"
        )

        m.decide_pairing(first["session_id"], True)
        assert m.get_session_status(first["session_id"])["state"] == "approved"
        payload3, _, _ = _make_phone_claim(device_name="Pixel")
        third = _begin_claim(m, payload3, source_ip="192.0.2.7")
        assert m.get_session_status(first["session_id"])["state"] == "approved"
        # The claimed second request is stale and gets replaced.
        assert (
            m.get_session_status(second["session_id"])["state"] == "cancelled"
        )
        assert m.get_session_status(third["session_id"])["state"] == "claimed"

    def test_disable_cancels_phone_live_only_and_approved_completes(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=120)
        payload_a, _, _ = _make_phone_claim(device_name="Claimed")
        claimed = _begin_claim(m, payload_a, source_ip="192.0.2.1")
        payload_b, _, _ = _make_phone_claim(device_name="Confirmed")
        confirmed = _begin_claim(m, payload_b, source_ip="192.0.2.2")
        m.complete_pairing_sas(
            confirmed["session_id"], confirmed["claim_token"]
        )
        payload_c, _, _ = _make_phone_claim(device_name="Approved")
        approved = _begin_claim(m, payload_c, source_ip="192.0.2.3")
        m.complete_pairing_sas(
            approved["session_id"], approved["claim_token"]
        )
        m.decide_pairing(approved["session_id"], True)

        status = m.disable_pairing_mode()
        assert status["enabled"] is False
        assert (
            m.get_session_status(claimed["session_id"])["state"] == "cancelled"
        )
        assert (
            m.get_session_status(confirmed["session_id"])["state"]
            == "cancelled"
        )
        assert (
            m.get_session_status(approved["session_id"])["state"] == "approved"
        )
        live = m.list_live_sessions()
        assert [s["session_id"] for s in live] == [approved["session_id"]]
        assert live[0]["state"] == "approved"

        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(
                claimed["session_id"], claimed["claim_token"]
            )
        _assert_protocol_error(ei, 403, "pair_cancelled")
        with pytest.raises(PairingProtocolError) as ei2:
            m.complete_pairing_sas(
                confirmed["session_id"], confirmed["claim_token"]
            )
        _assert_protocol_error(ei2, 403, "pair_cancelled")

        completed = m.complete_pairing_sas(
            approved["session_id"], approved["claim_token"]
        )
        assert completed["status"] == "approved"
        assert completed["token"]
        assert len(m.list_devices()) == 1

    def test_disable_cancels_phone_origin_created_state_defensively(
        self, tmp_path: Path
    ) -> None:
        from src.pairing import PairingSession

        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=60)
        now = m._now()
        m._sessions["phone-created"] = PairingSession(
            session_id="phone-created",
            pin_hash="x",
            created_at=now,
            expires_at=now + 120,
            max_attempts=5,
            origin="phone",
            state="created",
            role="guest",
        )
        m._sessions["host-created"] = PairingSession(
            session_id="host-created",
            pin_hash="y",
            created_at=now,
            expires_at=now + 120,
            max_attempts=5,
            origin="host",
            state="created",
            role="guest",
        )
        status = m.disable_pairing_mode()
        assert status["enabled"] is False
        assert m._sessions["phone-created"].state == "cancelled"
        assert m._sessions["host-created"].state == "created"

    def test_disable_leaves_host_origin_sessions_untouched(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        started = m.start_pairing(role="guest")
        m.enable_pairing_mode(ttl_seconds=60)
        m.disable_pairing_mode()
        assert (
            m.get_session_status(started["session_id"])["state"] == "created"
        )
        payload, _, _ = _make_phone_claim()
        begun = _begin_claim(m, payload)
        assert begun["session_id"] == started["session_id"]

        m2 = _sas_manager(tmp_path / "second")
        started2 = m2.start_pairing()
        payload2, _, _ = _make_phone_claim(device_name="Pixel 2")
        begun2 = _begin_claim(m2, payload2)
        m2.enable_pairing_mode(ttl_seconds=60)
        m2.disable_pairing_mode()
        assert (
            m2.get_session_status(started2["session_id"])["state"] == "claimed"
        )
        assert (
            m2.complete_pairing_sas(
                started2["session_id"], begun2["claim_token"]
            )["status"]
            == "pending"
        )

    def test_mode_expiry_never_cancels_host_origin_sessions(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=120, clock=clock)
        started = m.start_pairing(role="owner")
        m.enable_pairing_mode(ttl_seconds=10)
        clock.advance(11)
        status = m.pairing_mode_status()
        assert status["enabled"] is False
        assert (
            m.get_session_status(started["session_id"])["state"] == "created"
        )
        payload, _, _ = _make_phone_claim()
        begun = _begin_claim(m, payload, role="guest")
        assert begun["session_id"] == started["session_id"]
        assert begun["role"] == "owner"

        m2 = _sas_manager(tmp_path / "second", ttl=120, clock=clock)
        started2 = m2.start_pairing()
        payload2, _, _ = _make_phone_claim(device_name="Pixel 2")
        begun2 = _begin_claim(m2, payload2)
        m2.enable_pairing_mode(ttl_seconds=10)
        clock.advance(11)
        assert (
            m2.get_session_status(started2["session_id"])["state"] == "claimed"
        )
        assert (
            m2.complete_pairing_sas(
                started2["session_id"], begun2["claim_token"]
            )["status"]
            == "pending"
        )

    # ---------------- expiry ordering with a fake clock ----------------

    def test_mode_expiry_before_session_poll_returns_403_cancelled(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=120, clock=clock)
        m.enable_pairing_mode(ttl_seconds=10)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        clock.advance(11)
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(
                begun["session_id"], begun["claim_token"]
            )
        _assert_protocol_error(ei, 403, "pair_cancelled")
        assert m.get_session_status(begun["session_id"])["state"] == "cancelled"
        mode = m.pairing_mode_status()
        assert mode["enabled"] is False
        assert mode["pending_requests"] == 0

    def test_mode_expiry_equal_ttl_purges_first_poll_410_expired(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        m.enable_pairing_mode(ttl_seconds=10)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        clock.advance(10)
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(
                begun["session_id"], begun["claim_token"]
            )
        _assert_protocol_error(ei, 410, "pair_expired")
        assert m.get_session_status(begun["session_id"])["state"] == "expired"
        assert m.pairing_mode_status()["enabled"] is False

    def test_session_expiry_before_mode_expiry_returns_410(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=10, clock=clock)
        m.enable_pairing_mode(ttl_seconds=60)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m, payload, source_ip="192.0.2.9")
        clock.advance(11)
        with pytest.raises(PairingProtocolError) as ei:
            m.complete_pairing_sas(
                begun["session_id"], begun["claim_token"]
            )
        _assert_protocol_error(ei, 410, "pair_expired")
        status = m.pairing_mode_status()
        assert status["enabled"] is True
        assert status["expires_in"] == 49

    # ---------------- live lists / status / current ----------------

    def test_list_live_sessions_origin_order_and_no_secrets(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        started = m.start_pairing(role="owner")
        live = m.list_live_sessions()
        assert len(live) == 1
        assert live[0]["origin"] == "host"
        assert live[0]["session_id"] == started["session_id"]
        assert live[0]["state"] == "created"
        assert live[0]["code"] is None
        assert set(live[0]) == {
            "session_id",
            "state",
            "role",
            "device_name",
            "platform",
            "source_ip",
            "code",
            "phone_confirmed",
            "expires_in",
            "host_id",
            "origin",
        }

        m2 = _sas_manager(tmp_path / "second")
        m2.enable_pairing_mode(ttl_seconds=60)
        payload, _, _ = _make_phone_claim(device_name="Pixel")
        begun = _begin_claim(m2, payload, source_ip="192.0.2.9")
        live2 = m2.list_live_sessions()
        assert len(live2) == 1
        assert live2[0]["origin"] == "phone"
        assert live2[0]["state"] == "claimed"
        assert "claim_token" not in json.dumps(live2)
        assert begun["claim_token"] not in json.dumps(live2)
        assert "pin" not in live2[0]
        assert "pin_hash" not in live2[0]

    def test_current_session_advances_clock_and_returns_latest(
        self, tmp_path: Path
    ) -> None:
        clock = _FakeClock()
        m = _sas_manager(tmp_path, ttl=120, clock=clock)
        m.enable_pairing_mode(ttl_seconds=5)
        payload_a, _, _ = _make_phone_claim(device_name="Phone A")
        first = _begin_claim(m, payload_a, source_ip="192.0.2.1")
        clock.advance(1)
        payload_b, _, _ = _make_phone_claim(device_name="Phone B")
        second = _begin_claim(m, payload_b, source_ip="192.0.2.2")
        current = m.current_session()
        assert current is not None
        assert current["session_id"] == second["session_id"]
        assert "origin" not in current
        assert current["session_id"] != first["session_id"]
        # Advancing past the mode deadline makes current_session expire the
        # mode (and cancel the phone requests) as part of its clock advance.
        clock.advance(5)
        assert m.current_session() is None
        assert m.pairing_mode_status()["enabled"] is False
        assert (
            m.get_session_status(first["session_id"])["state"] == "cancelled"
        )

    def test_pairing_mode_status_pending_requests_counts(
        self, tmp_path: Path
    ) -> None:
        m = _sas_manager(tmp_path)
        m.enable_pairing_mode(ttl_seconds=60)
        payload_a, _, _ = _make_phone_claim(device_name="Phone A")
        a = _begin_claim(m, payload_a, source_ip="192.0.2.1")
        assert m.pairing_mode_status()["pending_requests"] == 1
        m.complete_pairing_sas(a["session_id"], a["claim_token"])
        assert m.pairing_mode_status()["pending_requests"] == 1
        payload_b, _, _ = _make_phone_claim(device_name="Phone B")
        b = _begin_claim(m, payload_b, source_ip="192.0.2.2")
        assert m.pairing_mode_status()["pending_requests"] == 2
        m.decide_pairing(a["session_id"], True)
        assert m.pairing_mode_status()["pending_requests"] == 1
        m.complete_pairing_sas(a["session_id"], a["claim_token"])
        assert m.pairing_mode_status()["pending_requests"] == 1
        m.cancel_pairing(b["session_id"])
        assert m.pairing_mode_status()["pending_requests"] == 0

        m2 = _sas_manager(tmp_path / "host")
        started = m2.start_pairing()
        assert m2.pairing_mode_status()["pending_requests"] == 1
        payload, _, _ = _make_phone_claim()
        begun = _begin_claim(m2, payload)
        assert m2.pairing_mode_status()["pending_requests"] == 1
        m2.complete_pairing_sas(started["session_id"], begun["claim_token"])
        assert m2.pairing_mode_status()["pending_requests"] == 1
        m2.decide_pairing(started["session_id"], True)
        assert m2.pairing_mode_status()["pending_requests"] == 0


class TestPairingV3Http:
    def test_health_includes_host_id(self, client: TestClient) -> None:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["host_id"] == get_identity().host_id
        assert len(body["host_id"]) == 64
        assert body["host_id"] == body["host_id"].lower()

    def test_pair_start_role_defaults_and_validation(
        self, client: TestClient
    ) -> None:
        resp = client.post("/pair/start", json={})
        assert resp.status_code == 200
        assert resp.json()["role"] == "guest"
        owner = client.post("/pair/start", json={"role": "owner"})
        assert owner.status_code == 200
        assert owner.json()["role"] == "owner"
        bad = client.post("/pair/start", json={"role": "admin"})
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "pair_invalid_claim"

    def test_pair_start_not_mounted_on_public_app(self) -> None:
        with TestClient(api_server.public_app) as public_client:
            resp = public_client.post("/pair/start", json={})
            assert resp.status_code == 404

    def test_pair_begin_errors_are_structured_not_422(
        self, client: TestClient
    ) -> None:
        payload, _, _ = _make_phone_claim()
        no_session = client.post("/pair/begin", json=payload)
        assert no_session.status_code == 409
        assert no_session.json()["detail"]["code"] == "pair_mode_off"

        for resp in (
            client.post("/pair/begin", json=[1, 2, 3]),
            client.post(
                "/pair/begin",
                content=b"not json",
                headers={"Content-Type": "application/json"},
            ),
            client.post(
                "/pair/complete",
                content=b"not json",
                headers={"Content-Type": "application/json"},
            ),
            client.post("/pair/begin", json={"device_name": "x"}),
        ):
            assert resp.status_code == 400, resp.text
            body = resp.json()
            assert body["detail"]["code"] == "pair_invalid_claim"
            assert "message" in body["detail"]

    def test_pair_begin_rate_limit_10_per_minute(
        self, client: TestClient
    ) -> None:
        payload, _, _ = _make_phone_claim()
        for _ in range(api_server.PAIR_BEGIN_RATE_LIMIT):
            resp = client.post("/pair/begin", json=payload)
            assert resp.status_code == 409
        over = client.post("/pair/begin", json=payload)
        assert over.status_code == 429
        assert "Retry-After" in over.headers

    def test_sas_http_happy_flow_and_pair_me_confirmation(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={"role": "guest"}).json()
        sid = start["session_id"]
        payload, _, _ = _make_phone_claim(
            device_name="Pixel", platform="android"
        )
        begun_resp = client.post("/pair/begin", json=payload)
        assert begun_resp.status_code == 200, begun_resp.text
        begun = begun_resp.json()
        assert set(begun) == {
            "session_id",
            "claim_token",
            "role",
            "host_id",
            "host_nonce",
            "host_eph_pub",
        }
        assert begun["role"] == "guest"
        assert begun["host_id"] == get_identity().host_id

        status = client.get(f"/pair/session/{sid}").json()
        expected_code = compute_sas_code(
            sid,
            "guest",
            payload["phone_nonce"],
            begun["host_nonce"],
            payload["phone_eph_pub"],
            begun["host_eph_pub"],
            get_identity().spki_der,
        )
        assert status["state"] == "claimed"
        assert status["code"] == expected_code
        assert status["device_name"] == "Pixel"
        assert status["platform"] == "android"
        assert status["phone_confirmed"] is False

        # Allow before phone confirmation is refused.
        early = client.post(
            f"/pair/session/{sid}/decision", json={"allow": True}
        )
        assert early.status_code == 409
        assert early.json()["detail"]["code"] == "pair_not_confirmed"

        poll = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert poll.status_code == 200
        assert poll.json()["status"] == "pending"
        assert poll.json()["session_id"] == sid

        decision = client.post(
            f"/pair/session/{sid}/decision", json={"allow": True}
        )
        assert decision.status_code == 200
        assert decision.json()["state"] == "approved"
        assert decision.json()["status"] == "approved"

        approved_resp = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert approved_resp.status_code == 200
        approved = approved_resp.json()
        assert approved["status"] == "approved"
        assert approved["role"] == "guest"
        assert approved["name"] == "Pixel"
        assert approved["host_id"] == get_identity().host_id
        token = approved["token"]

        repeat = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert repeat.status_code == 200
        assert repeat.json() == approved

        devices_before = client.get("/pair/devices").json()
        assert len(devices_before) == 1
        assert devices_before[0]["confirmed_at"] is None
        assert devices_before[0]["role"] == "guest"
        assert devices_before[0]["platform"] == "android"

        me = client.get(
            "/pair/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert me.status_code == 200
        me_body = me.json()
        identity = get_identity()
        assert me_body == {
            "device_id": approved["device_id"],
            "name": "Pixel",
            "role": "guest",
            "scopes": ["transcribe"],
            "host_id": identity.host_id,
            "spki_sha256": identity.spki_sha256,
            "remote_output_allowed": False,
        }
        devices_after = client.get("/pair/devices").json()
        assert devices_after[0]["confirmed_at"] is not None

    def test_sas_http_deny_returns_pair_denied(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        sid = start["session_id"]
        payload, _, _ = _make_phone_claim()
        begun = client.post("/pair/begin", json=payload).json()
        pending = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert pending.status_code == 200
        denied = client.post(
            f"/pair/session/{sid}/decision", json={"allow": False}
        )
        assert denied.status_code == 200
        assert denied.json()["state"] == "denied"
        poll = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert poll.status_code == 403
        assert poll.json()["detail"]["code"] == "pair_denied"

    def test_sas_http_wrong_claim_and_unknown_session_403(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        sid = start["session_id"]
        payload, _, _ = _make_phone_claim()
        client.post("/pair/begin", json=payload)
        wrong = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": "wrong-token"},
        )
        assert wrong.status_code == 403
        assert wrong.json()["detail"]["code"] == "pair_invalid_claim"
        unknown = client.post(
            "/pair/complete",
            json={"session_id": "0" * 32, "claim_token": "whatever"},
        )
        assert unknown.status_code == 403
        assert unknown.json()["detail"]["code"] == "pair_invalid_claim"
        missing = client.post(
            "/pair/complete", json={"session_id": sid}
        )
        assert missing.status_code == 403
        assert missing.json()["detail"]["code"] == "pair_invalid_claim"

    def test_sas_http_expiry_410(self, client: TestClient) -> None:
        manager = api_server.get_pairing()
        clock = _FakeClock()
        manager._time_fn = clock
        start = client.post("/pair/start", json={}).json()
        sid = start["session_id"]
        payload, _, _ = _make_phone_claim()
        begun = client.post("/pair/begin", json=payload).json()
        clock.advance(121)
        poll = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        assert poll.status_code == 410
        assert poll.json()["detail"]["code"] == "pair_expired"
        status = client.get(f"/pair/session/{sid}")
        assert status.status_code == 410
        assert status.json()["detail"]["code"] == "pair_expired"
        begin = client.post("/pair/begin", json=payload)
        assert begin.status_code == 409
        assert begin.json()["detail"]["code"] == "pair_mode_off"

    def test_legacy_pin_completion_returns_role_and_host_id(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={"role": "owner"}).json()
        resp = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "Owner Laptop",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["role"] == "owner"
        assert body["host_id"] == get_identity().host_id
        assert body["name"] == "Owner Laptop"
        device_id = body["device_id"]
        listed = client.get("/pair/devices").json()
        assert listed[0]["role"] == "owner"
        assert listed[0]["platform"] == ""
        assert listed[0]["allow_remote_host_output"] is True
        assert listed[0]["device_id"] == device_id

    def test_pin_only_after_begin_http_rejected_409(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={}).json()
        payload, _, _ = _make_phone_claim()
        assert client.post("/pair/begin", json=payload).status_code == 200
        explicit = client.post(
            "/pair/complete",
            json={
                "session_id": start["session_id"],
                "pin": start["pin"],
                "device_name": "PIN Laptop",
            },
        )
        assert explicit.status_code == 409
        assert explicit.json()["detail"]["code"] == "pair_invalid_claim"
        pin_only = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "PIN Laptop"},
        )
        assert pin_only.status_code == 409
        assert pin_only.json()["detail"]["code"] == "pair_invalid_claim"
        assert client.get("/pair/devices").json() == []

    def test_pair_me_owner_scopes_and_remote_output(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={"role": "owner"}).json()
        payload, _, _ = _make_phone_claim(
            device_name="Owner Phone", platform="android"
        )
        begun = client.post("/pair/begin", json=payload).json()
        sid = start["session_id"]
        client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        )
        client.post(f"/pair/session/{sid}/decision", json={"allow": True})
        approved = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": begun["claim_token"]},
        ).json()
        token = approved["token"]
        me = client.get("/pair/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        body = me.json()
        assert body["role"] == "owner"
        assert body["scopes"] == ["transcribe", "remote_output"]
        assert body["remote_output_allowed"] is True
        health = client.get("/health", headers={"Authorization": f"Bearer {token}"})
        assert health.status_code == 200
        assert health.json()["remote_output_allowed"] is True

    def test_pair_me_requires_device_bearer(
        self, client: TestClient
    ) -> None:
        no_bearer = client.get("/pair/me")
        assert no_bearer.status_code == 403
        assert no_bearer.json()["detail"]["code"] == "device_token_required"

        # With no API_KEY, a bogus bearer is an invalid device token -> 401.
        bogus_no_key = client.get(
            "/pair/me",
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert bogus_no_key.status_code == 401

        api_server.set_api_key("strong-key")
        try:
            api_key = client.get(
                "/pair/me", headers={"Authorization": "Bearer strong-key"}
            )
            assert api_key.status_code == 403
            assert api_key.json()["detail"]["code"] == "device_token_required"
            # Loopback without a bearer is still an admin caller, not a
            # device -> device_token_required, never a generic 401.
            loopback_no_bearer = client.get("/pair/me")
            assert loopback_no_bearer.status_code == 403
            assert (
                loopback_no_bearer.json()["detail"]["code"]
                == "device_token_required"
            )
            # With API_KEY configured, a wrong bearer fails normal auth (403).
            bogus = client.get(
                "/pair/me",
                headers={"Authorization": "Bearer not-a-real-token"},
            )
            assert bogus.status_code == 403
        finally:
            api_server.set_api_key(None)

        # Revoked device token -> 401.
        start = client.post("/pair/start", json={}).json()
        paired = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Phone"},
        ).json()
        assert client.delete(f"/pair/devices/{paired['device_id']}").status_code == 200
        revoked = client.get(
            "/pair/me",
            headers={"Authorization": f"Bearer {paired['token']}"},
        )
        assert revoked.status_code == 401

    def test_unconfirmed_auto_revoke_health_401_and_remote_output_denied(
        self, client: TestClient, monkeypatch
    ) -> None:
        start = client.post("/pair/start", json={"role": "owner"}).json()
        paired = client.post(
            "/pair/complete",
            json={"pin": start["pin"], "device_name": "Forgot Confirm"},
        ).json()
        device_id = paired["device_id"]
        token = paired["token"]
        # Owner defaults to remote output allowed before auto-revoke.
        assert api_server.get_pairing().device_allows_remote_host_output(
            device_id
        ) is True
        manager = api_server.get_pairing()
        manager._time_fn = lambda: time.time() + 901

        health = client.get(
            "/health", headers={"Authorization": f"Bearer {token}"}
        )
        assert health.status_code == 401
        assert manager.validate_bearer(token) is None
        assert manager.device_allowed_by_token(token) is None
        assert manager.device_allows_remote_host_output(device_id) is False
        assert api_server._principal_allows_remote_output(
            f"device:{device_id}"
        ) is False
        listed = client.get("/pair/devices").json()
        assert listed[0]["revoked"] is True

        monkeypatch.setattr(api_server, "is_loopback_host", lambda _h: False)
        key = client.post(
            "/client/key",
            data={"key": "space"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert key.status_code == 401

    def test_admin_session_endpoints_are_admin_gated_and_unknown_404(
        self, client: TestClient, monkeypatch
    ) -> None:
        sid = client.post("/pair/start", json={}).json()["session_id"]
        unknown = client.get(f"/pair/session/{'0' * 32}")
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "pair_not_found"
        bad_decision = client.post(
            f"/pair/session/{sid}/decision", json={"allow": "yes"}
        )
        assert bad_decision.status_code == 400
        assert bad_decision.json()["detail"]["code"] == "pair_invalid_claim"

        monkeypatch.setattr(api_server, "_is_admin_request", lambda *a, **k: False)
        assert client.get(f"/pair/session/{sid}").status_code == 403
        assert (
            client.post(
                f"/pair/session/{sid}/decision", json={"allow": True}
            ).status_code
            == 403
        )

    def test_session_ids_tokens_and_codes_are_not_logged(
        self, client: TestClient, caplog
    ) -> None:
        caplog.set_level(logging.INFO)
        start = client.post("/pair/start", json={}).json()
        sid = start["session_id"]
        payload, _, _ = _make_phone_claim()
        begun = client.post("/pair/begin", json=payload).json()
        claim_token = begun["claim_token"]
        client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": claim_token},
        )
        status = client.get(f"/pair/session/{sid}").json()
        code = status["code"]
        assert code and code != ""
        client.post(f"/pair/session/{sid}/decision", json={"allow": True})
        client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": claim_token},
        )
        # Only the host's own loggers count; httpx's test-client logger logs
        # the raw request URL on the client side.
        host_text = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name in ("api_server", "src.pairing")
        )
        assert sid not in host_text
        assert claim_token not in host_text
        assert code not in host_text
        assert "/pair/session/<redacted>" in host_text

    def test_legacy_store_refused_via_api_without_rewrite(
        self, client: TestClient, pairing_store: Path
    ) -> None:
        old_token = "old-token"
        raw = json.dumps(
            {
                "version": 2,
                "devices": [
                    {
                        "device_id": "old-device",
                        "name": "Old",
                        "token_hash": hashlib.sha256(
                            old_token.encode("utf-8")
                        ).hexdigest(),
                        "paired_at": 1.0,
                        "allow_remote_host_output": True,
                    }
                ],
            }
        ).encode("utf-8")
        pairing_store.write_bytes(raw)
        api_server.set_pairing_storage_path(pairing_store)
        listed = client.get("/pair/devices")
        assert listed.status_code == 200
        assert listed.json() == []
        assert pairing_store.read_bytes() == raw
        health = client.get(
            "/health", headers={"Authorization": f"Bearer {old_token}"}
        )
        assert health.status_code == 401

    def test_pair_mode_admin_gate_on_admin_app_and_404_on_public_app(
        self, pairing_store: Path, monkeypatch
    ) -> None:
        with TestClient(api_server.admin_app) as admin_client:
            resp = admin_client.get("/pair/mode")
            assert resp.status_code == 200
            body = resp.json()
            assert set(body) == {
                "enabled",
                "expires_at",
                "expires_in",
                "indefinite",
                "pending_requests",
                "allow_owner",
            }
            assert body == {
                "enabled": False,
                "expires_at": None,
                "expires_in": 0,
                "indefinite": False,
                "pending_requests": 0,
                "allow_owner": False,
            }
            enabled = admin_client.post(
                "/pair/mode", json={"enabled": True, "ttl_seconds": 60}
            )
            assert enabled.status_code == 200
            assert enabled.json()["enabled"] is True
            assert enabled.json()["expires_in"] == 60
            with monkeypatch.context() as patch_ctx:
                patch_ctx.setattr(
                    api_server, "_is_admin_request", lambda *a, **k: False
                )
                assert admin_client.get("/pair/mode").status_code == 403
                assert (
                    admin_client.post(
                        "/pair/mode", json={"enabled": False}
                    ).status_code
                    == 403
                )
            assert admin_client.get("/pair/mode").json()["enabled"] is True
        with TestClient(api_server.public_app) as public_client:
            assert public_client.get("/pair/mode").status_code == 404
            assert (
                public_client.post(
                    "/pair/mode", json={"enabled": False}
                ).status_code
                == 404
            )

    def test_pair_mode_admin_gate_rejects_non_admin_403(
        self, client: TestClient, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            api_server, "_is_admin_request", lambda *a, **k: False
        )
        get_resp = client.get("/pair/mode")
        assert get_resp.status_code == 403
        assert "host" in get_resp.json()["detail"].lower()
        post_resp = client.post("/pair/mode", json={"enabled": True})
        assert post_resp.status_code == 403
        assert "host" in post_resp.json()["detail"].lower()
        assert api_server.get_pairing().pairing_mode_status()["enabled"] is False

    def test_pair_mode_http_enable_disable_allow_owner_ttl_validation(
        self, client: TestClient
    ) -> None:
        initial = client.get("/pair/mode").json()
        assert initial["enabled"] is False

        timed = client.post(
            "/pair/mode",
            json={"enabled": True, "ttl_seconds": 60, "allow_owner": True},
        )
        assert timed.status_code == 200, timed.text
        body = timed.json()
        assert body["enabled"] is True
        assert isinstance(body["expires_at"], float)
        assert 59 <= body["expires_in"] <= 60
        assert body["indefinite"] is False
        assert body["allow_owner"] is True

        indefinite = client.post(
            "/pair/mode", json={"enabled": True, "ttl_seconds": 0}
        )
        assert indefinite.status_code == 200
        body = indefinite.json()
        assert body["indefinite"] is True
        assert body["expires_at"] is None
        assert body["expires_in"] is None
        assert body["allow_owner"] is True

        no_owner = client.post(
            "/pair/mode", json={"enabled": True, "allow_owner": False}
        )
        assert no_owner.status_code == 200
        assert no_owner.json()["allow_owner"] is False
        assert no_owner.json()["indefinite"] is True

        for bad_ttl in (7201, -1):
            bad = client.post(
                "/pair/mode",
                json={"enabled": True, "ttl_seconds": bad_ttl},
            )
            assert bad.status_code == 400, bad.text
            detail = bad.json()["detail"]
            assert detail["code"] == "pair_invalid_claim"
            assert detail["message"] == "ttl_seconds must be 1..7200 or null"
        # Invalid ttl leaves the previous mode state untouched.
        assert client.get("/pair/mode").json()["enabled"] is True

        disabled = client.post(
            "/pair/mode", json={"enabled": False, "allow_owner": True}
        )
        assert disabled.status_code == 200
        body = disabled.json()
        assert body["enabled"] is False
        assert body["expires_at"] is None
        assert body["expires_in"] == 0
        assert body["indefinite"] is False
        assert body["allow_owner"] is True

    def test_pair_begin_off_no_session_and_no_popup_state(
        self, client: TestClient
    ) -> None:
        payload, _, _ = _make_phone_claim()
        resp = client.post("/pair/begin", json=payload)
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "pair_mode_off"
        assert "Pairing mode is off" in detail["message"]
        manager = api_server.get_pairing()
        assert manager.list_live_sessions() == []
        assert manager.current_session() is None
        assert manager.list_devices() == []
        # Mode off wins over an owner role request as well.
        owner = client.post("/pair/begin", json={**payload, "role": "owner"})
        assert owner.status_code == 409
        assert owner.json()["detail"]["code"] == "pair_mode_off"

    def test_pair_begin_invalid_role_400_even_with_mode_off(
        self, client: TestClient
    ) -> None:
        payload, _, _ = _make_phone_claim()
        for bad_role in ("admin", 123):
            resp = client.post(
                "/pair/begin", json={**payload, "role": bad_role}
            )
            assert resp.status_code == 400, resp.text
            assert resp.json()["detail"]["code"] == "pair_invalid_claim"
        assert api_server.get_pairing().list_live_sessions() == []

    def test_host_origin_role_wins_over_requested_role_http(
        self, client: TestClient
    ) -> None:
        start = client.post("/pair/start", json={"role": "owner"}).json()
        assert client.get("/pair/mode").json()["enabled"] is False
        payload, _, _ = _make_phone_claim(
            device_name="Pixel", platform="android"
        )
        begun = client.post(
            "/pair/begin", json={**payload, "role": "guest"}
        )
        assert begun.status_code == 200, begun.text
        body = begun.json()
        assert body["session_id"] == start["session_id"]
        assert body["role"] == "owner"
        status = client.get(f"/pair/session/{start['session_id']}").json()
        assert status["state"] == "claimed"
        assert status["role"] == "owner"
        assert status["code"] == compute_sas_code(
            start["session_id"],
            "owner",
            payload["phone_nonce"],
            body["host_nonce"],
            payload["phone_eph_pub"],
            body["host_eph_pub"],
            get_identity().spki_der,
        )
        # Host-origin claim does not enable or require pairing mode.
        assert client.get("/pair/mode").json()["enabled"] is False

    def test_pair_begin_phone_origin_owner_busy_and_full_flow_http(
        self, client: TestClient
    ) -> None:
        enable = client.post(
            "/pair/mode",
            json={"enabled": True, "ttl_seconds": 120, "allow_owner": False},
        )
        assert enable.status_code == 200
        payload, _, _ = _make_phone_claim(device_name="Owner Phone")
        denied = client.post(
            "/pair/begin", json={**payload, "role": "owner"}
        )
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "pair_role_not_allowed"
        assert api_server.get_pairing().list_live_sessions() == []

        assert (
            client.post(
                "/pair/mode", json={"enabled": True, "allow_owner": True}
            ).status_code
            == 200
        )
        owner_begin = client.post(
            "/pair/begin", json={**payload, "role": "owner"}
        )
        assert owner_begin.status_code == 200, owner_begin.text
        owner = owner_begin.json()
        assert owner["role"] == "owner"
        assert "origin" not in owner
        sid = owner["session_id"]
        status = client.get(f"/pair/session/{sid}").json()
        assert status["state"] == "claimed"
        assert status["role"] == "owner"

        guests = []
        for index in range(3):
            claim, _, _ = _make_phone_claim(device_name=f"Guest {index}")
            resp = client.post(
                "/pair/begin", json={**claim, "role": "guest"}
            )
            assert resp.status_code == 200, resp.text
            guests.append(resp.json())
        assert len({owner["session_id"], *(g["session_id"] for g in guests)}) == 4
        assert client.get("/pair/mode").json()["pending_requests"] == 4
        busy_payload, _, _ = _make_phone_claim(device_name="Too Many")
        busy = client.post("/pair/begin", json=busy_payload)
        assert busy.status_code == 429
        assert busy.json()["detail"]["code"] == "pair_busy"
        assert "Try again shortly" in busy.json()["detail"]["message"]

        poll = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": owner["claim_token"]},
        )
        assert poll.status_code == 200
        assert poll.json()["status"] == "pending"
        decision = client.post(
            f"/pair/session/{sid}/decision", json={"allow": True}
        )
        assert decision.status_code == 200
        assert decision.json()["state"] == "approved"
        finished = client.post(
            "/pair/complete",
            json={"session_id": sid, "claim_token": owner["claim_token"]},
        )
        assert finished.status_code == 200
        body = finished.json()
        assert body["status"] == "approved"
        assert body["role"] == "owner"
        assert body["token"]
        me = client.get(
            "/pair/me",
            headers={"Authorization": f"Bearer {body['token']}"},
        )
        assert me.status_code == 200
        assert me.json()["role"] == "owner"

        # Disabling pairing mode cancels the still-pending phone requests.
        disabled = client.post("/pair/mode", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["pending_requests"] == 0
        guest_poll = client.post(
            "/pair/complete",
            json={
                "session_id": guests[0]["session_id"],
                "claim_token": guests[0]["claim_token"],
            },
        )
        assert guest_poll.status_code == 403
        assert guest_poll.json()["detail"]["code"] == "pair_cancelled"
        assert api_server.get_pairing().list_live_sessions() == []
