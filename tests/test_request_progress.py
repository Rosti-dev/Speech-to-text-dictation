"""Desktop API working status without real HTTP, Tk, clipboard or inference."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.floating_window import FloatingController, FloatingWindow
from src.main import Application
from src.models.api_endpoint import RemoteAsrError
from src.request_progress import RequestProgress, RequestProgressSnapshot
from src.state import AppState, StateManager


@pytest.fixture
def clock():
    return [100.0]


def test_request_elapsed_time_counts_until_finish_and_then_stops(clock):
    progress = RequestProgress(lambda: clock[0])
    assert progress.snapshot() is None
    token = progress.begin()
    clock[0] += 3.2
    assert progress.snapshot().caption == "Working… 3.2 s"
    progress.finish(token, success=True)
    clock[0] += 100
    assert progress.snapshot().caption == "Done in 3.2 s"
    assert progress.snapshot().active_count == 0


def test_retry_does_not_reset_start_time(clock):
    progress = RequestProgress(lambda: clock[0])
    token = progress.begin()
    clock[0] += 2
    progress.set_phase(token, "retrying")
    assert progress.snapshot().caption == "Waiting / retrying… 2.0 s"
    clock[0] += 5
    progress.set_phase(token, "working")
    assert progress.snapshot().caption == "Working… 7.0 s"


def test_old_or_duplicate_finish_cannot_clear_new_work_or_replace_new_result(clock):
    progress = RequestProgress(lambda: clock[0])
    older = progress.begin()
    clock[0] += 1
    newer = progress.begin()
    assert progress.snapshot().active_count == 2
    clock[0] += 2
    progress.finish(newer, success=True)
    clock[0] += 10
    progress.finish(older, success=False)
    progress.finish(older, success=False)
    assert progress.snapshot().caption == "Done in 2.0 s"
    newest = progress.begin()
    progress.finish(older, success=True)
    assert progress.snapshot().active_count == 1
    assert progress.snapshot().phase == "working"
    progress.finish(newest, success=True)


def client_app(clock):
    app = Application.__new__(Application)
    app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
    app._request_progress = RequestProgress(lambda: clock[0])
    app._shutdown_event = threading.Event()
    app.transcription = MagicMock()
    app.logger = MagicMock()
    app._active_text_filter_labels = lambda: None
    app._update_floating_state = MagicMock()
    app._note_client_connection_failure = MagicMock()
    app._TRANSCRIBE_RETRY_BASE_SECONDS = 0.001
    app._TRANSCRIBE_RETRY_MAX_SECONDS = 0.001
    return app


def test_api_status_is_working_during_request_and_done_after_response(clock):
    app = client_app(clock)

    def respond(audio, **kwargs):
        assert app._request_progress_snapshot().phase == "working"
        clock[0] += 4.8
        return "transcript"

    app.transcription.transcribe.side_effect = respond
    assert app._transcribe_with_retry(np.ones(8), source="batch") == "transcript"
    assert app._request_progress_snapshot().caption == "Done in 4.8 s"
    assert app._update_floating_state.call_count == 2


def test_api_retry_keeps_elapsed_counter_and_original_request_id(clock):
    app = client_app(clock)

    def first(audio, **kwargs):
        clock[0] += 2
        raise RemoteAsrError("HTTP 503: busy", 503, retry_after=2)

    def wait(timeout):
        assert app._request_progress_snapshot().phase == "retrying"
        assert app._request_progress_snapshot().elapsed_seconds == 2
        clock[0] += timeout
        return False

    def second(audio, **kwargs):
        assert app._request_progress_snapshot().elapsed_seconds == 4
        clock[0] += 1
        return "okay"

    app.transcription.transcribe.side_effect = lambda *a, **kw: (
        first(*a, **kw) if app.transcription.transcribe.call_count == 1 else second(*a, **kw)
    )
    stop = SimpleNamespace(wait=wait)
    assert app._transcribe_with_retry(np.ones(8), source="retry", stop_event=stop) == "okay"
    assert app._request_progress_snapshot().caption == "Done in 5.0 s"
    calls = app.transcription.transcribe.call_args_list
    assert calls[0].kwargs["request_id"] == calls[1].kwargs["request_id"]
    app._note_client_connection_failure.assert_not_called()


def test_failed_request_ends_timer_but_does_not_claim_host_work_was_cancelled(clock):
    app = client_app(clock)
    failure = TimeoutError("lost response")

    def fail(audio, **kwargs):
        clock[0] += 10
        raise failure

    app.transcription.transcribe.side_effect = fail
    with pytest.raises(TimeoutError):
        app._transcribe_with_retry(np.ones(8), source="batch", max_attempts=1)
    clock[0] += 50
    assert app._request_progress_snapshot().caption == "No result yet · 10.0 s"
    assert app._request_progress_snapshot().active_count == 0
    assert failure.asr_request_id


def test_local_inference_and_optional_preview_do_not_create_api_timer(clock):
    from src.recording_preview import RecordingPreview

    app = client_app(clock)
    app.config.model.active = "parakeet"
    app.transcription.transcribe.return_value = "local"
    assert app._transcribe_with_retry(np.ones(8), source="local") == "local"
    app.config.model.active = "api_endpoint"
    audio = SimpleNamespace(sample_rate=16000, snapshot_range=lambda *a: np.ones(32000))
    app.transcription.try_transcribe_preview.return_value = "preview"
    preview = RecordingPreview(audio, app.transcription, lambda: True, lambda text: text, MagicMock())
    preview._active = True
    preview.tick()
    assert app._request_progress_snapshot() is None


def test_working_mic_state_is_visible_for_idle_outbox_but_recording_stays_listening(clock):
    app = client_app(clock)
    app._update_floating_state = Application._update_floating_state.__get__(app)
    app._floating_visible = True
    app._floating_controller = MagicMock()
    app._is_streaming_mode_enabled = lambda: False
    app._is_remote_client_output_host = lambda: False
    app.state = StateManager()
    token = app._request_progress.begin()
    assert app._floating_state_for_current() == "working"
    app._update_floating_state()
    app._floating_controller.set_state.assert_called_once_with("working")
    app.state.transition(AppState.RECORDING)
    assert app._floating_state_for_current() == "listening"
    app._request_progress.finish(token, success=True)


def test_timer_caption_does_not_change_transcript_or_redraw_unchanged_caption():
    window = FloatingWindow(on_toggle=lambda: None)
    window.set_text("transcript stays selectable")
    window._request_label = MagicMock()
    status = RequestProgressSnapshot("working", 3.2, 1)
    window.set_request_progress(status)
    window.set_request_progress(status)
    window._request_label.configure.assert_called_once_with(
        text="Working… 3.2 s", fg=window.COLORS["accent_working"],
    )
    assert window._current_text == "transcript stays selectable"


def test_active_request_guards_destination_even_when_background_outbox_is_idle(clock):
    app = client_app(clock)
    app.state = StateManager()
    app._remote_client_output_destination = "client"
    app._persist = MagicMock()
    app._request_progress.begin()
    app._toggle_remote_client_output()
    assert app._remote_client_output_destination == "client"
    app._persist.assert_not_called()


def test_shutdown_after_response_does_not_report_success_or_leave_timer_running(clock):
    app = client_app(clock)

    def respond(audio, **kwargs):
        clock[0] += 2
        app._shutdown_event.set()
        return "late response"

    app.transcription.transcribe.side_effect = respond
    with pytest.raises(RuntimeError, match="stopping"):
        app._transcribe_with_retry(np.ones(8), source="shutdown")
    assert app._request_progress_snapshot().phase == "unfinished"
    assert app._request_progress_snapshot().active_count == 0


def test_silence_response_still_completes_request_timer(clock):
    app = client_app(clock)
    app.transcription.transcribe.return_value = ""
    assert app._transcribe_with_retry(np.ones(8), source="silence") == ""
    assert app._request_progress_snapshot().phase == "done"


def test_controller_refreshes_timer_on_ui_pump_without_new_threads(monkeypatch):
    import src.floating_window as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    window = MagicMock()
    provider = MagicMock(return_value=RequestProgressSnapshot("working", 1.0, 1))
    controller = FloatingController(window, progress_provider=provider)
    controller._pump()
    window.set_request_progress.assert_called_once_with(provider.return_value)
    clock[0] += 0.1
    controller._pump()
    assert provider.call_count == 1
    clock[0] += 0.2
    controller._pump()
    assert provider.call_count == 2
    controller.destroy_on_main()
    controller._pump()
    assert provider.call_count == 2
