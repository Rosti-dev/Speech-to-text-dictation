"""Floating close/startup is presentation-only, never a service shutdown."""

import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.floating_window import FloatingController, FloatingWindow
from src.main import Application
from src.state import AppState
from src.user_prefs import load_user_prefs, update_pref


def app_stub():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.host = MagicMock()
    app.host.is_running = True
    app.transcription = MagicMock()
    app.transcription.is_model_loaded = True
    app.hotkey = MagicMock()
    app.audio = MagicMock()
    app.audio.is_recording = True
    app.state = SimpleNamespace(state=AppState.IDLE)
    app._shutdown_event = threading.Event()
    app._running = True
    app.shutdown = MagicMock()
    app._dialog_queue = queue.Queue()
    app._floating_controller = None
    app._floating_visible = False
    app._last_transcription = "last result"
    app._floating_state_for_current = lambda: "ready"
    app._is_streaming_mode_enabled = lambda: False
    app._is_remote_client_output_host = lambda: False
    return app


@pytest.fixture
def fake_tk(monkeypatch):
    import src.floating_window as module

    for name in ("Tk", "Frame", "Label", "Canvas", "Text", "Scrollbar", "Menu"):
        monkeypatch.setattr(module.tk, name, MagicMock())
    monkeypatch.setattr(FloatingWindow, "_register_drop_target", lambda self: None)
    monkeypatch.setattr(FloatingWindow, "_keep_on_screen", lambda self: None)
    return module


@pytest.mark.parametrize("preview_fails", [False, True])
def test_native_close_and_x_only_hide_window_without_blocking_main_thread(preview_fails):
    app = app_stub()
    app.state.state = AppState.RECORDING
    app._batch_preview = MagicMock()
    if preview_fails:
        app._batch_preview.stop.side_effect = RuntimeError("preview stop failed")
    window = FloatingWindow(on_toggle=lambda: None, on_hide=app._hide_floating_window,
                            on_move=app._save_floating_position)
    root = window._root = MagicMock()
    root.winfo_x.return_value = -1000
    root.winfo_y.return_value = 80
    app._floating_controller = FloatingController(window)
    app._floating_visible = True
    update_pref(show_floating_window=True)

    window._handle_hide()

    # The window is withdrawn before any teardown: a failed destroy must
    # never leave a visible, unpumped window behind.
    root.withdraw.assert_called()
    root.destroy.assert_called_once()
    root.quit.assert_not_called()
    assert app._dialog_queue.empty()
    assert app._running and not app._shutdown_event.is_set()
    assert app.state.state == AppState.RECORDING and app.audio.is_recording
    assert app.host.is_running and app.transcription.is_model_loaded
    app.shutdown.assert_not_called()
    app.host.stop.assert_not_called()
    app.hotkey.unregister.assert_not_called()
    app.audio.stop.assert_not_called()
    app.transcription.begin_shutdown.assert_not_called()
    app.transcription.shutdown.assert_not_called()
    app.transcription.unload_model.assert_not_called()
    app._batch_preview.stop.assert_called_once()  # only optional display work stops
    assert not app._floating_visible
    assert not load_user_prefs().show_floating_window
    assert load_user_prefs().ui.floating_window_position == (-1000, 80)


def test_compact_window_routes_window_manager_close_to_hide(fake_tk):
    hide = MagicMock()
    window = FloatingWindow(on_toggle=lambda: None, on_hide=hide)
    window.build()
    root = fake_tk.tk.Tk.return_value
    root.geometry.assert_called_with("340x138")
    root.protocol.assert_called_once_with("WM_DELETE_WINDOW", window._handle_hide)
    root.protocol.call_args.args[1]()
    hide.assert_called_once()
    root.quit.assert_not_called()


def test_scrollbar_is_hidden_unless_text_overflows(fake_tk):
    window = FloatingWindow(on_toggle=lambda: None)
    window.build()
    scrollbar = fake_tk.tk.Scrollbar.return_value
    text = fake_tk.tk.Text.return_value
    scrollbar.pack.assert_not_called()
    callback = fake_tk.tk.Text.call_args.kwargs["yscrollcommand"]
    callback("0.0", "1.0")
    scrollbar.pack.assert_not_called()
    callback("0.0", "0.4")
    scrollbar.pack.assert_called_once_with(side="right", fill="y", before=text)
    callback("0.6", "1.0")
    assert scrollbar.pack.call_count == 1  # still overflow at the bottom
    callback("0.0", "1.0")
    scrollbar.pack_forget.assert_called_once()
    assert fake_tk.tk.Text.call_args.kwargs["wrap"] == "word"
    scrollbar.configure.assert_called_with(command=text.yview)


def test_saved_position_is_restored_and_clamped_before_move(fake_tk, monkeypatch):
    window = FloatingWindow(on_toggle=lambda: None, position=(-1800, 500))
    clamp = MagicMock(return_value=(-1400, 400))
    move = MagicMock()
    monkeypatch.setattr(window, "_screen_position", clamp)
    monkeypatch.setattr(window, "_move_to", move)
    window.build()
    clamp.assert_called_once_with(-1800, 500)
    move.assert_called_once_with(-1400, 400)


