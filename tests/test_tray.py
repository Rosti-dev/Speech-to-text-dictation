"""System tray lifecycle tests."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.output.history import HistoryManager
from src.state import AppState
from src.tray.tray import SystemTray


def test_stop_is_idempotent_and_skips_joining_current_thread():
    tray = SystemTray.__new__(SystemTray)
    tray._streaming_timer = MagicMock(spec=threading.Timer)
    tray._streaming_timer.is_alive.return_value = False
    tray._icon = MagicMock()
    tray._thread = MagicMock()
    tray._thread.is_alive.return_value = False

    icon = tray._icon
    thread = tray._thread

    tray.stop()
    tray.stop()

    icon.stop.assert_called_once_with()
    thread.join.assert_not_called()
    assert tray._icon is None
    assert tray._thread is None


def test_stop_cancels_streaming_timer_without_self_join():
    tray = SystemTray.__new__(SystemTray)
    timer = threading.Timer(60, lambda: None)
    tray._streaming_timer = timer
    tray._icon = None
    tray._thread = None

    tray.stop()

    assert not timer.is_alive()
    assert tray._streaming_timer is None


def test_error_highlight_marks_tray_red_and_recovers(monkeypatch):
    """An ERROR log record flips the tray to red; 10s later it clear back."""
    from src.main import Application, _ERROR_HIGHLIGHT_SECONDS

    # Compress the highlight window so the test does not really wait 10s.
    # It must still be wide enough to survive a loaded machine: with a
    # 50 ms window the "still inside the window" assertion turned into a
    # coin flip whenever the suite ran next to the live app.
    monkeypatch.setattr("src.main._ERROR_HIGHLIGHT_SECONDS", 0.5)

    app = Application.__new__(Application)
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=AppState.IDLE)
    app.config = SimpleNamespace(model=SimpleNamespace(active="moonshine"))
    app._model_is_loaded = True
    app._model_is_loading = False
    app._client_is_connecting = False
    app.host = MagicMock(); app.host.is_running = False
    app._floating_controller = None
    app._update_floating_state = MagicMock()
    app.logger = MagicMock()
    app._last_error_time = 0.0
    app._error_lock = threading.Lock()
    app._error_recovery_timer = None

    # Bumping the error time and flipping the icon should immediately
    # turn the tray red, and _update_tray_state should refuse to clobber
    # it while the window is still open.
    app._mark_tray_error()
    assert app.tray.set_state.call_args.args == ("error",)
    app.tray.set_state.reset_mock()
    # Inside the window, the regular state update should be a no-op
    # so the red icon stays visible.
    app._update_tray_state()
    app.tray.set_state.assert_not_called()

    # After the (compressed) window elapses, the recovery timer
    # restores the actual app state -- here idle model-is-loaded, so
    # we expect "ready".
    time.sleep(0.55)
    # Trigger the recovery path explicitly to make the test robust.
    app._clear_tray_error_if_stale()
    app.tray.set_state.assert_called_with("ready")


def test_error_highlight_extends_window_on_repeated_errors(monkeypatch):
    """A second ERROR before the first window elapses extends the red pulse."""
    from src.main import Application

    monkeypatch.setattr("src.main._ERROR_HIGHLIGHT_SECONDS", 10.0)

    app = Application.__new__(Application)
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=AppState.IDLE)
    app.config = SimpleNamespace(model=SimpleNamespace(active="moonshine"))
    app._model_is_loaded = True
    app._model_is_loading = False
    app._client_is_connecting = False
    app._floating_controller = None
    app._update_floating_state = MagicMock()
    app.host = MagicMock(); app.host.is_running = False
    app.logger = MagicMock()
    app._last_error_time = 0.0
    app._error_lock = threading.Lock()
    app._error_recovery_timer = None

    first = app._mark_tray_error
    first()
    first_timer = app._error_recovery_timer
    assert first_timer is not None
    # A second error cancels the first timer and starts a fresh one.
    app._mark_tray_error()
    second_timer = app._error_recovery_timer
    assert second_timer is not None and second_timer is not first_timer
    # Clean up the pending timer so it doesn't fire after the test ends.
    second_timer.cancel()


def test_is_in_error_window_false_without_any_error():
    """A fresh Application (tests using __new__) is never in the error window."""
    from src.main import Application

    app = Application.__new__(Application)
    # _last_error_time is missing entirely -- getattr default keeps us safe.
    assert app._is_in_error_window() is False


def _make_minimal_tray(*, is_paired, on_disconnect=None):
    """Bare-bones SystemTray that can call _build_host_connection_menu_item."""
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._on_pair_with_host = MagicMock()
    tray._on_disconnect_from_host = on_disconnect
    tray._is_paired_with_host = lambda: is_paired
    tray._menu_disconnect_from_host = MagicMock()
    return tray


def test_paired_host_menu_shows_disconnect_label():
    """When is_paired_with_host returns True, the tray exposes Disconnect."""
    tray = _make_minimal_tray(is_paired=True, on_disconnect=MagicMock())
    item = tray._build_host_connection_menu_item()
    assert str(item.text) == "Disconnect from Host"


def test_unpaired_menu_shows_connect_label():
    """When is_paired_with_host returns False, the tray exposes Connect."""
    tray = _make_minimal_tray(is_paired=False)
    item = tray._build_host_connection_menu_item()
    assert str(item.text) == "Connect to Host..."


def test_paired_host_falls_back_to_connect_when_no_disconnect_callback():
    """Without on_disconnect_from_host we show Connect even if paired."""
    tray = _make_minimal_tray(is_paired=True, on_disconnect=None)
    item = tray._build_host_connection_menu_item()
    assert str(item.text) == "Connect to Host..."


# ---------------------------------------------------------------------
# Loading-state overrides the red error window
# ---------------------------------------------------------------------


def _app_with_tray_for_state_tests(model_loading=False, host_loading=False, model="api_endpoint"):
    """Build a minimal Application shim for _update_tray_state tests."""
    from src.main import Application

    app = Application.__new__(Application)
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=AppState.IDLE)
    app.config = SimpleNamespace(
        model=SimpleNamespace(active=model),
        audio=SimpleNamespace(sample_rate=16000),
    )
    app._model_is_loaded = False
    app._model_is_loading = model_loading
    app._client_is_connecting = False
    app._client_host_loading = host_loading
    app._floating_controller = None
    app._update_floating_state = MagicMock()
    app.host = MagicMock(); app.host.is_running = False
    app.logger = MagicMock()
    app._last_error_time = 0.0
    app._error_lock = threading.Lock()
    app._error_recovery_timer = None
    return app


def test_loading_state_wins_over_recent_error():
    """A recent ERROR log must NOT hide the amber loading state."""
    app = _app_with_tray_for_state_tests(model_loading=True, model="parakeet")
    # Pretend a recent error fired within the last second.
    app._last_error_time = time.time()
    app._update_tray_state()
    app.tray.set_state.assert_called_with("loading_error")


def test_loading_state_amber_when_no_recent_error():
    """No recent error -> solid amber loading indicator."""
    app = _app_with_tray_for_state_tests(model_loading=True, model="parakeet")
    app._last_error_time = 0.0
    app._update_tray_state()
    app.tray.set_state.assert_called_with("loading")


def test_api_endpoint_probing_shows_connecting_not_amber():
    """Client in api_endpoint mode whose host is unreachable must show
    the calm light-blue ``client_connecting`` pulse while the adapter
    probes /health — NOT the amber ``loading`` state, which would
    misleadingly imply this client is loading a local model. The user's
    request: "host is not available at the time -> just say that and
    keep trying to connect". The error tooltip carries the probe
    failure reason."""
    app = _app_with_tray_for_state_tests(
        model_loading=True, host_loading=False, model="api_endpoint"
    )
    app._last_error_time = 0.0
    app._update_tray_state()
    app.tray.set_state.assert_called_with(
        "client_connecting", error=None
    )


def test_api_endpoint_probing_keeps_gray_host_loading():
    """Client probing a host that previously confirmed its model is
    still loading must keep the static gray ``host_loading`` state
    (not flash back to amber or blue) while the next probe runs."""
    app = _app_with_tray_for_state_tests(
        model_loading=True, host_loading=True, model="api_endpoint"
    )
    app._last_error_time = 0.0
    app._update_tray_state()
    app.tray.set_state.assert_called_with("host_loading")


def test_api_endpoint_probing_with_recent_error_pulses():
    """api_endpoint probing + a recent ERROR still shows the amber↔red
    pulse so real failures are never hidden."""
    app = _app_with_tray_for_state_tests(
        model_loading=True, host_loading=False, model="api_endpoint"
    )
    app._last_error_time = time.time()
    app._update_tray_state()
    app.tray.set_state.assert_called_with("loading_error")


def test_host_loading_state_shows_gray_for_client():
    """Client in api_endpoint mode + host's model still loading
    must show static gray ``host_loading`` (NOT amber ``loading``,
    which would imply the *client* is loading a local model, and NOT
    light-blue ``client_connecting``, which is reserved for the
    host-unreachable case).  The user's request was: "show better if
    a model is not loaded yet on the host. maybe gray icon?"."""
    app = _app_with_tray_for_state_tests(
        model_loading=False, host_loading=True
    )
    app._update_tray_state()
    app.tray.set_state.assert_called_with("host_loading")


