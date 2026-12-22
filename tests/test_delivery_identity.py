"""Retry identities survive outbox storage; no real network or input."""
import io
import threading
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.host_identity import generate_host_identity
from src.main import Application
from src.models.api_endpoint import APIEndpointAdapter, RemoteAsrError, REQUEST_ID_HEADER
from src.outbox import pending_request_id, save_pending


def client_app():
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        model=SimpleNamespace(active="api_endpoint"),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app._shutdown_event = threading.Event()
    app._TRANSCRIBE_RETRY_BASE_SECONDS = 0.0001
    app._TRANSCRIBE_RETRY_MAX_SECONDS = 0.0001
    app.transcription = MagicMock()
    app.logger = MagicMock()
    app._note_client_connection_failure = MagicMock()
    app._streaming_lock = threading.RLock()
    app._streaming_session_id = 1
    app._streaming_processed_samples = 0
    app._is_remote_client_output_host = lambda: True
    app._apply_text_filters = lambda text: text
    app.tray = MagicMock()
    return app


def test_one_identity_per_retry_group_and_new_identity_per_dictation():
    app = client_app()
    app.transcription.transcribe.side_effect = [TimeoutError(), TimeoutError(), "ok", "next"]
    audio = np.ones(20, dtype=np.float32)
    assert app._transcribe_with_retry(audio, source="test") == "ok"
    calls = app.transcription.transcribe.call_args_list
    ids = [call.kwargs["request_id"] for call in calls]
    assert len(set(ids)) == 1
    app._transcribe_with_retry(audio, source="same audio, new dictation")
    assert app.transcription.transcribe.call_args.kwargs["request_id"] != ids[0]


def test_failure_carries_identity_into_outbox(tmp_path):
    app = client_app()
    app.transcription.transcribe.side_effect = TimeoutError("lost response")
    audio = np.ones(160, dtype=np.float32)
    with pytest.raises(TimeoutError) as exc:
        app._transcribe_with_retry(audio, source="test", max_attempts=1)
    request_id = exc.value.asr_request_id
    path = save_pending(tmp_path, audio, 16000, request_id=request_id)
    assert pending_request_id(path) == request_id
    assert pending_request_id(path) == request_id  # next application start


def test_pending_legacy_id_persists_and_same_second_saves_do_not_overwrite(tmp_path):
    audio = np.zeros(160, dtype=np.float32)
    first = save_pending(tmp_path, audio, 16000)
    second = save_pending(tmp_path, audio, 16000)
    assert first != second and first.exists() and second.exists()
    assert pending_request_id(first) != pending_request_id(second)
    legacy = tmp_path / "pending_20260101_000000.wav"
    legacy.write_bytes(b"old recording")
    rid = pending_request_id(legacy)
    assert pending_request_id(legacy) == rid
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_audio_write_exposes_no_pending_job(tmp_path, monkeypatch):
    import soundfile
    monkeypatch.setattr(soundfile, "write", MagicMock(side_effect=OSError("disk unavailable")))
    with pytest.raises(OSError):
        save_pending(tmp_path, np.zeros(8), 16000)
    assert list(tmp_path.iterdir()) == []


def test_busy_response_honors_retry_after_without_reconnecting():
    app = client_app()
    app._shutdown_event = MagicMock()
    app._shutdown_event.wait.return_value = False
    app.transcription.transcribe.side_effect = [
        RemoteAsrError("API endpoint returned HTTP 503: busy", 503, retry_after=2), "ok",
    ]
    assert app._transcribe_with_retry(np.ones(8), source="test") == "ok"
    app._shutdown_event.wait.assert_called_once_with(timeout=2)
    app._note_client_connection_failure.assert_not_called()


