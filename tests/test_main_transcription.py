"""Application transcription and streaming finalizer tests."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.models.api_endpoint import APIEndpointAdapter
from src.state import AppState
from src.main import MIN_TRANSCRIPTION_DURATION_SECONDS, Application


def _minimal_app(vad_timestamps=None, transcribe_result="transcript"):
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        model=SimpleNamespace(active="parakeet"),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app.logger = MagicMock()
    app.vad = MagicMock()
    app.vad.is_loaded = True
    app.vad.get_speech_timestamps.return_value = vad_timestamps if vad_timestamps is not None else []
    app.transcription = MagicMock()
    app.transcription.transcribe.return_value = transcribe_result
    app.tray = MagicMock()
    app.history = MagicMock()
    app._queue_local_remote_text = MagicMock()
    app._model_is_loaded = True
    app._model_is_loading = False
    app._model_load_event = threading.Event()
    app._shutdown_event = threading.Event()
    app._model_load_event.set()
    app._last_transcription = ""
    app._save_failed_audio = MagicMock()
    return app


def _request_headers(request) -> dict[str, str]:
    return {name.lower(): value for name, value in request.header_items()}


def test_batch_process_transcribes_when_vad_finds_no_speech():
    app = _minimal_app(vad_timestamps=[], transcribe_result="low volume whisper")
    audio = np.zeros(3200, dtype=np.float32)

    with (
        patch("src.main.sf", create=True),
        patch("src.main.paste_text") as paste_text,
    ):
        app._process_audio(audio)

    app.transcription.transcribe.assert_called_once()
    assert np.array_equal(app.transcription.transcribe.call_args.args[0], audio)
    paste_text.assert_called_once_with("low volume whisper", restore_delay=0)
    app.tray.set_last_text.assert_called_once_with("low volume whisper")
    app.history.add.assert_called_once_with("low volume whisper", "parakeet")
    assert "%s audio: VAD found no speech (%.2fs); transcribing anyway" in [
        call.args[0] for call in app.logger.info.call_args_list
    ]


def test_batch_process_skips_sub_minimum_duration_audio():
    app = _minimal_app(transcribe_result="should not happen")
    audio = np.zeros(1000, dtype=np.float32)

    app._process_audio(audio)

    app.transcription.transcribe.assert_not_called()
    app.tray.set_last_text.assert_not_called()
    app.history.add.assert_not_called()
    app.logger.info.assert_any_call(
        "Skipping %s audio: %.2fs is below %.2fs minimum transcription duration",
        "Batch recording",
        0.0625,
        MIN_TRANSCRIPTION_DURATION_SECONDS,
    )


def test_batch_process_does_not_paste_or_save_empty_transcription():
    app = _minimal_app(vad_timestamps=[], transcribe_result="")
    audio = np.zeros(3200, dtype=np.float32)

    with patch("src.main.sf", create=True):
        app._process_audio(audio)

    app.transcription.transcribe.assert_called_once()
    assert np.array_equal(app.transcription.transcribe.call_args.args[0], audio)
    app.tray.set_last_text.assert_not_called()
    app.history.add.assert_not_called()
    app._save_failed_audio.assert_not_called()


# ---------------------------------------------------------------------------
# Offline batch dictation: queue in the outbox instead of blocking
# ---------------------------------------------------------------------------


def test_api_endpoint_batch_offline_queues_instead_of_holding():
    """Host unreachable in api_endpoint mode: use a short bounded retry,
    then queue the recording in the outbox and return to idle so the
    user can keep dictating. Nothing local is pasted (the destination
    decides), and the outbox delivers it when the host returns."""
    app = _minimal_app()
    app.config.model.active = "api_endpoint"
    app._transcribe_with_retry = MagicMock(
        side_effect=RuntimeError(
            "API endpoint is not reachable: https://192.0.2.9:9000"
        )
    )
    audio = np.zeros(3200, dtype=np.float32)

    with (
        patch("src.main.sf", create=True),
        patch("src.main.paste_text") as paste_text,
    ):
        app._process_audio(audio)

    app._save_failed_audio.assert_called_once()
    paste_text.assert_not_called()
    assert app._transcribe_with_retry.call_args.kwargs.get("max_attempts") == 2
    app.logger.warning.assert_any_call(
        "Host unreachable; queuing recording in the outbox "
        "for delivery when it returns (%s)",
        "API endpoint is not reachable: https://192.0.2.9:9000",
    )


def test_api_endpoint_batch_success_still_uses_bounded_retry():
    app = _minimal_app(transcribe_result="host text")
    app.config.model.active = "api_endpoint"
    app._transcribe_with_retry = MagicMock(return_value="host text")
    audio = np.zeros(3200, dtype=np.float32)

    with (
        patch("src.main.sf", create=True),
        patch("src.main.paste_text") as paste_text,
    ):
        app._process_audio(audio)

    paste_text.assert_called_once_with("host text", restore_delay=0)
    app.history.add.assert_called_once_with("host text", "api_endpoint")
    assert app._transcribe_with_retry.call_args.kwargs.get("max_attempts") == 2


def test_local_batch_keeps_infinite_retry():
    """Local models never hand audio to the outbox: no host involved."""
    app = _minimal_app(transcribe_result="local text")
    app._transcribe_with_retry = MagicMock(return_value="local text")
    audio = np.zeros(3200, dtype=np.float32)

    with (
        patch("src.main.sf", create=True),
        patch("src.main.paste_text") as paste_text,
    ):
        app._process_audio(audio)

    paste_text.assert_called_once_with("local text", restore_delay=0)
    assert app._transcribe_with_retry.call_args.kwargs.get("max_attempts") is None


def test_transcribe_with_retry_bounded_attempts_stop_after_limit():
    app = _minimal_app()
    app._TRANSCRIBE_RETRY_BASE_SECONDS = 0.01
    app._TRANSCRIBE_RETRY_MAX_SECONDS = 0.02
    app.transcription.transcribe = MagicMock(
        side_effect=RuntimeError(
            "API endpoint is not reachable: https://192.0.2.9:9000"
        )
    )

    with pytest.raises(RuntimeError):
        app._transcribe_with_retry(np.zeros(10), source="test", max_attempts=2)

    assert app.transcription.transcribe.call_count == 2


def test_batch_process_host_output_mode_does_not_paste_locally():
    """Remote Mode: the host pastes on its screen; the client must NOT
    paste here, but it keeps the transcript in history and on its own
    clipboard so remote dictation is not a black hole."""
    app = _minimal_app(vad_timestamps=[], transcribe_result="host transcript")
    app._remote_client_output_destination = "host"
    audio = np.zeros(3200, dtype=np.float32)

    with (
        patch("src.main.sf", create=True),
        patch("src.main.paste_text") as paste_text,
        patch(
            "src.output.clipboard.copy_to_clipboard", return_value=True
        ) as copy_to_clipboard,
    ):
        app._process_audio(audio)

    app.transcription.transcribe.assert_called_once()
    paste_text.assert_not_called()
    app.history.add.assert_called_once_with("host transcript", "parakeet")
    copy_to_clipboard.assert_called_once_with("host transcript")
    app.tray.set_last_text.assert_called_once_with("host transcript")


def test_finalize_streaming_history_remote_mode_keeps_history_and_clipboard():
    app = _minimal_app()
    app._remote_client_output_destination = "host"
    app._streaming_finalize_lock = threading.RLock()

    with patch(
        "src.output.clipboard.copy_to_clipboard", return_value=True
    ) as copy_to_clipboard:
        app._finalize_streaming_history(["hello", ", world"])

    app.history.add.assert_called_once_with("hello, world", "parakeet")
    copy_to_clipboard.assert_called_once_with("hello, world")


def test_streaming_finalizer_transcribes_vad_empty_tail_and_releases_lock():
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        model=SimpleNamespace(active="parakeet"),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app.logger = MagicMock()
    app.vad = MagicMock()
    app.vad.is_loaded = True
    app.vad.get_speech_timestamps.return_value = []
    app.transcription = MagicMock()
    app.transcription.transcribe.return_value = "tail transcript"
    app.tray = MagicMock()
    app.history = MagicMock()
    app._model_is_loaded = True
    app._model_load_event = threading.Event()
    app._shutdown_event = threading.Event()
    app._wait_for_model_ready = MagicMock(return_value=True)
    app._streaming_session_id = 9
    app._streaming_processed_samples = 0
    app._streaming_text_parts = []
    app._streaming_lock = threading.RLock()
    app._streaming_transcribe_lock = threading.Lock()
    app._streaming_finalize_lock = MagicMock()
    app._streaming_finalize_lock.__enter__ = MagicMock(return_value=app._streaming_finalize_lock)
    app._streaming_finalize_lock.__exit__ = MagicMock(return_value=False)
    app._streaming_finalize_thread = threading.current_thread()

    audio = np.zeros(3200, dtype=np.float32)
    with patch("src.main.paste_text") as paste_text:
        app._streaming_finalize_async(audio, session_id=9, processed=0, parts=[], parts_offset=0)

    app.transcription.transcribe.assert_called_once()
    assert np.array_equal(app.transcription.transcribe.call_args.args[0], audio)
    paste_text.assert_called_once_with("tail transcript", restore_delay=0)
    app.history.add.assert_called_once_with("tail transcript", "parakeet")
    app._streaming_finalize_lock.release.assert_called_once_with()


def test_streaming_finalizer_releases_lock_on_transcription_failure():
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        model=SimpleNamespace(active="parakeet"),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app.logger = MagicMock()
    app.vad = MagicMock()
    app.vad.is_loaded = True
    app.vad.get_speech_timestamps.return_value = [{"start": 0, "end": 1}]
    app.transcription = MagicMock()
    app.transcription.transcribe.side_effect = RuntimeError("boom")
    app.tray = MagicMock()
    app.history = MagicMock()
    app._model_is_loaded = True
    app._model_load_event = threading.Event()
    app._shutdown_event = threading.Event()
    app._wait_for_model_ready = MagicMock(return_value=True)
    app._save_failed_audio = MagicMock()
    app._streaming_session_id = 9
    app._streaming_processed_samples = 0
    app._streaming_text_parts = []
    app._streaming_lock = threading.RLock()
    app._streaming_transcribe_lock = threading.Lock()
    app._streaming_finalize_lock = MagicMock()
    app._streaming_finalize_lock.__enter__ = MagicMock(return_value=app._streaming_finalize_lock)
    app._streaming_finalize_lock.__exit__ = MagicMock(return_value=False)
    app._streaming_finalize_thread = threading.current_thread()

    audio = np.zeros(3200, dtype=np.float32)
    app._streaming_finalize_async(audio, session_id=9, processed=0, parts=[], parts_offset=0)

    app.transcription.transcribe.assert_called_once()
    assert np.array_equal(app.transcription.transcribe.call_args.args[0], audio)
    app._save_failed_audio.assert_called_once()
    app.history.add.assert_not_called()
    app._streaming_finalize_lock.release.assert_called_once_with()


# ---------------------------------------------------------------------------
# Readiness beep: the api_endpoint client stays silent
# ---------------------------------------------------------------------------


def test_ready_sound_silent_for_api_endpoint_client():
    """Connecting to the host must not beep (main-program request).

    ``winsound`` is stubbed via ``sys.modules`` so no real beep can
    escape even on Windows; the assertion is that ``Beep`` is never
    reached when the active model is the remote host.
    """
    app = _minimal_app()
    app.config.model.active = "api_endpoint"
    fake_winsound = MagicMock()
    with (
        patch("sys.platform", "win32"),
        patch.dict("sys.modules", {"winsound": fake_winsound}),
    ):
        app._play_ready_sound()
    fake_winsound.Beep.assert_not_called()


def test_ready_sound_beeps_for_local_model():
    """Local model loads keep the 880 Hz readiness beep."""
    app = _minimal_app()  # parakeet
    fake_winsound = MagicMock()
    with (
        patch("sys.platform", "win32"),
        patch.dict("sys.modules", {"winsound": fake_winsound}),
    ):
        app._play_ready_sound()
    fake_winsound.Beep.assert_called_once_with(880, 200)


def test_ready_sound_silent_off_windows():
    app = _minimal_app()
    fake_winsound = MagicMock()
    with (
        patch("sys.platform", "linux"),
        patch.dict("sys.modules", {"winsound": fake_winsound}),
    ):
        app._play_ready_sound()
    fake_winsound.Beep.assert_not_called()


def test_validate_hotkey_combo_exclude_own_slot():
    """Re-capturing a slot with its own value must not self-collide."""
    app = _minimal_app()
    app.config.hotkey = SimpleNamespace(
        combo="ctrl+shift+y", combo2="", combo3="ctrl+<"
    )
    assert app._validate_hotkey_combo("ctrl+<", exclude=("ctrl+<",)) is None
    err = app._validate_hotkey_combo("ctrl+shift+y", exclude=("ctrl+<",))
    assert err is not None and "already used" in err