def test_host_loading_with_recent_error_pulses():
    """Host-loading + recent error: still the amber↔red pulse, not
    solid red, so the user can tell the load is progressing."""
    app = _app_with_tray_for_state_tests(
        model_loading=False, host_loading=True
    )
    app._last_error_time = time.time()
    app._update_tray_state()
    app.tray.set_state.assert_called_with("loading_error")


def test_loading_state_does_not_stomp_floating_window_call():
    """The early-return paths for loading must still call
    _update_floating_state so the floating window mirror stays in sync."""
    app = _app_with_tray_for_state_tests(model_loading=True)
    app._update_tray_state()
    app._update_floating_state.assert_called_once()


# ---------------------------------------------------------------------
# Copy History (full transcription history, not just the last chunk)
# ---------------------------------------------------------------------


def _make_history_tray(tmp_path, texts):
    """Build a SystemTray with a real HistoryManager persisted to tmp."""
    history = HistoryManager(max_entries=50, persist_path=tmp_path / "history.json")
    for text in texts:
        history.add(text, model="parakeet")
    tray = SystemTray(
        history=history,
        model_name="parakeet",
        model_labels={"parakeet": "Parakeet v3", "moonshine": "Moonshine"},
    )
    tray._last_text = ""
    return tray


def test_copy_last_copies_only_latest_entry(monkeypatch, tmp_path):
    """Copy Last must copy just the latest transcript, not everything."""
    tray = _make_history_tray(
        tmp_path,
        [
            "first dictation sentence",
            "second dictation sentence",
            "third dictation sentence",
        ],
    )
    copied = {}

    def fake_copy(text):
        copied["text"] = text

    monkeypatch.setattr("pyperclip.copy", fake_copy)

    tray._copy_last(None, None)

    assert copied["text"] == "third dictation sentence"