def test_drag_end_saves_position_once_not_every_motion():
    save = MagicMock()
    window = FloatingWindow(on_toggle=lambda: None, on_move=save)
    window._root = MagicMock()
    window._root.winfo_x.return_value = 500
    window._root.winfo_y.return_value = 120
    window._drag_origin = (20, 30)
    window._end_drag(None)
    save.assert_called_once_with(500, 120)
    assert window._drag_origin is None


def test_main_thread_dialog_executes_directly_but_background_call_is_queued():
    app = app_stub()
    action = MagicMock(return_value="result")
    assert app._run_dialog_on_main(action) == "result"
    assert app._dialog_queue.empty()
    action.reset_mock()
    result = []
    worker = threading.Thread(target=lambda: result.append(app._run_dialog_on_main(action)))
    worker.start()
    queued = app._dialog_queue.get(timeout=2)
    action.assert_not_called()
    queued()  # main thread executes the work, wakes only the background caller
    worker.join(timeout=2)
    assert result == ["result"]
    action.assert_called_once()


def test_startup_really_creates_saved_window_and_passes_position(monkeypatch):
    import src.main as module

    update_pref(show_floating_window=True, floating_window_position=(-1000, 80))
    app = app_stub()
    window = MagicMock()
    factory = MagicMock(return_value=window)
    controller = MagicMock()
    monkeypatch.setattr(module, "FloatingWindow", factory)
    monkeypatch.setattr(module, "FloatingController", MagicMock(return_value=controller))
    app._restore_floating_window()
    controller.show.assert_called_once()
    assert factory.call_args.kwargs["position"] == (-1000, 80)
    assert app._floating_visible and app._dialog_queue.empty()
    assert load_user_prefs().show_floating_window


def test_full_app_quit_keeps_floating_enabled_for_next_start(monkeypatch):
    from src import api_server

    app = app_stub()
    app.audio.is_recording = False
    app._floating_visible = True
    app._floating_controller = MagicMock()
    app._outbox_wake = threading.Event()
    app._load_state_lock = threading.Lock()
    app._pending_streaming_start = False
    app._pending_streaming_thread = None
    app._streaming_stop_event = threading.Event()
    app._streaming_thread = None
    app._streaming_finalize_thread = None
    app._vad_thread = None
    app._level_thread = None
    monkeypatch.setattr(api_server, "shutdown_asr_jobs", MagicMock())
    update_pref(show_floating_window=True, floating_window_position=(600, 100))
    Application.shutdown(app)  # explicit application Quit, not floating X
    assert not app._running
    assert load_user_prefs().show_floating_window
    assert load_user_prefs().ui.floating_window_position == (600, 100)


def test_failed_build_does_not_claim_visible_or_enable_next_start(monkeypatch):
    import src.main as module

    update_pref(show_floating_window=False)
    app = app_stub()
    monkeypatch.setattr(module, "FloatingWindow", MagicMock())
    controller = MagicMock()
    controller.show.side_effect = RuntimeError("Tk construction failed")
    monkeypatch.setattr(module, "FloatingController", MagicMock(return_value=controller))
    app._open_floating_window()
    assert not app._floating_visible and app._floating_controller is None
    assert not load_user_prefs().show_floating_window
    controller.destroy_on_main.assert_called_once()
    assert app._running


def test_optional_preview_start_failure_does_not_close_window(monkeypatch):
    import src.main as module

    app = app_stub()
    app.state.state = AppState.RECORDING
    app._start_batch_preview = MagicMock(side_effect=RuntimeError("preview unavailable"))
    controller = MagicMock()
    monkeypatch.setattr(module, "FloatingWindow", MagicMock())
    monkeypatch.setattr(module, "FloatingController", MagicMock(return_value=controller))
    app._open_floating_window()
    assert app._floating_visible and load_user_prefs().show_floating_window
    controller.destroy_on_main.assert_not_called()
    app.shutdown.assert_not_called()


def test_settings_floating_checkbox_applies_to_running_window(monkeypatch):
    import src.main as module
    import src.settings_dialog as settings

    app = app_stub()
    controller = MagicMock()
    monkeypatch.setattr(module, "FloatingWindow", MagicMock())
    monkeypatch.setattr(module, "FloatingController", MagicMock(return_value=controller))
    factory = MagicMock()
    monkeypatch.setattr(settings, "SettingsDialog", factory)
    monkeypatch.setattr(settings, "build_default_sections", lambda: [])
    app._show_settings_dialog_impl()
    apply = factory.call_args.kwargs["on_apply"]
    update_pref(show_floating_window=True)
    apply({})
    assert app._floating_visible
    update_pref(show_floating_window=False)
    apply({})
    assert not app._floating_visible
    controller.destroy_on_main.assert_called_once()
    assert app._running


