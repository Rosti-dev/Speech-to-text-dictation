"""Remote output delivers text with durable client IDs and no model switch."""

import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from src import api_server
from src.asr_queue import AsrQueueFull
from src.host_identity import generate_host_identity
from src.host_pin import clear_host_pin, save_host_pin
from src.main import Application
from src.models.api_endpoint import (
    APIEndpointAdapter,
    APIEndpointError,
    OUTPUT_DESTINATION_HEADER,
    PREVIEW_HEADER,
    REQUEST_ID_HEADER,
)
from src.remote_text import deliver_pending_text, list_pending_text, save_pending_text

_TEST_IDENTITY = generate_host_identity()


@pytest.fixture
def host(tmp_path, monkeypatch):
    api_server.set_pairing_storage_path(tmp_path / "paired.json")
    api_server.set_api_key("test-token")
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()
    service = MagicMock()
    service.is_stopping = False
    service.is_model_loaded = True
    service.model_name = "parakeet"
    service.available_models = ["parakeet"]
    monkeypatch.setattr(api_server, "_local_lan_ips", lambda: [])
    service.try_transcribe_preview.return_value = "display only"
    api_server.set_external_service(service)
    try:
        with TestClient(api_server.app) as client:
            yield client, service
    finally:
        api_server.set_external_service(None)
        api_server.set_pairing_storage_path(None)
        api_server.set_api_key(None)
        api_server._reset_asr_dedupe()
        api_server._reset_host_paste_state()


def send_text(client, text="already recognized words", request_id="recording", **kwargs):
    return client.post("/client/text", data={"text": text, "model": "local-model"},
                       headers={"Authorization": "Bearer test-token", REQUEST_ID_HEADER: request_id}, **kwargs)


def test_text_delivery_does_not_need_inference_or_a_loaded_host_model(host):
    client, service = host
    service.is_model_loaded = False
    with patch("src.api_server.paste_text") as paste:
        result = send_text(client)
    assert result.status_code == 200
    assert result.json()["text"] == "already recognized words"
    assert paste.call_args.args[0] == "already recognized words"
    service.transcribe.assert_not_called()
    service.load_model.assert_not_called()
    service.switch_model.assert_not_called()
    service.unload_model.assert_not_called()


def test_text_retry_pastes_once_and_retains_first_result(host):
    client, _ = host
    with patch("src.api_server.paste_text") as paste:
        first = send_text(client)
        retry = send_text(client)
    assert first.status_code == retry.status_code == 200
    assert retry.json()["duplicate"] is True
    paste.assert_called_once()


def test_text_delivery_requires_auth_and_stable_id(host):
    client, _ = host
    assert client.post("/client/text", data={"text": "words"}, headers={REQUEST_ID_HEADER: "id"}).status_code in (401, 403)
    assert client.post("/client/text", data={"text": "words"}, headers={"Authorization": "Bearer test-token"}).status_code == 422
    assert send_text(client, request_id="   ").status_code == 400


def test_text_delivery_failure_is_not_acknowledged_or_cached_as_success(host):
    client, _ = host
    with patch("src.api_server.paste_text", side_effect=RuntimeError("paste failed")):
        assert send_text(client).status_code == 500
    with patch("src.api_server.paste_text") as paste:
        assert send_text(client).status_code == 200
    paste.assert_called_once()


def test_failed_clipboard_verification_does_not_acknowledge_text(host):
    client, _ = host
    with patch("src.api_server.paste_text", return_value=False):
        assert send_text(client).status_code == 500


def test_text_delivery_honors_host_filters_and_shutdown_fence(host):
    from src.user_prefs import update_pref

    client, service = host
    update_pref(filter_filler_uh=True)
    with patch("src.api_server.paste_text") as paste:
        result = send_text(client, "Uh ich komme um 8 Uhr, er auch")
        assert result.json()["text"] == "ich komme um 8 Uhr, er auch"
        service.is_stopping = True
        stopped = send_text(client, request_id="new")
    assert stopped.status_code == 503
    assert stopped.headers["retry-after"] == "2"
    paste.assert_called_once()


def make_wav(seconds=2):
    buffer = io.BytesIO()
    sf.write(buffer, np.ones(int(16000 * seconds), dtype=np.float32) * 0.02, 16000, format="WAV")
    return buffer.getvalue()