def test_copy_history_all_copies_full_history(monkeypatch, tmp_path):
    """Copy History concatenates every history entry."""
    tray = _make_history_tray(
        tmp_path,
        [
            "first dictation sentence",
            "second dictation sentence",
            "third dictation sentence",
        ],
    )
    copied = {}

    def fake_copy(text):
        copied["text"] = text

    monkeypatch.setattr("pyperclip.copy", fake_copy)

    tray._copy_history_all(None, None)

    assert copied["text"] == (
        "first dictation sentence\n\n"
        "second dictation sentence\n\n"
        "third dictation sentence"
    )


def test_copy_last_ignores_empty_entries(monkeypatch, tmp_path):
    """A single real entry copies verbatim."""
    tray = _make_history_tray(tmp_path, ["only real text"])
    copied = {}

    def fake_copy(text):
        copied["text"] = text

    monkeypatch.setattr("pyperclip.copy", fake_copy)

    tray._copy_last(None, None)

    assert copied["text"] == "only real text"


def test_copy_last_falls_back_to_last_text_when_history_empty(monkeypatch, tmp_path):
    """With no history entries yet, fall back to the last raw text."""
    tray = _make_history_tray(tmp_path, [])
    tray._last_text = "recent chunk not yet in history"
    copied = {}

    def fake_copy(text):
        copied["text"] = text

    monkeypatch.setattr("pyperclip.copy", fake_copy)

    tray._copy_last(None, None)

    assert copied["text"] == "recent chunk not yet in history"