def test_endpoint_forwards_supplied_identity(monkeypatch):
    adapter = APIEndpointAdapter()
    adapter._loaded = True
    request = MagicMock(return_value=b'{"text":"ok"}')
    monkeypatch.setattr(adapter, "_request", request)
    assert adapter.transcribe(np.ones(160), request_id="persisted-id") == "ok"
    assert request.call_args.kwargs["headers"][REQUEST_ID_HEADER] == "persisted-id"


def test_remote_error_keeps_busy_status_and_retry_after(monkeypatch):
    import src.models.api_endpoint as endpoint_module
    error = urllib.error.HTTPError(
        "http://fake/asr", 503, "busy", {"Retry-After": "2"}, io.BytesIO(b"busy"),
    )
    monkeypatch.setattr(endpoint_module.urllib.request, "urlopen", MagicMock(side_effect=error))
    adapter = APIEndpointAdapter()
    adapter._base_url = "https://fake"
    adapter._pinned_cert_pem = generate_host_identity().cert_pem
    with pytest.raises(RemoteAsrError) as exc:
        adapter._request("POST", "/asr")
    assert exc.value.status_code == 503 and exc.value.retry_after == 2


def test_host_loaded_but_not_ready_is_not_advertised_as_connected(monkeypatch):
    adapter = APIEndpointAdapter()
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: {
        "model_loaded": True, "model_ready": False,
    })
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(
            url="https://host",
            pinned_cert_pem=generate_host_identity().cert_pem,
        )
    adapter._loaded = True
    assert adapter.check_host_alive() is False
    assert adapter.is_loaded is False


def test_finalizer_replays_exact_prefix_id_before_remaining_tail():
    app = client_app()
    app._streaming_retry_ranges = {1: (0, 8, "accepted-prefix")}
    app.transcription.transcribe.return_value = "prefix"
    parts = []
    audio = np.arange(20, dtype=np.float32)
    processed = app._recover_streaming_request(audio, 1, 0, parts)
    assert processed == 8 and parts == ["prefix"]
    call = app.transcription.transcribe.call_args
    assert np.array_equal(call.args[0], audio[:8])
    assert call.kwargs["request_id"] == "accepted-prefix"
    assert app._streaming_retry_ranges == {}


def test_finalizer_shutdown_saves_prefix_and_tail_as_separate_jobs():
    app = client_app()
    app._streaming_retry_ranges = {1: (0, 8, "accepted-prefix")}
    app._shutdown_event.set()
    app.transcription.transcribe.side_effect = TimeoutError("offline")
    app._save_failed_audio = MagicMock()
    audio = np.arange(20, dtype=np.float32)
    assert app._recover_streaming_request(audio, 1, 0, []) is None
    prefix, tail = app._save_failed_audio.call_args_list
    assert np.array_equal(prefix.args[0], audio[:8])
    assert prefix.kwargs["request_id"] == "accepted-prefix"
    assert np.array_equal(tail.args[0], audio[8:]) and not tail.kwargs


@pytest.mark.parametrize("failed", [False, True])
def test_late_old_worker_cannot_mutate_new_session(failed):
    app = client_app()
    app.config.audio = SimpleNamespace(sample_rate=16000)
    app._streaming_stop_event = threading.Event()
    app._streaming_transcribe_lock = threading.Lock()
    app._streaming_chunk_seconds = 0.02
    app._streaming_min_chunk_seconds = 0.01
    app._streaming_silence_seconds = 0.5
    app._streaming_silence_rms_threshold = 0.01
    app._streaming_worker_interval = 0.001
    app._streaming_retry_ranges = {}
    app.audio = SimpleNamespace(get_frames=lambda: [np.ones(800, dtype=np.float32)])
    app._wait_for_model_ready = lambda **kwargs: True
    app._save_failed_audio = MagicMock()

    def finish_old(*args, **kwargs):
        app._streaming_session_id = 2
        app._streaming_processed_samples = 900
        if failed:
            raise TimeoutError("old request timed out")
        return "old result"

    app._transcribe_with_retry = MagicMock(side_effect=finish_old)
    app._streaming_worker_loop(session_id=1, stop_event=app._streaming_stop_event)
    assert app._streaming_processed_samples == 900
    assert app._streaming_retry_ranges == {}
    app._save_failed_audio.assert_called_once()
    assert app._save_failed_audio.call_args.kwargs["request_id"] == (
        app._transcribe_with_retry.call_args.kwargs["request_id"]
    )