def test_remote_output_is_denied_when_host_disallows(host, monkeypatch):
    """A paired client must not be able to type on the host unless the
    host operator opted in. Both /client/text and output=host fail closed."""
    client, service = host
    monkeypatch.setattr(api_server, "_allow_remote_host_output", False)

    with patch("src.api_server.paste_text") as paste:
        text_result = send_text(client)
        audio_result = client.post(
            "/asr",
            files={"file": ("clip.wav", make_wav(2), "audio/wav")},
            headers={
                "Authorization": "Bearer test-token",
                api_server.REQUEST_ID_HEADER: "remote-output-denied",
                api_server.OUTPUT_DESTINATION_HEADER: "host",
            },
        )

    assert text_result.status_code == 403
    assert text_result.json()["detail"]["code"] == "remote_output_disabled"
    assert audio_result.status_code == 403
    assert audio_result.json()["detail"]["code"] == "remote_output_disabled"
    paste.assert_not_called()
    service.transcribe.assert_not_called()

    health = client.get("/health").json()
    assert health["remote_output_allowed"] is False
    assert health["text_delivery_supported"] is False


def test_lan_ip_hints_skip_host_only_virtual_adapters(monkeypatch):
    import socket
    from types import SimpleNamespace

    import psutil

    def _addr(ip):
        return SimpleNamespace(family=socket.AF_INET, address=ip)

    monkeypatch.setattr(
        psutil,
        "net_if_addrs",
        lambda: {
            "vEthernet (Default Switch)": [_addr("172.17.128.1")],
            "wgpia0": [_addr("10.14.7.211")],
            "Open-VPN": [_addr("10.8.0.6")],
            "WLAN": [_addr("192.0.2.9")],
            "Tailscale": [_addr("100.64.0.81")],
            "Loopback Pseudo-Interface 1": [_addr("127.0.0.1")],
        },
    )

    assert api_server._local_lan_ips() == [
        "192.0.2.9",
        "100.64.0.81",
    ]


def send_preview(client, seconds=2):
    return client.post("/asr", files={"file": ("preview.wav", make_wav(seconds), "audio/wav")},
                       headers={"Authorization": "Bearer test-token", PREVIEW_HEADER: "on", OUTPUT_DESTINATION_HEADER: "host"})


def test_api_preview_is_always_display_only_even_with_host_output_header(host):
    client, service = host
    with patch("src.api_server.paste_text") as paste:
        result = send_preview(client)
    assert result.status_code == 200 and result.json()["text"] == "display only"
    service.try_transcribe_preview.assert_called_once()
    service.transcribe.assert_not_called()
    service.switch_model.assert_not_called()
    paste.assert_not_called()
    health = client.get(
        "/health", headers={"Authorization": "Bearer test-token"}
    ).json()
    assert health["preview_supported"] is True
    assert health["text_delivery_supported"] is True


def test_api_preview_is_skipped_when_native_service_is_busy(host):
    client, service = host
    service.try_transcribe_preview.return_value = None
    result = send_preview(client)
    assert result.status_code == 503
    assert result.json()["detail"]["code"] == "preview_busy"


def test_api_preview_has_no_backlog_and_is_bounded_to_eight_seconds(host):
    client, service = host
    with patch.object(api_server._asr_jobs, "submit", side_effect=AsrQueueFull("busy")) as submit:
        assert send_preview(client).status_code == 503
    assert submit.call_args.kwargs["max_jobs"] == 1
    assert submit.call_args.kwargs["max_jobs_per_client"] == 1
    assert send_preview(client, seconds=9).status_code == 413
    service.try_transcribe_preview.assert_not_called()


def test_remote_adapter_preview_never_sends_host_paste_header():
    adapter = APIEndpointAdapter()
    adapter._loaded = True
    adapter._output_destination = "host"
    with patch.object(adapter, "_request", return_value=b'{"text":"preview"}') as request:
        assert adapter.transcribe(np.ones(32000), preview=True) == "preview"
    headers = request.call_args.kwargs["headers"]
    assert headers[PREVIEW_HEADER] == "on"
    assert OUTPUT_DESTINATION_HEADER not in headers
    assert adapter._output_destination == "host"


def endpoint():
    return {"url": "https://host", "port": 9000, "token": "do-not-store-token"}


def _write_pin(root):
    return save_host_pin(
        root,
        endpoint()["token"],
        _TEST_IDENTITY.cert_pem,
        _TEST_IDENTITY.host_id,
    )


