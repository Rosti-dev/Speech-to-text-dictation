"""Paired-device removal helper, admin DELETE route, and revoked-token behavior."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src import api_server
from src.pairing import PairingManager


@pytest.fixture
def pairing_store(tmp_path: Path, monkeypatch):
    path = tmp_path / ".paired_api_clients.json"
    monkeypatch.setattr(api_server, "PAIRING_STORAGE_PATH", path)
    monkeypatch.setattr(api_server, "_pairing", None)
    api_server.set_api_key(None)
    try:
        yield path
    finally:
        api_server.set_api_key(None)
        api_server._reset_asr_dedupe()


def _pair_external(path: Path, name: str = "External Phone") -> tuple[str, str]:
    other = PairingManager(storage_path=path)
    started = other.start_pairing()
    return other.complete_pairing(
        session_id=started["session_id"],
        pin=started["pin"],
        device_name=name,
    )


def test_revoke_helper_reloads_external_device_and_rejects_token(
    pairing_store: Path,
):
    manager = api_server.get_pairing()
    device_id, token = _pair_external(pairing_store)
    assert manager.list_devices() == []
    assert PairingManager(storage_path=pairing_store).validate_bearer(token) == device_id

    assert api_server.revoke_paired_device_by_id(device_id) is True

    assert manager.validate_bearer(token) is None
    listed = manager.list_devices()
    assert [d["device_id"] for d in listed] == [device_id]
    assert listed[0]["revoked"] is True
    assert listed[0]["revoked_at"] is not None


def test_revoke_helper_unknown_device_returns_false(pairing_store: Path):
    assert api_server.revoke_paired_device_by_id("does-not-exist") is False


def test_delete_route_uses_shared_revoke_helper(pairing_store: Path, monkeypatch):
    calls: list[str] = []

    def _helper(device_id: str) -> bool:
        calls.append(device_id)
        return True

    monkeypatch.setattr(api_server, "revoke_paired_device_by_id", _helper)
    with TestClient(api_server.app) as client:
        response = client.delete("/pair/devices/device-123")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "device_id": "device-123",
        "revoked": True,
    }
    assert calls == ["device-123"]


def test_delete_route_revokes_external_device_and_keeps_revoked_listed(
    pairing_store: Path, monkeypatch
):
    manager = api_server.get_pairing()
    device_id, token = _pair_external(pairing_store)
    assert manager.list_devices() == []

    with TestClient(api_server.app) as client:
        response = client.delete(f"/pair/devices/{device_id}")
        assert response.status_code == 200
        assert response.json()["revoked"] is True

        listed = client.get("/pair/devices").json()
        assert [d["device_id"] for d in listed] == [device_id]
        assert listed[0]["revoked"] is True
        assert listed[0]["revoked_at"] is not None

        assert manager.validate_bearer(token) is None

        # A revoked bearer token is rejected for a non-loopback caller.
        monkeypatch.setattr(api_server, "is_loopback_host", lambda _host: False)
        denied = client.post(
            "/asr",
            files={"file": ("a.wav", b"not audio", "audio/wav")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert denied.status_code == 401