def test_stale_streaming_tail_is_preserved():
    app = client_app()
    app.config.audio = SimpleNamespace(sample_rate=16000)
    app.vad = SimpleNamespace(is_loaded=False)
    app._is_transcription_candidate = lambda audio, source: True
    app._active_text_filter_labels = lambda: []
    app._save_failed_audio = MagicMock()

    app._preserve_streaming_tail(
        np.ones(16000, dtype=np.float32), reason="test race"
    )

    app._save_failed_audio.assert_called_once()
    assert len(app._save_failed_audio.call_args.args[0]) == 16000


def test_result_returning_during_quit_is_not_delivered_and_keeps_retry_id():
    app = client_app()

    def late_result(*args, **kwargs):
        app._shutdown_event.set()
        return "must not reach the current field"

    app.transcription.transcribe.side_effect = late_result
    with pytest.raises(RuntimeError, match="stopping") as exc:
        app._transcribe_with_retry(np.ones(8), source="late", request_id="accepted-job")
    assert exc.value.asr_request_id == "accepted-job"
    assert app.transcription.transcribe.call_count == 1


def test_filter_mode_is_frozen_across_retry_and_changes_for_next_recording():
    from src.user_prefs import update_pref

    update_pref(filter_filler_uh=True)
    app = client_app()
    calls = []

    def transcribe(audio, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            update_pref(filter_filler_uh=False)
            raise TimeoutError("lost response")
        return "okay"

    app.transcription.transcribe.side_effect = transcribe
    assert app._transcribe_with_retry(np.ones(8), source="retry") == "okay"
    assert calls[0]["text_filters"] is True and calls[1]["text_filters"] is True
    assert calls[0]["request_id"] == calls[1]["request_id"]
    app._transcribe_with_retry(np.ones(8), source="next recording")
    assert calls[-1]["text_filters"] is False
    assert calls[-1]["request_id"] != calls[0]["request_id"]


def test_pending_sidecar_preserves_filter_scope_across_client_restarts(tmp_path):
    from src.outbox import pending_text_filters

    path = save_pending(tmp_path, np.ones(8), 16000, request_id="already-accepted", text_filters=True)
    assert pending_request_id(path) == "already-accepted"
    assert pending_text_filters(path) is True
    legacy = tmp_path / "pending_legacy.wav"
    legacy.write_bytes(b"audio")
    legacy.with_suffix(".json").write_text('{"request_id":"old-job"}', encoding="utf-8")
    assert pending_request_id(legacy) == "old-job"
    assert pending_text_filters(legacy) is False


def test_failed_remote_delivery_carries_filter_mode_for_pending_storage():
    from src.user_prefs import update_pref

    update_pref(filter_filler_uh=True)
    app = client_app()
    app.transcription.transcribe.side_effect = TimeoutError("offline")
    with pytest.raises(TimeoutError) as exc:
        app._transcribe_with_retry(np.ones(8), source="retry", max_attempts=1)
    assert exc.value.asr_text_filters is True


def test_streaming_prefix_replays_original_filter_mode_after_settings_changed():
    from src.user_prefs import update_pref

    update_pref(filter_filler_uh=False)
    app = client_app()
    app._streaming_retry_ranges = {1: (0, 8, "accepted-prefix", True)}
    app.transcription.transcribe.return_value = "prefix"
    assert app._recover_streaming_request(np.arange(20, dtype=np.float32), 1, 0, []) == 8
    assert app.transcription.transcribe.call_args.kwargs["text_filters"] is True