def test_pending_text_is_retained_on_failure_and_id_reused_until_ack(tmp_path):
    _write_pin(tmp_path)
    path = save_pending_text(tmp_path, "recognized words", "parakeet", endpoint())
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert endpoint()["token"] not in path.read_text(encoding="utf-8")
    with patch.object(APIEndpointAdapter, "_request", side_effect=TimeoutError("offline")) as request:
        with pytest.raises(TimeoutError):
            deliver_pending_text(path, endpoint())
    assert path.exists()
    first_id = request.call_args.kwargs["headers"][REQUEST_ID_HEADER]
    with patch.object(APIEndpointAdapter, "_request", return_value=b'{"status":"ok","text":"recognized words"}') as request:
        assert deliver_pending_text(path, endpoint()) == "recognized words"
    assert request.call_args.kwargs["headers"][REQUEST_ID_HEADER] == first_id == payload["request_id"]
    assert not path.exists()


def test_pending_text_never_silently_moves_to_a_different_host(tmp_path):
    _write_pin(tmp_path)
    path = save_pending_text(tmp_path, "private dictation", "parakeet", endpoint())
    with patch.object(APIEndpointAdapter, "_request") as request, pytest.raises(ValueError):
        deliver_pending_text(path, dict(endpoint(), url="https://other-host"))
    assert path.exists()
    request.assert_not_called()


def test_pending_text_requires_pin_before_sending_token(tmp_path):
    path = save_pending_text(tmp_path, "secret words", "parakeet", endpoint())
    clear_host_pin(tmp_path)
    with patch.object(APIEndpointAdapter, "_request") as request, pytest.raises(APIEndpointError) as exc_info:
        deliver_pending_text(path, endpoint())
    assert "re-pair" in str(exc_info.value).lower()
    request.assert_not_called()
    assert path.exists()


def test_pending_text_reports_legacy_token_only_pairing(tmp_path):
    # Legacy builds stored only the bearer token: no cert/host_id files.
    (tmp_path / ".selected_api_endpoint_token").write_text(
        "legacy-secret-token", encoding="utf-8"
    )
    path = save_pending_text(tmp_path, "secret words", "parakeet", endpoint())
    with patch.object(APIEndpointAdapter, "_request") as request, pytest.raises(
        APIEndpointError
    ) as exc_info:
        deliver_pending_text(path, endpoint())
    message = str(exc_info.value)
    assert "older" in message.lower()
    assert "re-pair" in message.lower()
    assert "legacy-secret-token" not in message
    request.assert_not_called()
    assert path.exists()


def test_pending_text_rejects_http_urls(tmp_path):
    with pytest.raises(ValueError) as exc_info:
        save_pending_text(
            tmp_path,
            "secret words",
            "parakeet",
            dict(endpoint(), url="http://host"),
        )
    assert "https" in str(exc_info.value).lower()
    assert list_pending_text(tmp_path) == []


def test_pending_text_delivery_rejects_http_url_before_request(tmp_path, monkeypatch):
    _write_pin(tmp_path)
    path = save_pending_text(tmp_path, "secret words", "parakeet", endpoint())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["base_url"] = "http://host:9000"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with patch.object(APIEndpointAdapter, "_request") as request, pytest.raises(ValueError):
        deliver_pending_text(path, dict(endpoint(), url="http://host"))
    request.assert_not_called()
    assert path.exists()


def test_pending_text_order_and_application_storage_do_not_switch_models(tmp_path):
    app = Application.__new__(Application)
    app.config = SimpleNamespace(model=SimpleNamespace(active="parakeet"))
    app._api_endpoint_kwargs = lambda: endpoint()
    app._outbox_wake = threading.Event()
    app._outbox_dir = lambda: tmp_path
    app.transcription = MagicMock()
    app._queue_local_remote_text("first chunk")
    app._queue_local_remote_text("second chunk")
    paths = list_pending_text(tmp_path)
    assert [json.loads(p.read_text(encoding="utf-8"))["text"] for p in paths] == ["first chunk", "second chunk"]
    app.config.model.active = "api_endpoint"
    app._queue_local_remote_text("already pasted via /asr")
    assert list_pending_text(tmp_path) == paths
    assert app._outbox_wake.is_set()
    app.transcription.transcribe.assert_not_called()
    app.transcription.switch_model.assert_not_called()

def test_pending_text_requires_token(tmp_path):
    save_host_pin(tmp_path, "", _TEST_IDENTITY.cert_pem, _TEST_IDENTITY.host_id)
    path = save_pending_text(
        tmp_path, "secret words", "parakeet", dict(endpoint(), token="")
    )
    with patch.object(APIEndpointAdapter, "_request") as request, pytest.raises(
        APIEndpointError
    ) as exc_info:
        deliver_pending_text(path, dict(endpoint(), token=""))
    assert "token" in str(exc_info.value).lower()
    assert "re-pair" in str(exc_info.value).lower()
    request.assert_not_called()
    assert path.exists()