def test_hotkey_dialog_variables_use_own_tk_interpreter(monkeypatch, tmp_path):
    import tkinter as tk
    from tkinter import ttk

    import src.main as main_module

    # Isolate persisted hotkey files so the row count comes from config only.
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    app = app_stub()
    app.config = SimpleNamespace(hotkey=SimpleNamespace(
        combo="ctrl+shift+y", combo2="alt_gr", combo3="ctrl+<", ptt_combo=None,
    ))
    root = MagicMock()
    monkeypatch.setattr(tk, "Tk", MagicMock(return_value=root))
    variables = MagicMock()
    monkeypatch.setattr(tk, "StringVar", variables)
    for widget in ("Frame", "Label", "Button"):
        monkeypatch.setattr(ttk, widget, MagicMock())
    app._show_hotkeys_dialog_impl()
    # Dynamic rows: 3 toggle rows from config + 1 PTT row + status + error.
    assert len(variables.call_args_list) == 6
    assert all(call.kwargs["master"] is root for call in variables.call_args_list)
    assert app.hotkey.mock_calls == []

def test_a_failed_teardown_still_leaves_the_window_invisible():
    """A ghost window (destroy failed, no pump) was the reported freeze."""
    window = FloatingWindow(on_toggle=lambda: None)
    root = window._root = MagicMock()
    root.winfo_x.return_value = 10
    root.winfo_y.return_value = 20
    root.destroy.side_effect = RuntimeError("tk teardown exploded")

    window._handle_hide()

    root.withdraw.assert_called()   # invisible first
    root.destroy.assert_called_once()
    assert window._root is None     # never points at a half-dead interpreter


def test_a_hide_callback_that_does_nothing_is_finished_by_the_window():
    hide = MagicMock()              # leaves the window alive on purpose
    window = FloatingWindow(on_toggle=lambda: None, on_hide=hide)
    root = window._root = MagicMock()
    root.winfo_x.return_value = 1
    root.winfo_y.return_value = 2

    window._handle_hide()

    hide.assert_called_once()
    root.withdraw.assert_called()
    root.destroy.assert_called_once()
    assert window._root is None


def test_a_hide_callback_that_raises_still_destroys_the_window():
    window = FloatingWindow(
        on_toggle=lambda: None, on_hide=MagicMock(side_effect=RuntimeError("boom"))
    )
    root = window._root = MagicMock()
    root.winfo_x.return_value = 1
    root.winfo_y.return_value = 2

    window._handle_hide()

    root.withdraw.assert_called()
    root.destroy.assert_called_once()
    assert window._root is None


def test_hide_still_tears_down_a_controller_after_the_flag_flipped():
    """A second X during a queued close must not strand the window."""
    app = app_stub()
    window = FloatingWindow(on_toggle=lambda: None)
    root = window._root = MagicMock()
    root.winfo_x.return_value = 1
    root.winfo_y.return_value = 2
    app._floating_controller = FloatingController(window)
    app._floating_visible = False   # already flipped, controller still alive

    app._hide_floating_window()

    root.withdraw.assert_called()
    root.destroy.assert_called_once()
    assert app._floating_controller is None


def test_destroy_on_main_cancels_the_pump_callback():
    window = FloatingWindow(on_toggle=lambda: None)
    root = window._root = MagicMock()
    controller = FloatingController(window)
    controller._pump_after_id = "after#1"

    controller.destroy_on_main()

    root.after_cancel.assert_called_once_with("after#1")
    assert controller._closed
    root.destroy.assert_called_once()


def test_dialog_cyclic_garbage_finalized_on_main_thread():
    import gc

    app = app_stub()
    main_ident = threading.get_ident()

    def _drop_cycle(recorded):
        class _Cycle:
            def __init__(self):
                self.self_ref = self

            def __del__(self):
                recorded.append(threading.get_ident())

        _Cycle()
        return "done"

    direct: list[int] = []
    queued: list[int] = []

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        # Direct main-thread branch.
        assert app._run_dialog_on_main(_drop_cycle, direct) == "done"
        assert direct == [main_ident]

        # Queued branch: background caller waits, main thread runs wrapper.
        results: list[object] = []
        worker = threading.Thread(
            target=lambda: results.append(
                app._run_dialog_on_main(_drop_cycle, queued)
            )
        )
        worker.start()
        wrapper = app._dialog_queue.get(timeout=2)
        wrapper()  # executes on the main thread
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert results == ["done"]
        assert queued == [main_ident]
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


def test_hf_token_dialog_routes_through_main_thread(monkeypatch):
    import src.main as module

    app = app_stub()
    prompt = MagicMock(return_value=True)
    monkeypatch.setattr(module, "prompt_and_save_token", prompt)
    routed = MagicMock(return_value=None)
    app._run_dialog_on_main = routed

    app._show_hf_token_dialog()

    routed.assert_called_once()
    assert routed.call_args.args[0] == app._show_hf_token_dialog_impl
    prompt.assert_not_called()
    app.tray.update_menu.assert_not_called()

    assert app._show_hf_token_dialog_impl() is True
    prompt.assert_called_once()
    app.tray.update_menu.assert_not_called()

    # When the routed dialog saves a token, the tray refreshes.
    prompt.reset_mock()
    app.tray.update_menu.reset_mock()
    routed.reset_mock()
    routed.side_effect = lambda fn: fn()
    app._show_hf_token_dialog()
    prompt.assert_called_once()
    app.tray.update_menu.assert_called_once()
