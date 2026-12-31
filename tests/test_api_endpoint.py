"""Remote API endpoint adapter tests."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch
import urllib.error

import numpy as np
import pytest

from src.host_identity import generate_host_identity
from src.models import api_endpoint


_TEST_IDENTITY = generate_host_identity()
TEST_CERT_PEM = _TEST_IDENTITY.cert_pem
TEST_HOST_ID = _TEST_IDENTITY.host_id


def _new_adapter() -> api_endpoint.APIEndpointAdapter:
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._pinned_cert_pem = TEST_CERT_PEM
    adapter._base_url = "https://host:9000"
    return adapter


def _transcribe_with_mocked_urlopen(adapter: api_endpoint.APIEndpointAdapter):
    response = MagicMock()
    response.read.return_value = b'{"text": "hello"}'
    response.__enter__.return_value = response

    with patch("src.models.api_endpoint.urllib.request.urlopen", return_value=response) as urlopen:
        assert adapter.transcribe(np.ones(16000, dtype=np.float32)) == "hello"

    urlopen.assert_called_once()
    return urlopen.call_args.args[0]


def _request_headers(request) -> dict[str, str]:
    return {name.lower(): value for name, value in request.header_items()}


def test_update_output_destination_changes_future_request_headers():
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._base_url = "https://host:9000"
    adapter._token = "token"

    adapter.update_output_destination("host")
    request = _transcribe_with_mocked_urlopen(adapter)
    headers = _request_headers(request)
    assert headers[api_endpoint.OUTPUT_DESTINATION_HEADER.lower()] == "host"

    adapter.update_output_destination("client")
    request = _transcribe_with_mocked_urlopen(adapter)
    headers = _request_headers(request)
    assert api_endpoint.OUTPUT_DESTINATION_HEADER.lower() not in headers


def test_transcribe_sends_host_output_header_when_enabled():
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._base_url = "https://host:9000"
    adapter._token = "token"
    adapter._output_destination = "host"

    request = _transcribe_with_mocked_urlopen(adapter)

    headers = _request_headers(request)

    assert headers["content-type"].startswith("multipart/form-data")
    assert headers["authorization"] == "Bearer token"
    assert headers[api_endpoint.OUTPUT_DESTINATION_HEADER.lower()] == "host"


def test_transcribe_keeps_client_output_by_default():
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._base_url = "https://host:9000"

    request = _transcribe_with_mocked_urlopen(adapter)

    headers = _request_headers(request)

    assert headers["content-type"].startswith("multipart/form-data")
    assert "authorization" not in headers
    assert api_endpoint.OUTPUT_DESTINATION_HEADER.lower() not in headers


# ---------------------------------------------------------------------
# Desktop text-filter forwarding


def test_desktop_filter_header_is_forwarded_before_host_paste():
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._base_url = "https://host:9000"
    adapter._output_destination = "host"
    request = MagicMock(return_value=b'{"text":"hello"}')
    with patch.object(adapter, "_request", request):
        adapter.transcribe(np.ones(16000), request_id="stable-recording", text_filters=True)
    headers = request.call_args.kwargs["headers"]
    assert headers[api_endpoint.TEXT_FILTERS_HEADER] == "on"
    assert headers[api_endpoint.OUTPUT_DESTINATION_HEADER] == "host"
    assert headers[api_endpoint.REQUEST_ID_HEADER] == "stable-recording"


def test_disabled_filter_sends_no_filter_header():
    adapter = _new_adapter()
    adapter._loaded = True
    request = MagicMock(return_value=b'{"text":"uh hello"}')
    with patch.object(adapter, "_request", request):
        assert adapter.transcribe(np.ones(16000), text_filters=False) == "uh hello"
    assert api_endpoint.TEXT_FILTERS_HEADER not in request.call_args.kwargs["headers"]


def test_service_passes_filter_mode_to_remote_adapter():
    from src.models.service import TranscriptionService

    service = TranscriptionService("api_endpoint")
    adapter = MagicMock()
    adapter.is_loaded = True
    adapter.transcribe.return_value = "hello"
    service._adapter = adapter
    audio = np.ones(8)
    try:
        assert service.transcribe(audio, request_id="recording", text_filters=True) == "hello"
        adapter.transcribe.assert_called_once_with(audio, request_id="recording", text_filters=True)
    finally:
        service.shutdown()


# ---------------------------------------------------------------------
# Tests for the host-model-loading distinction
# ---------------------------------------------------------------------


def _health_response(
    model_loaded: bool, *, remote_output_allowed: bool | None = None
) -> dict:
    payload = {
        "status": "ok",
        "model": "parakeet",
        "model_loaded": model_loaded,
        "available_models": ["parakeet", "moonshine"],
    }
    if remote_output_allowed is not None:
        payload["remote_output_allowed"] = remote_output_allowed
    return payload


def test_load_sets_loaded_when_host_model_loaded(monkeypatch):
    """load() returns successfully and marks adapter ready when the host
    says its model is loaded."""
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


def test_load_reads_remote_output_permission(monkeypatch):
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(
            model_loaded=True, remote_output_allowed=True
        ),
    )
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.remote_output_allowed is True


def test_missing_remote_output_permission_fails_closed(monkeypatch):
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.remote_output_allowed is False


def test_health_probe_has_a_hard_wall_clock_timeout(monkeypatch):
    """DNS/connect hangs must not hold the model-load thread forever."""
    adapter = _new_adapter()

    def _hang(*_a, **_kw):
        time.sleep(2.0)
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", _hang)
    with pytest.raises(TimeoutError, match="timed out"):
        adapter._probe_health(timeout=0.01)


def test_load_refuses_and_sets_host_loading_flag_when_host_model_not_ready(
    monkeypatch,
):
    """load() raises a clean RuntimeError when the host reports
    ``model_loaded=false``, and exposes ``is_host_model_loading=True``
    so the caller can show the waiting state instead of the generic
    connecting one."""
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=False),
    )
    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_loaded is False
    assert adapter.is_host_model_loading is True


def test_transcribe_refuses_when_host_model_loading():
    """When the host model is still loading, transcribe raises a clear
    RuntimeError instead of sending to /asr (which would 500)."""
    adapter = _new_adapter()
    adapter._loaded = False
    adapter._host_model_loading = True
    adapter._base_url = "https://host:9000"

    import numpy as np
    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.transcribe(np.ones(16000, dtype=np.float32))


def test_transcribe_refuses_with_distinct_message_when_host_down():
    """When the host is genuinely unreachable, transcribe raises the
    original 'not reachable' message (no mention of 'still loading')."""
    adapter = _new_adapter()
    adapter._loaded = False
    adapter._host_model_loading = False
    adapter._base_url = "https://host:9000"

    import numpy as np
    import pytest
    with pytest.raises(RuntimeError) as excinfo:
        adapter.transcribe(np.ones(16000, dtype=np.float32))
    assert "still loading" not in str(excinfo.value).lower()
    assert "not reachable" in str(excinfo.value).lower()


def test_load_resets_host_loading_flags(monkeypatch):
    """Calling load() a second time resets the host-state flags even
    if a previous load left them set (e.g. model switch)."""
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._host_model_loading = True
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


def test_load_handles_non_json_health_response(monkeypatch):
    """A proxy that returns HTML to /health must surface a clean
    RuntimeError rather than a JSONDecodeError traceback."""
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter, "_request", lambda *a, **kw: b"<html>not the api</html>"
    )
    import pytest
    # The retry path swallows the inner RuntimeError into the
    # generic "not reachable" message; the important contract is
    # that we never raise json.JSONDecodeError to the caller.
    with pytest.raises(RuntimeError, match="not reachable"):
        adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)


def test_load_health_probe_uses_short_timeout(monkeypatch):
    """The /health probe must use the short PROBE_TIMEOUT_SECONDS
    (liveness ping) rather than the 120s transcription timeout, so a
    dead host fails fast and the client can show the calm
    ``client_connecting`` state within seconds instead of minutes of
    amber "loading"."""
    adapter = _new_adapter()
    seen: dict = {}

    def fake_request_json(method: str, path: str, **kw):
        seen.update(kw)
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", fake_request_json)
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert seen.get("timeout") == api_endpoint.PROBE_TIMEOUT_SECONDS
    assert api_endpoint.PROBE_TIMEOUT_SECONDS < 120.0


def test_unload_clears_host_state_flags():
    """unload() must reset host-model flags so a subsequent model
    switch starts from a clean slate."""
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._host_model_loaded = True
    adapter._host_model_loading = True
    adapter.unload()
    assert adapter._loaded is False
    assert adapter._host_model_loaded is False
    assert adapter._host_model_loading is False


def test_load_eventually_succeeds_after_model_becomes_ready(monkeypatch):
    """Simulate the retry path: first load sees model_loaded=false on
    every probe, the next load sees model_loaded=true. The adapter should
    end up ready with the loading flag cleared."""
    adapter = _new_adapter()
    state = {"ready": False}
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=state["ready"]),
    )

    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_host_model_loading is True
    assert adapter.is_loaded is False

    state["ready"] = True
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


# ---------------------------------------------------------------------
# Duration-bounded /asr socket timeout
# ---------------------------------------------------------------------


def test_transcribe_timeout_bounded_by_audio_duration():
    """Streaming chunks must not sit out the full 120s batch timeout on a
    black-holed connection: the bound is max(45, 2*duration+10), capped
    at the configured timeout."""
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._base_url = "https://host:9000"
    adapter._timeout = 120.0

    response = MagicMock()
    response.read.return_value = b'{"text": "x"}'
    response.__enter__.return_value = response

    # 20s streaming chunk -> 2*20+10 = 50s (not 120s).
    with patch(
        "src.models.api_endpoint.urllib.request.urlopen", return_value=response
    ) as urlopen:
        adapter.transcribe(np.ones(16000 * 20, dtype=np.float32))
    assert urlopen.call_args.kwargs["timeout"] == 50.0

    # 2s tail -> floor of 45s keeps headroom for host-side queueing.
    with patch(
        "src.models.api_endpoint.urllib.request.urlopen", return_value=response
    ) as urlopen:
        adapter.transcribe(np.ones(16000 * 2, dtype=np.float32))
    assert urlopen.call_args.kwargs["timeout"] == 45.0

    # Long batch recording -> capped at the configured 120s.
    with patch(
        "src.models.api_endpoint.urllib.request.urlopen", return_value=response
    ) as urlopen:
        adapter.transcribe(np.ones(16000 * 90, dtype=np.float32))
    assert urlopen.call_args.kwargs["timeout"] == 120.0


# ---------------------------------------------------------------------
# check_host_alive: idle liveness probing
# ---------------------------------------------------------------------


def test_check_host_alive_ok_keeps_loaded():
    adapter = _new_adapter()
    adapter._loaded = True
    with patch.object(
        adapter, "_request_json", return_value={"model_loaded": True}
    ) as req:
        assert adapter.check_host_alive() is True
    req.assert_called_once_with(
        "GET",
        "/health",
        timeout=api_endpoint.PROBE_TIMEOUT_SECONDS,
        base_url="https://host:9000",
    )
    assert adapter._loaded is True


def test_check_host_alive_unreachable_marks_disconnected():
    adapter = _new_adapter()
    adapter._loaded = True
    adapter._host_model_loaded = True
    with patch.object(
        adapter, "_request_json", side_effect=RuntimeError("no route")
    ):
        assert adapter.check_host_alive() is False
    assert adapter._loaded is False
    assert adapter._host_model_loaded is False
    assert adapter._host_model_loading is False


def test_check_host_alive_host_model_loading_marks_waiting():
    adapter = _new_adapter()
    adapter._loaded = True
    with patch.object(
        adapter,
        "_request_json",
        return_value={"status": "ok", "model_loaded": False},
    ):
        assert adapter.check_host_alive() is False
    assert adapter._loaded is False
    assert adapter._host_model_loading is True


# ---------------------------------------------------------------------
# Multi-route failover: LAN / Tailscale / WireGuard candidates
# ---------------------------------------------------------------------


def _refusing_request(*a, **kw):
    raise RuntimeError("API endpoint request failed: connection refused")


def _no_sleep(monkeypatch):
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)


def test_load_fails_over_to_ready_fallback(monkeypatch):
    """Primary dead, fallback ready: adapter connects via the fallback
    and rewrites ``_base_url`` to the winner."""
    import pytest  # noqa: F401  (keeps style consistent)

    adapter = _new_adapter()
    _no_sleep(monkeypatch)

    def route(*a, **kw):
        base = kw.get("base_url") or adapter._base_url
        if base.startswith("https://dead"):
            raise RuntimeError("API endpoint request failed: refused")
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", route)
    adapter.load(
        url="https://dead", port=9000, pinned_cert_pem=TEST_CERT_PEM, fallback_urls=["https://alive:9000"]
    )
    assert adapter.is_loaded is True
    assert adapter._base_url == "https://alive:9000"


def test_load_prefers_ready_host_over_loading_primary(monkeypatch):
    """A merely-reachable (still loading) primary must not shadow a
    fully-ready fallback."""
    adapter = _new_adapter()
    _no_sleep(monkeypatch)

    def route(*a, **kw):
        base = kw.get("base_url") or adapter._base_url
        if base.startswith("https://slow"):
            return _health_response(model_loaded=False)
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", route)
    adapter.load(
        url="https://slow", port=9000, pinned_cert_pem=TEST_CERT_PEM, fallback_urls=["https://ready:9000"]
    )
    assert adapter.is_loaded is True
    assert adapter._base_url == "https://ready:9000"
    assert adapter.is_host_model_loading is False


def test_load_reports_loading_when_all_reachable_are_loading(monkeypatch):
    """No ready host anywhere, but hosts answer: amber waiting state,
    mentioning the reachable candidate."""
    import pytest

    adapter = _new_adapter()
    _no_sleep(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=False),
    )
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(
            url="https://slow", port=9000, pinned_cert_pem=TEST_CERT_PEM, fallback_urls=["https://slow2:9000"]
        )
    assert adapter.is_loaded is False
    assert adapter.is_host_model_loading is True


def test_load_learns_advertised_addresses(monkeypatch):
    """A /health ``addresses`` field becomes future failover routes
    (port-matched, self excluded)."""
    adapter = _new_adapter()
    _no_sleep(monkeypatch)

    payload = _health_response(model_loaded=True)
    payload["addresses"] = ["192.0.2.9", "100.64.0.1", "192.0.2.9"]
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: payload)
    adapter.load(url="https://192.0.2.9", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.is_loaded is True
    assert adapter.advertised_base_urls == ["https://100.64.0.1:9000"]


def test_fallback_urls_deduped_and_port_normalized(monkeypatch):
    """Duplicate and port-less fallbacks are cleaned; primary excluded."""
    adapter = _new_adapter()
    _no_sleep(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(
        url="https://dead",
        port=9000,
        pinned_cert_pem=TEST_CERT_PEM,
        fallback_urls=["https://dead:9000", "otherhost", "https://dead"],
    )
    assert adapter._fallback_urls == ["https://otherhost:9000"]


class TestEndpointFallbackPersistence:
    """main.py persists host-learned routes and feeds them back."""

    def _app(self, persisted):
        from types import SimpleNamespace

        from src.main import Application

        app = Application.__new__(Application)
        store = dict(persisted)
        app._load_persisted = lambda key, default="": store.get(key, default)
        app._persist = lambda key, value: store.__setitem__(key, value)
        app.config = SimpleNamespace(
            model=SimpleNamespace(
                api_endpoint=SimpleNamespace(
                    url="https://192.0.2.9", port=9000, token="",
                    timeout_seconds=120.0,
                )
            )
        )
        app.logger = MagicMock()
        app.transcription = MagicMock()
        app._store = store
        return app

    def test_kwargs_include_persisted_fallbacks(self):
        import json

        app = self._app(
            {"api_endpoint_urls": json.dumps(["https://100.64.0.1:9000"])}
        )
        kwargs = app._api_endpoint_kwargs()
        assert kwargs["fallback_urls"] == ["https://100.64.0.1:9000"]
        assert kwargs["url"] == "https://192.0.2.9"

    def test_kwargs_empty_without_persisted_list(self):
        app = self._app({})
        assert app._api_endpoint_kwargs()["fallback_urls"] == []

    def test_learned_urls_persisted_separately_and_tailscale_only(self):
        import json

        app = self._app(
            {
                "api_endpoint_url": "https://192.0.2.9",
                "api_endpoint_urls": json.dumps(["https://100.64.0.1:9000"]),
            }
        )
        app.transcription._adapter.advertised_base_urls = [
            "https://10.0.0.5:9000",  # LAN: ignored (Tailscale only)
            "https://100.64.0.2:9000",  # new Tailscale route
            "https://100.64.0.2:9000",  # duplicate: kept once
            "https://192.0.2.9:9000",  # primary host: skipped
        ]
        app._persist_learned_endpoint_urls()
        # User alternates are untouched; learned routes live in their own
        # scoped keys.
        assert json.loads(app._store["api_endpoint_urls"]) == [
            "https://100.64.0.1:9000"
        ]
        assert json.loads(app._store["api_endpoint_learned_urls"]) == [
            "https://100.64.0.2:9000"
        ]
        assert app._store["api_endpoint_learned_host"] == "192.0.2.9:9000"
        assert app._all_api_endpoint_fallback_urls() == [
            "https://100.64.0.1:9000",
            "https://100.64.0.2:9000",
        ]

# ---------------------------------------------------------------------
# Pinned HTTPS / TLS enforcement
# ---------------------------------------------------------------------


def test_request_passes_pinned_ssl_context_to_urlopen():
    adapter = _new_adapter()
    response = MagicMock()
    response.read.return_value = b'{"ok": true}'
    response.__enter__.return_value = response
    with patch(
        "src.models.api_endpoint.urllib.request.urlopen", return_value=response
    ) as urlopen:
        adapter._request("GET", "/health", timeout=5.0)
    context = urlopen.call_args.kwargs.get("context")
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_request_without_pin_fails_closed():
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._base_url = "https://host:9000"
    with patch("src.models.api_endpoint.urllib.request.urlopen") as urlopen:
        with pytest.raises(api_endpoint.APIEndpointError, match="re-pair"):
            adapter._request("GET", "/health")
    urlopen.assert_not_called()


def test_load_without_pin_fails_closed(monkeypatch):
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    with pytest.raises(api_endpoint.APIEndpointError, match="re-pair"):
        adapter.load(url="https://host", port=9000)
    assert adapter.is_loaded is False


def test_normalize_base_url_https_default_and_rejects_http():
    assert api_endpoint._normalize_base_url("host", 9000) == "https://host:9000"
    assert api_endpoint._normalize_base_url("", 9000) == "https://127.0.0.1:9000"
    assert (
        api_endpoint._normalize_base_url("https://host:7777", 9000)
        == "https://host:7777"
    )
    with pytest.raises(ValueError) as exc_info:
        api_endpoint._normalize_base_url("http://host", 9000)
    assert "https" in str(exc_info.value).lower()
    assert "re-pair" in str(exc_info.value).lower()


def test_parse_endpoint_urls_https_and_rejects_http():
    assert api_endpoint.parse_endpoint_urls(
        "host, https://other:7777, https://host/",
        9000,
    ) == ["https://host:9000", "https://other:7777"]
    with pytest.raises(ValueError):
        api_endpoint.parse_endpoint_urls("host, http://other", 9000)


def test_load_rejects_persisted_http_url_fail_closed(monkeypatch):
    adapter = _new_adapter()
    monkeypatch.setattr(adapter, "_request_json", MagicMock())
    with pytest.raises(api_endpoint.APIEndpointError, match="https"):
        adapter.load(
            url="http://host", port=9000, pinned_cert_pem=TEST_CERT_PEM
        )
    adapter._request_json.assert_not_called()


def test_load_drops_http_fallback_with_warning_and_uses_primary(
    monkeypatch, caplog
):
    adapter = _new_adapter()
    request = MagicMock(
        return_value=_health_response(model_loaded=True)
    )
    monkeypatch.setattr(adapter, "_request_json", request)
    with caplog.at_level(logging.WARNING, logger="src.models.api_endpoint"):
        adapter.load(
            url="https://host",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=["http://other:9000"],
        )
    assert adapter.is_loaded is True
    assert adapter._fallback_urls == []
    assert adapter._base_url == "https://host:9000"
    assert any(
        "Ignoring invalid fallback route" in record.getMessage()
        for record in caplog.records
    )
    request.assert_called_once()


def test_certificate_verification_failure_reports_identity_changed():
    adapter = _new_adapter()
    cert_error = urllib.error.URLError(
        ssl.SSLCertVerificationError("certificate verify failed")
    )
    with patch(
        "src.models.api_endpoint.urllib.request.urlopen",
        side_effect=cert_error,
    ):
        with pytest.raises(api_endpoint.APIEndpointError) as exc_info:
            adapter._request("GET", "/health")
    message = str(exc_info.value).lower()
    assert "identity" in message or "certificate" in message
    assert "re-pair" in message


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps(
            {
                "status": "ok",
                "model": "parakeet",
                "model_loaded": True,
                "model_ready": True,
                "preview_supported": True,
                "available_models": ["parakeet"],
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


def test_load_over_real_tls_accepts_pinned_cert_and_rejects_other_cert():
    identity = generate_host_identity()
    other = generate_host_identity()
    materialized = identity.materialize_ssl_files()
    certfile, keyfile = materialized.__enter__()
    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile, keyfile)
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        adapter = api_endpoint.APIEndpointAdapter()
        adapter.load(
            url="127.0.0.1",
            port=port,
            pinned_cert_pem=identity.cert_pem,
            timeout_seconds=5.0,
        )
        assert adapter.is_loaded is True
        assert adapter._base_url == f"https://127.0.0.1:{port}"

        wrong = api_endpoint.APIEndpointAdapter()
        with pytest.raises(api_endpoint.APIEndpointError) as exc_info:
            wrong.load(
                url="127.0.0.1",
                port=port,
                pinned_cert_pem=other.cert_pem,
                timeout_seconds=5.0,
            )
        assert "re-pair" in str(exc_info.value).lower()
        assert wrong.is_loaded is False
    finally:
        server.shutdown()
        server.server_close()
        try:
            materialized.__exit__(None, None, None)
        except Exception:
            pass


def _kwargs_app(store=None):
    from types import SimpleNamespace

    from src.main import Application

    store = dict(store or {})
    app = Application.__new__(Application)
    app._load_persisted = lambda key, default="": store.get(key, default)
    app._persist = lambda key, value: store.__setitem__(key, value)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            api_endpoint=SimpleNamespace(
                url="https://192.0.2.9",
                port=9000,
                token="",
                timeout_seconds=120.0,
                fallback_urls=[],
            )
        )
    )
    app.logger = MagicMock()
    return app


def test_api_endpoint_kwargs_passes_pinned_cert_and_host_id():
    import src.main as main_module
    from src.host_pin import save_host_pin

    identity = generate_host_identity()
    save_host_pin(
        main_module.PROJECT_ROOT,
        "pin-token",
        identity.cert_pem,
        identity.host_id,
    )
    kwargs = _kwargs_app()._api_endpoint_kwargs()
    assert kwargs["pinned_cert_pem"].strip().startswith(
        "-----BEGIN CERTIFICATE-----"
    )
    assert kwargs["host_id"] == identity.host_id
    assert kwargs["token"] == "pin-token"
    assert kwargs["url"] == "https://192.0.2.9"


def test_api_endpoint_kwargs_fail_closed_without_pin():
    import src.main as main_module
    from src.host_pin import clear_host_pin

    clear_host_pin(main_module.PROJECT_ROOT)
    app = _kwargs_app({"api_endpoint_token": "stale-token"})
    kwargs = app._api_endpoint_kwargs()
    assert kwargs["pinned_cert_pem"] == ""
    assert kwargs["host_id"] == ""
    assert kwargs["token"] == ""


# ---------------------------------------------------------------------
# Pin diagnosis propagation and adapter fail-closed before probing
# ---------------------------------------------------------------------


def test_api_endpoint_kwargs_legacy_pin_reports_specific_error_and_repair_clears(
    monkeypatch,
):
    import src.main as main_module
    from src.host_pin import clear_host_pin, save_host_pin

    clear_host_pin(main_module.PROJECT_ROOT)
    (main_module.PROJECT_ROOT / ".selected_api_endpoint_token").write_text(
        "legacy-secret-token", encoding="utf-8"
    )
    kwargs = _kwargs_app()._api_endpoint_kwargs()
    assert kwargs["token"] == ""
    assert kwargs["pinned_cert_pem"] == ""
    assert kwargs["host_id"] == ""
    assert "older" in kwargs["pin_error"].lower()
    assert "legacy-secret-token" not in kwargs["pin_error"]

    adapter = api_endpoint.APIEndpointAdapter()
    request = MagicMock()
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(api_endpoint.APIEndpointError) as exc_info:
        adapter.load(**kwargs)
    assert "older" in str(exc_info.value).lower()
    assert "re-pair" in str(exc_info.value).lower()
    request.assert_not_called()

    identity = generate_host_identity()
    save_host_pin(
        main_module.PROJECT_ROOT,
        "fresh-token",
        identity.cert_pem,
        identity.host_id,
    )
    fresh = _kwargs_app()._api_endpoint_kwargs()
    assert fresh["pin_error"] == ""
    assert fresh["token"] == "fresh-token"
    assert fresh["pinned_cert_pem"].strip().startswith("-----BEGIN CERTIFICATE-----")
    assert fresh["host_id"] == identity.host_id


def test_api_endpoint_kwargs_and_adapter_report_incomplete_pin(monkeypatch):
    import src.main as main_module
    from src.host_pin import clear_host_pin

    clear_host_pin(main_module.PROJECT_ROOT)
    identity = generate_host_identity()
    (main_module.PROJECT_ROOT / ".selected_api_endpoint_token").write_text(
        "tok-only", encoding="utf-8"
    )
    (main_module.PROJECT_ROOT / ".selected_api_endpoint_cert").write_text(
        identity.cert_pem, encoding="utf-8"
    )
    # host_id missing -> incomplete rather than legacy/missing
    kwargs = _kwargs_app()._api_endpoint_kwargs()
    assert "incomplete" in kwargs["pin_error"].lower()
    assert "host id" in kwargs["pin_error"].lower()
    adapter = api_endpoint.APIEndpointAdapter()
    request = MagicMock()
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(api_endpoint.APIEndpointError, match="incomplete"):
        adapter.load(**kwargs)
    request.assert_not_called()


def test_load_with_pin_error_raises_without_probing(monkeypatch):
    adapter = api_endpoint.APIEndpointAdapter()
    request = MagicMock(return_value=_health_response(model_loaded=True))
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(
        api_endpoint.APIEndpointError,
        match="older VoxNote build",
    ):
        adapter.load(
            url="https://host",
            port=9000,
            pinned_cert_pem="",
            token="",
            host_id="",
            pin_error="Saved host pairing is from an older VoxNote build; Forget host and re-pair.",
        )
    request.assert_not_called()
    assert adapter.is_loaded is False


# ---------------------------------------------------------------------
# check_host_alive: return to primary + thread-safe route publication
# ---------------------------------------------------------------------


def _fallback_adapter() -> api_endpoint.APIEndpointAdapter:
    adapter = _new_adapter()
    adapter._base_url = "https://fallback:9000"
    adapter._primary_url = "https://primary:9000"
    adapter._loaded = True
    adapter._host_model_loaded = True
    return adapter


def test_check_host_alive_switches_back_to_ready_primary(monkeypatch):
    adapter = _fallback_adapter()
    seen: list[str] = []

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        seen.append(base)
        if base == "https://primary:9000":
            return {
                "model_loaded": True,
                "model_ready": True,
                "addresses": ["100.64.0.5"],
            }
        return {
            "model_loaded": True,
            "model_ready": True,
            "addresses": ["100.64.0.9"],
        }

    monkeypatch.setattr(adapter, "_request_json", req)
    assert adapter.check_host_alive() is True
    assert seen == ["https://primary:9000"]
    assert adapter._base_url == "https://primary:9000"
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False
    assert adapter.advertised_base_urls == ["https://100.64.0.5:9000"]
    assert adapter.advertised_addresses_present is True


def test_check_host_alive_primary_dead_stays_on_ready_fallback(monkeypatch):
    adapter = _fallback_adapter()
    seen: list[str] = []

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        seen.append(base)
        if base == "https://primary:9000":
            raise RuntimeError("API endpoint request failed: refused")
        return {"model_loaded": True, "model_ready": True}

    monkeypatch.setattr(adapter, "_request_json", req)
    assert adapter.check_host_alive() is True
    assert seen == ["https://primary:9000", "https://fallback:9000"]
    assert adapter._base_url == "https://fallback:9000"
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


def test_check_host_alive_primary_loading_stays_on_ready_fallback(monkeypatch):
    adapter = _fallback_adapter()

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        if base == "https://primary:9000":
            return {
                "model_loaded": False,
                "model_ready": False,
                "addresses": ["100.64.0.8"],
            }
        return {
            "model_loaded": True,
            "model_ready": True,
            "addresses": ["100.64.0.9"],
        }

    monkeypatch.setattr(adapter, "_request_json", req)
    assert adapter.check_host_alive() is True
    assert adapter._base_url == "https://fallback:9000"
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False
    # Advertised routes come from the payload of the route that answered
    # (fallback), never from the merely-loading primary probe.
    assert adapter.advertised_base_urls == ["https://100.64.0.9:9000"]
    assert adapter.advertised_addresses_present is True


def test_check_host_alive_primary_cert_error_does_not_clear_loaded_on_fallback(
    monkeypatch,
):
    adapter = _fallback_adapter()

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        if base == "https://primary:9000":
            raise api_endpoint.APIEndpointError(
                "Host identity changed or certificate verification failed; "
                "Forget host and re-pair."
            )
        return {"model_loaded": True, "model_ready": True}

    monkeypatch.setattr(adapter, "_request_json", req)
    assert adapter.check_host_alive() is True
    assert adapter._base_url == "https://fallback:9000"
    assert adapter.is_loaded is True
    assert adapter._host_model_loaded is True


def test_check_host_alive_primary_and_fallback_dead_marks_disconnected(
    monkeypatch,
):
    adapter = _fallback_adapter()
    monkeypatch.setattr(
        adapter, "_request_json", MagicMock(side_effect=RuntimeError("down"))
    )
    assert adapter.check_host_alive() is False
    assert adapter._base_url == "https://fallback:9000"
    assert adapter.is_loaded is False
    assert adapter._host_model_loaded is False
    assert adapter._host_model_loading is False


def test_check_host_alive_stale_epoch_probe_does_not_switch_route(monkeypatch):
    adapter = _fallback_adapter()
    entered = threading.Event()
    release = threading.Event()

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        if base == "https://primary:9000":
            entered.set()
            assert release.wait(3.0)
            return {"model_loaded": True, "model_ready": True}
        return {"model_loaded": True, "model_ready": True}

    monkeypatch.setattr(adapter, "_request_json", req)
    result: dict[str, bool] = {}
    thread = threading.Thread(
        target=lambda: result.setdefault("alive", adapter.check_host_alive())
    )
    thread.start()
    assert entered.wait(2.0)
    # Another load/route publication invalidates the in-flight probe.
    with adapter._route_lock:
        adapter._route_epoch += 1
    release.set()
    thread.join(3.0)
    assert not thread.is_alive()
    assert adapter._base_url == "https://fallback:9000"
    assert result.get("alive") is True


def test_transcribe_keeps_pre_switch_route_open_during_concurrent_switch(
    monkeypatch,
):
    adapter = _fallback_adapter()
    adapter._token = "tok"
    started = threading.Event()
    release = threading.Event()
    requested_urls: list[str] = []

    def fake_urlopen(request, timeout=None, context=None):
        requested_urls.append(request.full_url)
        if "fallback" in request.full_url:
            started.set()
            assert release.wait(3.0)
        response = MagicMock()
        response.read.return_value = b'{"text": "ok"}'
        response.__enter__.return_value = response
        return response

    monkeypatch.setattr(api_endpoint.urllib.request, "urlopen", fake_urlopen)

    def req(method, path, **kw):
        base = kw.get("base_url") or adapter._base_url
        return {"model_loaded": True, "model_ready": True}

    monkeypatch.setattr(adapter, "_request_json", req)
    results: list[str] = []
    thread = threading.Thread(
        target=lambda: results.append(
            adapter.transcribe(np.ones(1600, dtype=np.float32))
        )
    )
    thread.start()
    assert started.wait(2.0)
    # Switch active route while the fallback request is still in flight.
    assert adapter.check_host_alive() is True
    assert adapter._base_url == "https://primary:9000"
    release.set()
    thread.join(3.0)
    assert not thread.is_alive()
    assert results == ["ok"]
    assert requested_urls[0].startswith("https://fallback:9000/asr")
    # Next request uses the recovered primary.
    assert adapter.transcribe(np.ones(1600, dtype=np.float32)) == "ok"
    assert requested_urls[1].startswith("https://primary:9000/asr")


def test_advertised_addresses_present_tracks_latest_health_payload(monkeypatch):
    adapter = _new_adapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.advertised_addresses_present is False
    assert adapter.advertised_base_urls == []

    adapter2 = _new_adapter()
    payload = _health_response(model_loaded=True)
    payload["addresses"] = []
    monkeypatch.setattr(adapter2, "_request_json", lambda *a, **kw: payload)
    adapter2.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter2.advertised_addresses_present is True
    assert adapter2.advertised_base_urls == []


def test_failed_liveness_probe_clears_advertised_addresses_present(monkeypatch):
    adapter = _new_adapter()
    payload = _health_response(model_loaded=True)
    payload["addresses"] = ["100.64.0.5"]
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: payload)
    adapter.load(url="https://host", port=9000, pinned_cert_pem=TEST_CERT_PEM)
    assert adapter.advertised_addresses_present is True
    monkeypatch.setattr(
        adapter,
        "_request_json",
        MagicMock(side_effect=RuntimeError("host down")),
    )
    assert adapter.check_host_alive() is False
    assert adapter.advertised_addresses_present is False
