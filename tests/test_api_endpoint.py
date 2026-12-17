"""Remote API endpoint adapter tests."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.models import api_endpoint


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
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._base_url = "http://host:9000"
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
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._base_url = "http://host:9000"
    adapter._token = "token"
    adapter._output_destination = "host"

    request = _transcribe_with_mocked_urlopen(adapter)

    headers = _request_headers(request)

    assert headers["content-type"].startswith("multipart/form-data")
    assert headers["authorization"] == "Bearer token"
    assert headers[api_endpoint.OUTPUT_DESTINATION_HEADER.lower()] == "host"


def test_transcribe_keeps_client_output_by_default():
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._base_url = "http://host:9000"

    request = _transcribe_with_mocked_urlopen(adapter)

    headers = _request_headers(request)

    assert headers["content-type"].startswith("multipart/form-data")
    assert "authorization" not in headers
    assert api_endpoint.OUTPUT_DESTINATION_HEADER.lower() not in headers


# ---------------------------------------------------------------------
# Desktop text-filter forwarding


def test_desktop_filter_header_is_forwarded_before_host_paste():
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._base_url = "http://host:9000"
    adapter._output_destination = "host"
    request = MagicMock(return_value=b'{"text":"hello"}')
    with patch.object(adapter, "_request", request):
        adapter.transcribe(np.ones(16000), request_id="stable-recording", text_filters=True)
    headers = request.call_args.kwargs["headers"]
    assert headers[api_endpoint.TEXT_FILTERS_HEADER] == "on"
    assert headers[api_endpoint.OUTPUT_DESTINATION_HEADER] == "host"
    assert headers[api_endpoint.REQUEST_ID_HEADER] == "stable-recording"


def test_disabled_filter_sends_no_filter_header():
    adapter = api_endpoint.APIEndpointAdapter()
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
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="http://host", port=9000)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


def test_load_reads_remote_output_permission(monkeypatch):
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(
            model_loaded=True, remote_output_allowed=True
        ),
    )
    adapter.load(url="http://host", port=9000)
    assert adapter.remote_output_allowed is True


def test_missing_remote_output_permission_fails_closed(monkeypatch):
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="http://host", port=9000)
    assert adapter.remote_output_allowed is False


def test_health_probe_has_a_hard_wall_clock_timeout(monkeypatch):
    """DNS/connect hangs must not hold the model-load thread forever."""
    adapter = api_endpoint.APIEndpointAdapter()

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
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=False),
    )
    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(url="http://host", port=9000)
    assert adapter.is_loaded is False
    assert adapter.is_host_model_loading is True


def test_transcribe_refuses_when_host_model_loading():
    """When the host model is still loading, transcribe raises a clear
    RuntimeError instead of sending to /asr (which would 500)."""
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = False
    adapter._host_model_loading = True
    adapter._base_url = "http://host:9000"

    import numpy as np
    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.transcribe(np.ones(16000, dtype=np.float32))


def test_transcribe_refuses_with_distinct_message_when_host_down():
    """When the host is genuinely unreachable, transcribe raises the
    original 'not reachable' message (no mention of 'still loading')."""
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = False
    adapter._host_model_loading = False
    adapter._base_url = "http://host:9000"

    import numpy as np
    import pytest
    with pytest.raises(RuntimeError) as excinfo:
        adapter.transcribe(np.ones(16000, dtype=np.float32))
    assert "still loading" not in str(excinfo.value).lower()
    assert "not reachable" in str(excinfo.value).lower()


def test_load_resets_host_loading_flags(monkeypatch):
    """Calling load() a second time resets the host-state flags even
    if a previous load left them set (e.g. model switch)."""
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._host_model_loading = True
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(url="http://host", port=9000)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


def test_load_handles_non_json_health_response(monkeypatch):
    """A proxy that returns HTML to /health must surface a clean
    RuntimeError rather than a JSONDecodeError traceback."""
    adapter = api_endpoint.APIEndpointAdapter()
    monkeypatch.setattr(
        adapter, "_request", lambda *a, **kw: b"<html>not the api</html>"
    )
    import pytest
    # The retry path swallows the inner RuntimeError into the
    # generic "not reachable" message; the important contract is
    # that we never raise json.JSONDecodeError to the caller.
    with pytest.raises(RuntimeError, match="not reachable"):
        adapter.load(url="http://host", port=9000)


def test_load_health_probe_uses_short_timeout(monkeypatch):
    """The /health probe must use the short PROBE_TIMEOUT_SECONDS
    (liveness ping) rather than the 120s transcription timeout, so a
    dead host fails fast and the client can show the calm
    ``client_connecting`` state within seconds instead of minutes of
    amber "loading"."""
    adapter = api_endpoint.APIEndpointAdapter()
    seen: dict = {}

    def fake_request_json(method: str, path: str, **kw):
        seen.update(kw)
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", fake_request_json)
    adapter.load(url="http://host", port=9000)
    assert seen.get("timeout") == api_endpoint.PROBE_TIMEOUT_SECONDS
    assert api_endpoint.PROBE_TIMEOUT_SECONDS < 120.0


def test_unload_clears_host_state_flags():
    """unload() must reset host-model flags so a subsequent model
    switch starts from a clean slate."""
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._host_model_loaded = True
    adapter._host_model_loading = True
    adapter.unload()
    assert adapter._loaded is False
    assert adapter._host_model_loaded is False
    assert adapter._host_model_loading is False


def test_load_eventually_succeeds_after_model_becomes_ready(monkeypatch):
    """Simulate the retry path: first call sees model_loaded=false,
    a later call sees model_loaded=true. The adapter should end up
    ready with the loading flag cleared."""
    adapter = api_endpoint.APIEndpointAdapter()
    responses = iter(
        [_health_response(model_loaded=False), _health_response(model_loaded=True)]
    )
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: next(responses))

    import pytest
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(url="http://host", port=9000)
    assert adapter.is_host_model_loading is True
    assert adapter.is_loaded is False

    adapter.load(url="http://host", port=9000)
    assert adapter.is_loaded is True
    assert adapter.is_host_model_loading is False


# ---------------------------------------------------------------------
# Duration-bounded /asr socket timeout
# ---------------------------------------------------------------------


def test_transcribe_timeout_bounded_by_audio_duration():
    """Streaming chunks must not sit out the full 120s batch timeout on a
    black-holed connection: the bound is max(45, 2*duration+10), capped
    at the configured timeout."""
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    adapter._base_url = "http://host:9000"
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
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._loaded = True
    with patch.object(
        adapter, "_request_json", return_value={"model_loaded": True}
    ) as req:
        assert adapter.check_host_alive() is True
    req.assert_called_once_with(
        "GET", "/health", timeout=api_endpoint.PROBE_TIMEOUT_SECONDS
    )
    assert adapter._loaded is True


def test_check_host_alive_unreachable_marks_disconnected():
    adapter = api_endpoint.APIEndpointAdapter()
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
    adapter = api_endpoint.APIEndpointAdapter()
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

    adapter = api_endpoint.APIEndpointAdapter()
    _no_sleep(monkeypatch)

    def route(*a, **kw):
        if adapter._base_url.startswith("http://dead"):
            raise RuntimeError("API endpoint request failed: refused")
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", route)
    adapter.load(
        url="http://dead", port=9000, fallback_urls=["http://alive:9000"]
    )
    assert adapter.is_loaded is True
    assert adapter._base_url == "http://alive:9000"


def test_load_prefers_ready_host_over_loading_primary(monkeypatch):
    """A merely-reachable (still loading) primary must not shadow a
    fully-ready fallback."""
    adapter = api_endpoint.APIEndpointAdapter()
    _no_sleep(monkeypatch)

    def route(*a, **kw):
        if adapter._base_url.startswith("http://slow"):
            return _health_response(model_loaded=False)
        return _health_response(model_loaded=True)

    monkeypatch.setattr(adapter, "_request_json", route)
    adapter.load(
        url="http://slow", port=9000, fallback_urls=["http://ready:9000"]
    )
    assert adapter.is_loaded is True
    assert adapter._base_url == "http://ready:9000"
    assert adapter.is_host_model_loading is False


def test_load_reports_loading_when_all_reachable_are_loading(monkeypatch):
    """No ready host anywhere, but hosts answer: amber waiting state,
    mentioning the reachable candidate."""
    import pytest

    adapter = api_endpoint.APIEndpointAdapter()
    _no_sleep(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=False),
    )
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(
            url="http://slow", port=9000, fallback_urls=["http://slow2:9000"]
        )
    assert adapter.is_loaded is False
    assert adapter.is_host_model_loading is True


def test_load_learns_advertised_addresses(monkeypatch):
    """A /health ``addresses`` field becomes future failover routes
    (port-matched, self excluded)."""
    adapter = api_endpoint.APIEndpointAdapter()
    _no_sleep(monkeypatch)

    payload = _health_response(model_loaded=True)
    payload["addresses"] = ["192.0.2.9", "100.64.0.1", "192.0.2.9"]
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: payload)
    adapter.load(url="http://192.0.2.9", port=9000)
    assert adapter.is_loaded is True
    assert adapter.advertised_base_urls == ["http://100.64.0.1:9000"]


def test_fallback_urls_deduped_and_port_normalized(monkeypatch):
    """Duplicate and port-less fallbacks are cleaned; primary excluded."""
    adapter = api_endpoint.APIEndpointAdapter()
    _no_sleep(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "_request_json",
        lambda *a, **kw: _health_response(model_loaded=True),
    )
    adapter.load(
        url="http://dead",
        port=9000,
        fallback_urls=["http://dead:9000", "otherhost", "http://dead"],
    )
    assert adapter._fallback_urls == ["http://otherhost:9000"]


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
                    url="http://192.0.2.9", port=9000, token="",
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
            {"api_endpoint_urls": json.dumps(["http://100.64.0.1:9000"])}
        )
        kwargs = app._api_endpoint_kwargs()
        assert kwargs["fallback_urls"] == ["http://100.64.0.1:9000"]
        assert kwargs["url"] == "http://192.0.2.9"

    def test_kwargs_empty_without_persisted_list(self):
        app = self._app({})
        assert app._api_endpoint_kwargs()["fallback_urls"] == []

    def test_learned_urls_merged_and_persisted(self):
        import json

        app = self._app(
            {
                "api_endpoint_url": "http://192.0.2.9",
                "api_endpoint_urls": json.dumps(["http://100.64.0.1:9000"]),
            }
        )
        app.transcription._adapter.advertised_base_urls = [
            "http://100.64.0.1:9000",  # duplicate: kept once
            "http://10.0.0.5:9000",  # new: appended
            "http://192.0.2.9:9000",  # primary host: skipped
        ]
        app._persist_learned_endpoint_urls()
        assert json.loads(app._store["api_endpoint_urls"]) == [
            "http://100.64.0.1:9000",
            "http://10.0.0.5:9000",
        ]
