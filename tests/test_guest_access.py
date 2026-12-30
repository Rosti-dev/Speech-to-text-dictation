"""Guest/owner isolation on the host API.

Covers:
* P2: guest audio is discarded (no archive, no saved failed/empty uploads);
  owner audio keeps the existing behavior.
* P3: paired devices can only write their own client-log files and guest
  quality reports never store transcript previews.
* P4: admin routes reject paired device tokens.
* P5: remote output requires the host-wide master switch AND the per-device
  approval; /health returns 401 for invalid/revoked bearers and never
  advertises remote output to no-bearer callers.
"""

from __future__ import annotations

import io
import json
import wave
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src import api_server
from src import recording_archive as recording_archive_module
from src.user_prefs import reset_user_prefs, update_pref


def _wav_bytes(seconds: float = 0.25) -> bytes:
    samples = np.zeros(int(16000 * seconds), dtype=np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(samples.tobytes())
    return buffer.getvalue()


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(
        api_server, "PAIRING_STORAGE_PATH", tmp_path / "paired.json"
    )
    monkeypatch.setattr(api_server, "_pairing", None)
    monkeypatch.setattr(
        api_server, "PHONE_CLIENT_LOGS_DIR", tmp_path / "phone_clients"
    )
    monkeypatch.setattr(api_server, "_local_lan_ips", lambda: [])
    monkeypatch.setattr(api_server, "_allow_remote_host_output", True)
    api_server.set_api_key(None)
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()
    api_server._pair_start_hits.clear()
    api_server._pair_begin_hits.clear()
    service = MagicMock()
    service.is_stopping = False
    service.is_model_loaded = True
    service.model_name = "parakeet"
    service.available_models = ["parakeet", "moonshine"]
    service.language = "auto"
    service.inference_status = {"ready": True, "phase": "ready"}
    service.transcribe.return_value = "owner transcript"
    service.try_transcribe_preview.return_value = "preview text"
    service.switch_model.return_value = None
    api_server.set_external_service(service)
    reset_user_prefs()
    update_pref(archive_enabled=True)
    monkeypatch.chdir(tmp_path)
    try:
        with TestClient(api_server.app) as client:
            yield client, service, tmp_path
    finally:
        api_server.set_external_service(None)
        api_server.set_api_key(None)
        api_server._reset_asr_dedupe()
        api_server._reset_host_paste_state()
        api_server._pair_start_hits.clear()
        api_server._pair_begin_hits.clear()
        reset_user_prefs()


def _pair(client: TestClient, name: str) -> tuple[str, dict[str, str]]:
    start = client.post("/pair/start", json={}).json()
    body = client.post(
        "/pair/complete",
        json={"pin": start["pin"], "device_name": name},
    ).json()
    return body["device_id"], {"Authorization": f"Bearer {body['token']}"}


def _approve(device_id: str, allowed: bool = True) -> None:
    assert (
        api_server.get_pairing().set_device_remote_host_output(
            device_id, allowed
        )
        is True
    )


def _archive_files() -> list:
    directory = recording_archive_module.get_archive_dir()
    if not directory.exists():
        return []
    return [path for path in directory.rglob("*") if path.is_file()]


def _transcript_files(tmp_path) -> list:
    directory = tmp_path / "transcripts"
    if not directory.exists():
        return []
    return [path for path in directory.iterdir() if path.is_file()]


# ---------------------------------------------------------------------------
# P2: guest audio retention
# ---------------------------------------------------------------------------


def test_guest_audio_is_not_archived_or_kept(host):
    client, service, tmp_path = host
    _device_id, headers = _pair(client, "Guest Phone")

    ok = client.post(
        "/asr",
        files={"file": ("guest.wav", _wav_bytes(0.25), "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "guest-ok"},
    )
    assert ok.status_code == 200
    assert ok.json()["text"] == "owner transcript"
    assert _archive_files() == []

    bad = client.post(
        "/asr",
        files={"file": ("bad.wav", b"not audio", "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "guest-bad"},
    )
    assert bad.status_code == 400
    assert _transcript_files(tmp_path) == []

    service.transcribe.return_value = ""
    silent = client.post(
        "/asr",
        files={"file": ("silent.wav", _wav_bytes(0.75), "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "guest-empty"},
    )
    assert silent.status_code == 200
    assert silent.json()["text"] == ""
    assert _transcript_files(tmp_path) == []
    assert _archive_files() == []


def test_owner_audio_is_archived_and_debug_uploads_kept(host):
    client, service, tmp_path = host
    device_id, headers = _pair(client, "Owner Phone")
    _approve(device_id, True)

    ok = client.post(
        "/asr",
        files={"file": ("owner.wav", _wav_bytes(0.25), "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "owner-ok"},
    )
    assert ok.status_code == 200
    assert _archive_files()

    bad = client.post(
        "/asr",
        files={"file": ("bad.wav", b"not audio", "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "owner-bad"},
    )
    assert bad.status_code == 400
    names = [path.name for path in _transcript_files(tmp_path)]
    assert any(name.startswith("failed_upload_") for name in names)

    service.transcribe.return_value = ""
    silent = client.post(
        "/asr",
        files={"file": ("silent.wav", _wav_bytes(0.75), "audio/wav")},
        headers={**headers, api_server.REQUEST_ID_HEADER: "owner-empty"},
    )
    assert silent.status_code == 200
    names = [path.name for path in _transcript_files(tmp_path)]
    assert any(name.startswith("empty_transcript_") for name in names)


# ---------------------------------------------------------------------------
# P3: client logs binding and guest quality reports
# ---------------------------------------------------------------------------


def test_paired_device_cannot_write_another_devices_log(host):
    client, _service, tmp_path = host
    device_a, headers_a = _pair(client, "Phone A")
    device_b, _headers_b = _pair(client, "Phone B")

    form = {
        # Android <= vc9 sends a locally derived id instead of the paired one.
        "device_id": "locally-derived-id",
        "device_name": "Phone A",
        "level": "INFO",
        "message": "hello",
        "app_version": "1.0",
    }
    accepted = client.post("/client/logs", data=form, headers=headers_a)
    assert accepted.status_code == 200
    assert not (tmp_path / "phone_clients" / "locally-derived-id.jsonl").exists()
    assert not (tmp_path / "phone_clients" / f"{device_b}.jsonl").exists()

    log_file = tmp_path / "phone_clients" / f"{device_a}.jsonl"
    assert log_file.exists()
    record = json.loads(log_file.read_text(encoding="utf-8").splitlines()[0])
    assert record["device_id"] == device_a

    # Even a deliberate victim id cannot redirect a paired device's log.
    form["device_id"] = device_b
    spoofed = client.post("/client/logs", data=form, headers=headers_a)
    assert spoofed.status_code == 200
    assert not (tmp_path / "phone_clients" / f"{device_b}.jsonl").exists()
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["device_id"] == device_a


def test_guest_quality_report_omits_text_preview(host):
    client, _service, tmp_path = host
    device_id, headers = _pair(client, "Guest Phone")
    metrics = {
        "language": "en",
        "audio_ms": 1200,
        "transcribe_ms": 250,
        "text_length": 19,
        "text_preview": "secret transcript words",
        "model": "parakeet",
        "chunk_index": 2,
        "unknown_field": "ignored",
    }
    form = {
        "device_id": device_id,
        "device_name": "Guest Phone",
        "level": "INFO",
        "message": "ok",
        "app_version": "1.0",
        "metrics": json.dumps(metrics),
    }
    result = client.post("/client/logs", data=form, headers=headers)
    assert result.status_code == 200
    assert result.json()["lines"] == 2
    quality_path = tmp_path / "phone_clients" / f"{device_id}.quality.jsonl"
    raw = quality_path.read_text(encoding="utf-8")
    assert "secret transcript words" not in raw
    record = json.loads(raw.splitlines()[0])
    assert "text_preview" not in record
    assert "unknown_field" not in record
    assert record["audio_ms"] == 1200
    assert record["text_length"] == 19
    assert record["chunk_index"] == 2

    # Approved owners keep the preview.
    _approve(device_id, True)
    owner_result = client.post("/client/logs", data=form, headers=headers)
    assert owner_result.status_code == 200
    lines = quality_path.read_text(encoding="utf-8").splitlines()
    owner_record = json.loads(lines[-1])
    assert owner_record["text_preview"] == "secret transcript words"


def test_api_key_logs_keep_supplied_device_id(host):
    client, _service, tmp_path = host
    api_server.set_api_key("strong-key")
    try:
        result = client.post(
            "/client/logs",
            data={
                "device_id": "custom-device",
                "device_name": "Script",
                "level": "INFO",
                "message": "hello",
                "app_version": "1.0",
            },
            headers={"Authorization": "Bearer strong-key"},
        )
    finally:
        api_server.set_api_key(None)
    assert result.status_code == 200
    assert (tmp_path / "phone_clients" / "custom-device.jsonl").exists()


# ---------------------------------------------------------------------------
# P4: admin routes reject paired device tokens
# ---------------------------------------------------------------------------


def test_paired_device_token_rejected_on_admin_routes(host, monkeypatch):
    client, _service, _tmp_path = host
    device_id, headers = _pair(client, "Guest Phone")
    monkeypatch.setattr(api_server, "is_loopback_host", lambda _host: False)

    assert (
        client.post(
            "/model/switch", json={"model": "moonshine"}, headers=headers
        ).status_code
        == 403
    )
    assert client.get("/pair/devices", headers=headers).status_code == 403
    assert (
        client.delete(f"/pair/devices/{device_id}", headers=headers).status_code
        == 403
    )
    assert (
        client.patch(
            f"/pair/devices/{device_id}",
            json={"allow_remote_host_output": True},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        api_server.get_pairing().device_allows_remote_host_output(device_id)
        is False
    )


# ---------------------------------------------------------------------------
# P5: master switch AND per-device approval; /health 401 semantics
# ---------------------------------------------------------------------------


def test_remote_output_requires_master_switch_and_device_approval(
    host, monkeypatch
):
    client, service, _tmp_path = host
    device_id, headers = _pair(client, "Owner Phone")
    _approve(device_id, True)
    api_server.set_api_key("strong-key")
    try:
        # Master switch True (fixture) + device approved -> allowed.
        allowed = client.get("/health", headers=headers)
        assert allowed.status_code == 200
        assert allowed.json()["remote_output_allowed"] is True

        # Master switch off disables the device even though the per-device
        # flag is still True.
        monkeypatch.setattr(api_server, "_allow_remote_host_output", False)
        blocked = client.get("/health", headers=headers)
        assert blocked.status_code == 200
        assert blocked.json()["remote_output_allowed"] is False
        assert blocked.json()["text_delivery_supported"] is False
        with (
            patch("src.api_server.paste_text") as paste,
            patch("src.api_server._paste_on_host") as paste_host,
        ):
            text = client.post(
                "/client/text",
                data={"text": "hi", "model": "m"},
                headers={**headers, api_server.REQUEST_ID_HEADER: "and-text"},
            )
            key = client.post(
                "/client/key", data={"key": "space"}, headers=headers
            )
            asr = client.post(
                "/asr",
                files={"file": ("a.wav", _wav_bytes(), "audio/wav")},
                headers={
                    **headers,
                    api_server.REQUEST_ID_HEADER: "and-asr",
                    api_server.OUTPUT_DESTINATION_HEADER: "host",
                },
            )
        assert text.status_code == 403
        assert text.json()["detail"]["code"] == "remote_output_disabled"
        assert key.status_code == 403
        assert key.json()["detail"]["code"] == "remote_output_disabled"
        assert asr.status_code == 403
        assert asr.json()["detail"]["code"] == "remote_output_disabled"
        paste.assert_not_called()
        paste_host.assert_not_called()

        # API_KEY follows the host-wide flag only.
        admin_off = client.get(
            "/health", headers={"Authorization": "Bearer strong-key"}
        )
        assert admin_off.status_code == 200
        assert admin_off.json()["remote_output_allowed"] is False

        # Master switch back on: API_KEY sees True, no-bearer still False.
        monkeypatch.setattr(api_server, "_allow_remote_host_output", True)
        admin_on = client.get(
            "/health", headers={"Authorization": "Bearer strong-key"}
        )
        assert admin_on.status_code == 200
        assert admin_on.json()["remote_output_allowed"] is True
        anon = client.get("/health")
        assert anon.status_code == 200
        assert anon.json()["remote_output_allowed"] is False
    finally:
        api_server.set_api_key(None)


def test_health_returns_401_for_invalid_or_revoked_bearer(host):
    client, _service, _tmp_path = host
    device_id, headers = _pair(client, "Phone")
    _approve(device_id, True)

    bogus = client.get(
        "/health", headers={"Authorization": "Bearer bogus-token"}
    )
    assert bogus.status_code == 401
    assert (
        client.get(
            "/ready", headers={"Authorization": "Bearer bogus-token"}
        ).status_code
        == 401
    )

    assert client.delete(f"/pair/devices/{device_id}").status_code == 200
    revoked = client.get("/health", headers=headers)
    assert revoked.status_code == 401