def test_copy_history_menu_item_shows_entry_count(tmp_path):
    """The Copy History menu item must expose the history entry count."""
    tray = _make_history_tray(
        tmp_path,
        ["entry one", "entry two", "entry three"],
    )
    tray._last_text = ""

    items = tray._build_menu()
    copy_item = None
    queue = list(getattr(items, "items", []) or [])
    while queue:
        item = queue.pop(0)
        if getattr(item, "text", "").startswith("Copy History"):
            copy_item = item
            break
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])

    assert copy_item is not None, "Copy History menu item not found"
    assert "(3)" in copy_item.text


def test_menu_shows_copy_last_and_copy_history_items(tmp_path):
    """The menu must offer the latest transcript AND the full dump."""
    tray = _make_history_tray(tmp_path, ["entry one", "entry two"])
    tray._last_text = ""

    texts = []
    queue = list(getattr(tray._build_menu(), "items", []) or [])
    while queue:
        item = queue.pop(0)
        texts.append(getattr(item, "text", ""))
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])

    assert any(t.startswith("Copy Last") for t in texts), texts
    assert any(t.startswith("Copy History (2)") for t in texts), texts


# ---------------------------------------------------------------------
# Loading-state visuals: host_loading breathes, loading has contrast
# ---------------------------------------------------------------------


def test_host_loading_registers_slow_pulse():
    """host_loading must pulse (slowly) instead of sitting static gray
    like idle -- previously the two were indistinguishable."""
    from src.tray.tray import (
        HOST_LOADING_PULSE,
        HOST_LOADING_TICK_SECONDS,
        STATE_COLORS,
        STATE_PULSE,
        STATE_PULSE_TICK_SECONDS,
    )

    assert STATE_PULSE["host_loading"] == HOST_LOADING_PULSE
    assert len(HOST_LOADING_PULSE) == 2
    assert HOST_LOADING_PULSE[0] != HOST_LOADING_PULSE[1]
    assert HOST_LOADING_PULSE[0] == STATE_COLORS["host_loading"]
    assert STATE_PULSE_TICK_SECONDS["host_loading"] == HOST_LOADING_TICK_SECONDS
    assert HOST_LOADING_TICK_SECONDS > 0.5


def test_loading_pulse_has_visible_contrast():
    """loading amber must breathe against a clearly darker shade."""
    from src.tray.tray import LOADING_PULSE

    assert LOADING_PULSE == ["#F59E0B", "#EA580C"]
    assert LOADING_PULSE[0] != LOADING_PULSE[1]


def test_client_disconnected_tooltip_shows_error():
    """The red disconnected icon must say WHY on hover."""
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._icon = MagicMock()
    tray._state_error = None
    tray._set_state_locked("client_disconnected", error="Connection refused")
    title = tray._icon.title
    assert "Host unreachable - retrying" in title
    assert "Connection refused" in title


