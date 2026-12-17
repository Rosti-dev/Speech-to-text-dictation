"""Desktop-only UI/delivery regressions. No real Tk, microphone or input."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.floating_window import FloatingController, FloatingWindow, clamp_window_position
from src.main import Application
from src.state import AppState, StateManager


def app_stub():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.config = SimpleNamespace(model=SimpleNamespace(active="parakeet"),
                                 audio=SimpleNamespace(sample_rate=16000))
    app.tray = MagicMock()
    app.tray._streaming_mode = False
    app.host = SimpleNamespace(is_running=False)
    app.transcription = MagicMock()
    app._model_is_loading = False
    app._model_is_loaded = True
    app._remote_client_output_destination = "client"
    app._floating_controller = MagicMock()
    app._floating_visible = True
    app._shutdown_event = threading.Event()
    app._pending_streaming_start = False
    app._pending_enable_after_load = False
    app._persist = MagicMock()
    app._select_model = MagicMock()
    app._force_unload_client_model = MagicMock()
    app._update_tray_state = MagicMock()
    app._start_batch_preview = MagicMock()
    app.state = StateManager()
    app.state.add_callback(app._on_state_change)
    app.audio = MagicMock()
    app.vad = MagicMock()
    return app


@pytest.mark.parametrize("model", ["parakeet", "api_endpoint", "moonshine"])
def test_local_remote_changes_only_output_not_selected_model(model):
    app = app_stub()
    app.config.model.active = model
    if model != "api_endpoint":
        # Remote host output only applies to a paired API endpoint. A local
        # model has no host that can grant remote-typing permission.
        app._toggle_remote_from_floating()
        assert app._remote_client_output_destination == "client"
        app._select_model.assert_not_called()
        app._force_unload_client_model.assert_not_called()
        app.transcription.unload_model.assert_not_called()
        return
    app.transcription._adapter.remote_output_allowed = True
    app._toggle_remote_from_floating()
    assert app._remote_client_output_destination == "host"
    assert app.config.model.active == model
    app._floating_controller.set_remote.assert_called_with(True)
    app._toggle_remote_from_floating()
    assert app._remote_client_output_destination == "client"
    app._floating_controller.set_remote.assert_called_with(False)
    app._select_model.assert_not_called()
    app._force_unload_client_model.assert_not_called()
    app.transcription.unload_model.assert_not_called()
    assert app.transcription.update_api_endpoint_output_destination.call_count == 2


def test_destination_cannot_change_under_accepted_work():
    app = app_stub()
    app.state.transition(AppState.PROCESSING)
    app._toggle_remote_from_floating()
    assert app._remote_client_output_destination == "client"
    app._persist.assert_not_called()


def test_destination_can_change_while_recording_without_streaming():
    """The destination is where the text goes, not where it is computed.

    Switching while the microphone is still open must work: the toggle
    applies to the transcript that follows, without unloading a model or
    changing the selected one.
    """
    app = app_stub()
    app.config.model.active = "api_endpoint"
    app.transcription._adapter.remote_output_allowed = True
    app.tray._streaming_mode = False
    app.state.transition(AppState.RECORDING)
    app._toggle_remote_from_floating()
    assert app._remote_client_output_destination == "host"
    app._persist.assert_called_once_with("remote_client_output_destination", "host")
    app._floating_controller.set_remote.assert_called_with(True)
    app._select_model.assert_not_called()
    app._force_unload_client_model.assert_not_called()
    app.transcription.unload_model.assert_not_called()
    # The recording keeps running; only the delivery target changed.
    assert app.state.state == AppState.RECORDING


def test_destination_cannot_change_during_a_streaming_session():
    app = app_stub()
    app.tray._streaming_mode = True
    app.state.transition(AppState.RECORDING)
    app._toggle_remote_from_floating()
    assert app._remote_client_output_destination == "client"
    app._persist.assert_not_called()


def test_hotkey_start_stop_immediately_mirrors_recording_and_processing():
    app = app_stub()
    app.audio.stop.return_value = np.ones(32000)
    app._is_transcription_candidate = MagicMock(return_value=True)
    with patch("src.main.threading.Thread") as thread:
        app._on_hotkey()
        assert app.state.state == AppState.RECORDING
        app._floating_controller.set_state.assert_called_with("listening")
        app.audio.start.assert_called_once()
        app._on_hotkey()
        assert app.state.state == AppState.PROCESSING
        app._floating_controller.set_state.assert_called_with("processing")
        app.audio.stop.assert_called_once()
        thread.return_value.start.assert_called_once()
    app._process_audio = MagicMock()
    app._process_batch_audio(np.ones(8))
    assert app.state.state == AppState.IDLE
    app._floating_controller.set_state.assert_called_with("ready")


def test_hotkey_queued_while_loading_does_not_claim_microphone_is_listening():
    app = app_stub()
    app._model_is_loaded = False
    app._model_is_loading = True
    app._on_hotkey()
    assert app._pending_enable_after_load
    assert app.state.state == AppState.IDLE
    app.audio.start.assert_not_called()
    app._update_floating_state()
    app._floating_controller.set_state.assert_called_with("loading")


def test_hotkey_can_start_a_new_recording_while_a_transcription_runs():
    """The microphone is free while the host/model transcribes."""
    app = app_stub()
    app.tray._streaming_mode = False
    app.state.transition(AppState.PROCESSING)

    app._on_hotkey()

    assert app.state.state == AppState.RECORDING
    app.audio.start.assert_called_once()


def test_hotkey_does_not_overlap_a_running_streaming_finalizer():
    app = app_stub()
    app.tray._streaming_mode = False
    app.state.transition(AppState.PROCESSING)
    finalizer = MagicMock()
    finalizer.is_alive.return_value = True
    app._streaming_finalize_thread = finalizer

    app._on_hotkey()

    assert app.state.state == AppState.PROCESSING
    app.audio.start.assert_not_called()


def test_hotkey_still_refuses_overlap_when_streaming_mode_is_on():
    app = app_stub()
    app.tray._streaming_mode = True
    app.state.transition(AppState.PROCESSING)

    app._on_hotkey()

    assert app.state.state == AppState.PROCESSING
    app.audio.start.assert_not_called()


def test_overlapping_transcriptions_only_return_to_idle_after_the_last():
    app = app_stub()
    app.state.transition(AppState.PROCESSING)
    app._begin_processing_work()
    app._begin_processing_work()

    app._end_processing_work()
    assert app.state.state == AppState.PROCESSING  # one is still running

    app._end_processing_work()
    assert app.state.state == AppState.IDLE


def test_a_finishing_transcription_does_not_clobber_a_new_recording():
    app = app_stub()
    app.state.transition(AppState.PROCESSING)
    started = threading.Event()
    release = threading.Event()

    def work(_audio):
        started.set()
        assert release.wait(2)

    app._process_audio = work
    thread = threading.Thread(target=app._process_batch_audio, args=(np.ones(8),))
    thread.start()
    try:
        assert started.wait(2)
        app.state.transition(AppState.RECORDING)  # user starts dictating again
    finally:
        release.set()
        thread.join(3)

    assert app.state.state == AppState.RECORDING


def test_mic_button_and_hotkey_share_the_same_callback():
    app = app_stub()
    window = FloatingWindow(on_toggle=app._on_hotkey)
    window._handle_toggle()
    assert app.state.state == AppState.RECORDING
    app._floating_controller.set_state.assert_called_with("listening")


def test_copy_last_is_complete_transcript_not_current_preview():
    app = app_stub()
    app._last_transcription = "The full completed transcript."
    app._copy_transcript_to_clipboard = MagicMock()
    window = FloatingWindow(on_toggle=lambda: None, on_copy_last=app._copy_last_from_floating)
    window.set_text("provisional preview only")
    window._handle_copy_last()
    app._copy_transcript_to_clipboard.assert_called_once_with("The full completed transcript.")


def test_processing_beats_hosting_and_ready_colors_are_distinct():
    app = app_stub()
    app.config.model.active = "api_endpoint"
    app.host.is_running = True
    app.state.transition(AppState.PROCESSING)
    assert app._floating_state_for_current() == "processing"
    colors = FloatingWindow.COLORS
    assert len({colors["accent_ready"], colors["accent_listening"], colors["accent_processing"]}) == 3
    assert colors["accent_api_ready"] != colors["accent_listening"]


def test_text_delivery_wait_is_visible_without_blocking_new_recording():
    app = app_stub()
    app._remote_text_sending = True
    assert app._floating_state_for_current() == "processing"
    assert app.state.state == AppState.IDLE
    app._on_hotkey()
    app._floating_controller.set_state.assert_called_with("listening")


@pytest.mark.parametrize("x,y,w,h,area,expected", [
    (-100, -100, 420, 220, (0, 0, 1920, 1040), (0, 0)),
    (1900, 1060, 420, 220, (0, 0, 1920, 1040), (1500, 820)),
    (-2200, -900, 420, 220, (-1920, -1080, 0, 0), (-1920, -900)),
    (100, 100, 420, 220, (0, 0, 300, 200), (0, 0)),
    (-900, 20, 420, 220, (-1920, 0, 0, 1040), (-900, 20)),
])
def test_screen_clamp_is_safe_for_negative_monitors_and_small_work_areas(x, y, w, h, area, expected):
    assert clamp_window_position(x, y, w, h, area) == expected


def test_drag_uses_pointer_monitor_and_clamped_coordinates_not_unbounded_geometry():
    window = FloatingWindow(on_toggle=lambda: None)
    window._root = MagicMock()
    window._root.winfo_x.return_value = 1800
    window._root.winfo_y.return_value = 900
    window._drag_origin = (100, 100)
    window._screen_position = MagicMock(return_value=(1500, 820))
    window._move_to = MagicMock()
    event = SimpleNamespace(x_root=300, y_root=400)
    window._on_drag(event)
    window._screen_position.assert_called_once_with(2000, 1200, pointer=(300, 400))
    window._move_to.assert_called_once_with(1500, 820)


def test_scrollable_text_is_read_only_complete_and_respects_reader_position(monkeypatch):
    import src.floating_window as module

    for name in ("Tk", "Frame", "Label", "Canvas", "Text", "Scrollbar", "Menu"):
        monkeypatch.setattr(module.tk, name, MagicMock())
    widget = module.tk.Text.return_value
    widget.yview.return_value = (0.0, 1.0)
    window = FloatingWindow(on_toggle=lambda: None, on_copy_last=lambda: None)
    monkeypatch.setattr(window, "_register_drop_target", lambda: None)
    monkeypatch.setattr(window, "_keep_on_screen", lambda: None)
    window.build()
    assert module.tk.Text.call_args.kwargs["state"] == "disabled"
    assert module.tk.Text.call_args.kwargs["wrap"] == "word"
    module.tk.Scrollbar.return_value.configure.assert_called_with(command=widget.yview)
    module.tk.Scrollbar.return_value.pack.assert_not_called()
    text = "A long complete transcript. " * 1000
    window.set_text(text)
    widget.insert.assert_called_with("end-1c", text)
    widget.see.assert_called_with("end")
    widget.see.reset_mock()
    widget.yview.return_value = (0.2, 0.4)
    window.set_text(text + "new words")
    widget.yview_moveto.assert_called_with(0.2)
    widget.see.assert_not_called()
    widget.configure.assert_called_with(state="disabled")


def test_select_and_copy_passages_without_editing_the_transcript(monkeypatch):
    import pyperclip
    import src.floating_window as module

    widget = MagicMock()
    monkeypatch.setattr(module.tk, "Menu", MagicMock())
    FloatingWindow._enable_selection(widget)
    bindings = {call.args[0]: call.args[1] for call in widget.bind.call_args_list}
    widget.get.return_value = "only selected words"
    assert bindings["<Control-c>"]() == "break"
    assert pyperclip.paste() == "only selected words"
    bindings["<Control-a>"]()
    widget.tag_add.assert_called_once_with("sel", "1.0", "end-1c")


def test_incoming_text_does_not_destroy_a_selected_passage():
    window = FloatingWindow(on_toggle=lambda: None)
    widget = window._text_widget = MagicMock()
    widget.yview.return_value = (0.0, 1.0)
    window.set_text("selectable old words")
    widget.reset_mock()
    widget.tag_ranges.return_value = ("1.0", "1.10")
    window.set_text("selectable old words and new words")
    widget.delete.assert_not_called()  # append preserves selection indexes
    widget.reset_mock()
    window.set_text("different final transcription")
    widget.insert.assert_not_called()  # don't replace until selection cleared
    widget.tag_ranges.return_value = ()
    window.set_text(window._current_text)
    widget.delete.assert_called_once_with("1.0", "end")


def test_meter_monitor_is_single_worker_even_when_vad_is_not_loaded():
    app = app_stub()
    app.state.transition(AppState.RECORDING)
    app.vad.is_loaded = False
    app._vad_thread = None
    app._level_thread = None
    with patch("src.main.threading.Thread") as factory:
        factory.return_value.is_alive.return_value = True
        for _ in range(10):
            app._start_recording_monitors()
    factory.assert_called_once_with(target=app._level_monitor, daemon=True)
    factory.return_value.start.assert_called_once()


def test_meter_updates_in_batch_recording_and_resets_after_stop():
    app = app_stub()
    app.state.transition(AppState.RECORDING)
    app._running = True
    app.audio.current_level = 0.4
    with patch("src.main.print_level_meter"), patch("src.main.time.sleep", side_effect=lambda _: app.state.transition(AppState.IDLE)):
        app._level_monitor()
    app._floating_controller.set_level.assert_any_call(0.4)
    app._floating_controller.set_level.assert_called_with(0.0)


def test_quiet_speech_is_visible_and_meter_always_clears_to_zero():
    window = FloatingWindow(on_toggle=lambda: None)
    window._meter = MagicMock()
    window._draw_meter = MagicMock()
    window.set_level(0.001)
    window._draw_meter.assert_called_with(0.001)
    window.set_level(0.0)
    window._draw_meter.assert_called_with(0.0)


def test_history_uses_existing_store_without_changing_current_or_last_transcript():
    from datetime import datetime

    app = app_stub()
    app.history = MagicMock()
    app.history.get_recent.return_value = [
        SimpleNamespace(timestamp=datetime(2026, 10, 9), model="parakeet", text="older full text"),
        SimpleNamespace(timestamp=datetime(2026, 10, 9, 12), model="parakeet", text="newer full text"),
    ]
    app._last_transcription = "last completed"
    app._show_history_from_floating()
    text = app._floating_controller.show_history.call_args.args[0]
    assert text.index("newer full text") < text.index("older full text")
    assert app._last_transcription == "last completed"
    app._floating_controller.set_text.assert_not_called()


def test_queued_preview_cannot_overwrite_final_text_after_stop():
    window = MagicMock()
    controller = FloatingController(window)
    controller.set_text("stale preview", guard=lambda: False)
    controller.set_text("final transcript")
    controller._queue.get_nowait()()
    controller._queue.get_nowait()()
    window.set_text.assert_called_once_with("final transcript")