def _menu_texts(items):
    texts = []
    queue = list(getattr(items, "items", []) or [])
    while queue:
        item = queue.pop(0)
        texts.append(getattr(item, "text", ""))
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])
    return texts


def _bare_menu_tray(**overrides):
    """SystemTray with just enough state for _build_menu; all optional
    callbacks default to None so their sections are skipped."""
    from src.tray.tray import SystemTray

    class _EmptyHistory:
        def get_recent(self, _n):
            return []

        def __len__(self):
            return 0

    tray = SystemTray.__new__(SystemTray)
    tray._state = "idle"
    tray._history = _EmptyHistory()
    tray._streaming_history = None
    tray._mics = []
    tray._current_mic_id = -1
    tray._streaming_mode = False
    tray._model_name = "parakeet"
    tray._model_labels = {}
    tray._last_text = ""
    tray._cohere_languages = {}
    for name in (
        "_on_start_recording", "_on_stop_recording", "_on_toggle_recording",
        "_on_select_mic", "_on_select_model", "_on_quit",
        "_on_select_cohere_lang", "_get_cohere_lang",
        "_on_set_hf_token", "_has_hf_token", "_on_hotkey",
        "_on_set_ptt_hotkey", "_get_ptt_hotkey",
        "_on_toggle_streaming", "_can_toggle_streaming",
        "_on_toggle_api_hosting", "_is_api_hosting_enabled",
        "_get_api_endpoint", "_on_set_api_endpoint",
        "_get_api_endpoint_target", "_on_pair_new_device",
        "_on_pair_with_host", "_is_paired_with_host",
        "_on_disconnect_from_host", "_on_toggle_remote_client_output",
        "_remote_client_output_host_enabled_callback",
        "_get_api_host_bind_options", "_get_api_host_bind",
        "_on_select_api_host_bind", "_on_open_settings",
        "_get_autoupdate_enabled", "_on_toggle_autoupdate",
        "_get_autoupdate_last_check", "_get_autoupdate_last_update",
        "_on_check_for_updates_now", "_get_show_level_meter",
        "_on_toggle_level_meter", "_on_reset_preferences",
        "_on_show_floating", "_is_floating_visible",
        "_on_transcribe_file",
        "_on_resend_pending", "_get_pending_count",
        "_on_restart_to_update", "_get_restart_update_label",
        "_menu_copy_api_endpoint",
    ):
        setattr(tray, name, None)
    tray.__dict__.update(overrides)
    return tray


def test_ptt_menu_item_shows_current_combo():
    tray = _bare_menu_tray(
        _on_set_ptt_hotkey=MagicMock(),
        _get_ptt_hotkey=lambda: "f9",
    )
    texts = _menu_texts(tray._build_menu())
    assert "Set Push-to-Talk Hotkey (f9)..." in texts


def test_ptt_menu_item_shows_off_when_unset():
    tray = _bare_menu_tray(
        _on_set_ptt_hotkey=MagicMock(),
        _get_ptt_hotkey=lambda: "",
    )
    texts = _menu_texts(tray._build_menu())
    assert "Set Push-to-Talk Hotkey (off)..." in texts


def test_ptt_menu_item_hidden_without_callback():
    tray = _bare_menu_tray(_on_set_ptt_hotkey=None)
    texts = _menu_texts(tray._build_menu())
    assert not [t for t in texts if "Push-to-Talk" in t]


# ---------------------------------------------------------------------
# Offline outbox: "Resend pending dictation (N)" menu entry
# ---------------------------------------------------------------------


def test_pending_dictation_menu_item_present_with_callback():
    tray = _bare_menu_tray(
        _on_resend_pending=MagicMock(),
        _get_pending_count=lambda: 2,
    )
    texts = _menu_texts(tray._build_menu())
    assert "Resend pending dictation (2)" in texts


def test_pending_dictation_menu_item_hidden_without_callback():
    tray = _bare_menu_tray(_get_pending_count=lambda: 2)
    texts = _menu_texts(tray._build_menu())
    assert not [t for t in texts if "pending dictation" in t]


def test_pending_dictation_menu_item_hidden_when_empty():
    tray = _bare_menu_tray(
        _on_resend_pending=MagicMock(),
        _get_pending_count=lambda: 0,
    )
    texts = _menu_texts(tray._build_menu())
    assert not [t for t in texts if "pending dictation" in t]


def test_pending_dictation_count_survives_broken_callback():
    def _boom():
        raise RuntimeError("count failed")

    tray = _bare_menu_tray(
        _on_resend_pending=MagicMock(),
        _get_pending_count=_boom,
    )
    texts = _menu_texts(tray._build_menu())  # must not raise
    assert not [t for t in texts if "pending dictation" in t]


# ---------------------------------------------------------------------
# Silent self-update: "Restart to apply update (<sha>)" menu entry
# ---------------------------------------------------------------------


def test_restart_update_menu_item_present_with_label():
    tray = _bare_menu_tray(
        _on_restart_to_update=MagicMock(),
        _get_restart_update_label=lambda: "abc1234",
    )
    texts = _menu_texts(tray._build_menu())
    assert "Restart to apply update (abc1234)" in texts


def test_restart_update_menu_item_hidden_without_label():
    tray = _bare_menu_tray(
        _on_restart_to_update=MagicMock(),
        _get_restart_update_label=lambda: None,
    )
    texts = _menu_texts(tray._build_menu())
    assert not [t for t in texts if "Restart to apply update" in t]


def test_restart_update_menu_item_hidden_without_callback():
    tray = _bare_menu_tray(_get_restart_update_label=lambda: "abc1234")
    texts = _menu_texts(tray._build_menu())
    assert not [t for t in texts if "Restart to apply update" in t]


def test_restart_update_label_survives_broken_callback():
    def _boom():
        raise RuntimeError("label failed")

    tray = _bare_menu_tray(
        _on_restart_to_update=MagicMock(),
        _get_restart_update_label=_boom,
    )
    texts = _menu_texts(tray._build_menu())  # must not raise
    assert not [t for t in texts if "Restart to apply update" in t]


# ---------------------------------------------------------------------
# Voice-meter overlay: bucketed, recording-only, repaint-on-change
# ---------------------------------------------------------------------


def _meter_tray(state="listening"):
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._state = state
    tray._icon = MagicMock()
    tray._meter_bucket = None
    return tray


def test_meter_repaints_only_on_bucket_change():
    tray = _meter_tray("listening")
    tray.set_meter_level(0.1)
    first_writes = tray._icon.icon
    tray.set_meter_level(0.12)  # same bucket: no repaint
    assert tray._icon.icon is first_writes
    tray.set_meter_level(0.9)  # new bucket: repaint
    assert tray._icon.icon is not first_writes


def test_meter_ignored_outside_recording_states():
    tray = _meter_tray("idle")
    tray.set_meter_level(0.9)
    assert tray._meter_bucket is None
    tray._icon.icon = MagicMock()
    tray.set_meter_level(0.9)
    tray._icon.icon.assert_not_called()


def test_meter_invalid_input_ignored():
    tray = _meter_tray("listening")
    tray.set_meter_level(None)
    tray.set_meter_level("loud")
    assert tray._meter_bucket is None


def test_meter_cleared_on_state_change():
    from src.tray.tray import SystemTray

    tray = _meter_tray("listening")
    tray.set_meter_level(0.9)
    assert tray._meter_bucket == 4
    tray._state_error = None
    tray._streaming_mode = False
    tray._mics = []
    tray._history = MagicMock()
    tray._history.get_recent = MagicMock(return_value=[])
    tray._history.__len__ = MagicMock(return_value=0)
    tray.set_state("idle")
    assert tray._meter_bucket is None


def test_transcribe_file_menu_item_present_with_callback():
    tray = _bare_menu_tray(_on_transcribe_file=MagicMock())
    texts = _menu_texts(tray._build_menu())
    assert "Transcribe audio file..." in texts


def test_transcribe_file_menu_item_hidden_without_callback():
    tray = _bare_menu_tray(_on_transcribe_file=None)
    texts = _menu_texts(tray._build_menu())
    assert "Transcribe audio file..." not in texts


def _file_dialog_app():
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._transcribe_dropped_file = MagicMock()
    return app


def test_transcribe_file_dialog_forwards_selection():
    import tkinter as tk

    app = _file_dialog_app()
    with patch.object(tk, "Tk") as tk_cls, patch(
        "tkinter.filedialog.askopenfilename", return_value="C:/a.wav"
    ) as ask:
        app._show_transcribe_file_dialog_impl()
    ask.assert_called_once()
    app._transcribe_dropped_file.assert_called_once_with("C:/a.wav")
    tk_cls.return_value.destroy.assert_called()


def test_transcribe_file_dialog_cancel_does_nothing():
    import tkinter as tk

    app = _file_dialog_app()
    with patch.object(tk, "Tk") as tk_cls, patch(
        "tkinter.filedialog.askopenfilename", return_value=""
    ):
        app._show_transcribe_file_dialog_impl()
    app._transcribe_dropped_file.assert_not_called()
    tk_cls.return_value.destroy.assert_called()


# ---------------------------------------------------------------------
# HistoryManager.add return value + update_last (host session combining)
# ---------------------------------------------------------------------


def _tmp_history(tmp_path):
    return HistoryManager(
        max_entries=50, persist_path=tmp_path / "history.json"
    )


def test_history_add_returns_entry(tmp_path):
    history = _tmp_history(tmp_path)
    entry = history.add("hello world", model="parakeet")
    assert entry is not None
    assert entry.text == "hello world"
    assert history.add("   ", model="parakeet") is None


def test_history_update_last_replaces_newest(tmp_path):
    history = _tmp_history(tmp_path)
    entry = history.add("hello", model="parakeet")
    assert history.update_last(entry, "hello world") is True
    recent = history.get_recent(10)
    assert len(recent) == 1
    assert recent[0].text == "hello world"


def test_history_update_last_declines_when_superseded(tmp_path):
    history = _tmp_history(tmp_path)
    entry = history.add("hello", model="parakeet")
    history.add("someone else", model="parakeet")
    assert history.update_last(entry, "hello world") is False
    assert [e.text for e in history.get_recent(10)] == [
        "hello",
        "someone else",
    ]

def test_floating_menu_item_checkmark_is_dynamic_not_baked_into_the_label():
    """The label must not carry a stale "✓ " prefix.

    pystray renders the checkmark from ``checked`` every time the menu is
    shown.  A prefixed label stayed checked after the island was closed
    from its own X button, so the menu claimed it was still enabled.
    """
    visible = {"on": True}
    tray = _bare_menu_tray(
        _on_show_floating=MagicMock(),
        _is_floating_visible=lambda: visible["on"],
    )

    def find(tray_menu):
        queue = list(getattr(tray_menu, "items", []) or [])
        while queue:
            item = queue.pop(0)
            text = item.text if isinstance(item.text, str) else str(item.text)
            if "Floating control window" in text:
                return item, text
            sub = getattr(item, "submenu", None)
            if sub is not None:
                queue.extend(getattr(sub, "items", []) or [])
        return None, None

    item, text = find(tray._build_menu())
    assert item is not None
    assert text == "Floating control window"          # no baked checkmark
    assert item.checked is True
    visible["on"] = False
    assert item.checked is False                       # evaluated live
