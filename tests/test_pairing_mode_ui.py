"""Tests for the host-side modeless pairing-mode UI integration.

Covers:
* Pure formatting/helper functions (no Tk display required).
* Tray "Pairing Mode" submenu labels, checks and callbacks.
* Application-level pump/policy wiring with fake window/popup controllers
  (Application.__new__ stubs, monkeypatched ``src.pairing_ui`` helpers).
* Controller close/deny semantics exercised without constructing real Tk
  roots (MagicMock roots).
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.main as main_module
from src import pairing_ui
from src.main import Application
from src.output.history import HistoryManager
from src.pairing_mode_ui import (
    PairingModeWindow,
    PairingRequestPopup,
    format_pairing_countdown,
    mode_status_text,
    preset_for_ttl,
    request_role_phrase,
    request_role_text,
    request_row_signature,
    request_state_text,
)
from src.tray.tray import SystemTray


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _status(
    *,
    enabled: bool = False,
    expires_in=None,
    indefinite: bool = False,
    allow_owner: bool = False,
    preset=None,
):
    return {
        "enabled": enabled,
        "expires_at": None,
        "expires_in": expires_in,
        "indefinite": indefinite,
        "pending_requests": 0,
        "allow_owner": allow_owner,
        "preset": preset,
    }


@pytest.fixture
def fake_pairing(monkeypatch):
    state = {
        "enabled": False,
        "expires_in": 0,
        "indefinite": False,
        "allow_owner": False,
        "live": [],
        "set_calls": [],
        "allow_calls": [],
    }

    def status_local():
        return {
            "enabled": state["enabled"],
            "expires_at": None,
            "expires_in": state["expires_in"],
            "indefinite": state["indefinite"],
            "pending_requests": 0,
            "allow_owner": state["allow_owner"],
        }

    def set_local(enabled, ttl_seconds=None, allow_owner=None):
        state["set_calls"].append(
            (bool(enabled), ttl_seconds, allow_owner)
        )
        state["enabled"] = bool(enabled)
        if enabled:
            state["indefinite"] = ttl_seconds is None
            state["expires_in"] = (
                None if ttl_seconds is None else int(ttl_seconds)
            )
        else:
            state["indefinite"] = False
            state["expires_in"] = 0
        if allow_owner is not None:
            state["allow_owner"] = bool(allow_owner)
        return status_local()

    def allow_local(value):
        state["allow_calls"].append(bool(value))
        state["allow_owner"] = bool(value)
        return status_local()

    monkeypatch.setattr(
        pairing_ui, "pairing_mode_status_local", status_local
    )
    monkeypatch.setattr(pairing_ui, "set_pairing_mode_local", set_local)
    monkeypatch.setattr(
        pairing_ui, "set_pairing_mode_allow_owner_local", allow_local
    )
    monkeypatch.setattr(
        pairing_ui, "list_live_sessions_local", lambda: list(state["live"])
    )
    monkeypatch.setattr(
        pairing_ui,
        "session_status_local",
        lambda sid: {"session_id": sid, "state": "claimed"},
    )
    monkeypatch.setattr(
        pairing_ui,
        "decide_session_local",
        lambda sid, allow: {
            "session_id": sid,
            "state": "approved" if allow else "denied",
        },
    )
    monkeypatch.setattr(
        pairing_ui, "cancel_session_local", lambda sid: None
    )
    return state


def _make_app(**overrides):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.host = MagicMock()
    app.host.is_running = True
    app.host.host = "127.0.0.1"
    app.host.port = 9000
    app._pairing_window_requested = threading.Event()
    app._pairing_mode_window = None
    app._pairing_request_popup = None
    app._pairing_popup_session_id = None
    app._pairing_popup_seen = set()
    app._pairing_mode_preset = None
    app._pairing_ui_dirty = False
    app._collect_tk_garbage = MagicMock()
    app._start_api_hosting = MagicMock()
    app._copy_to_clipboard = MagicMock()
    app._run_dialog_on_main = MagicMock()
    app.__dict__.update(overrides)
    return app


def _window_factory():
    windows = []

    def factory(**kwargs):
        window = MagicMock()
        window.is_open = True
        window.kwargs = kwargs
        windows.append(window)
        return window

    return factory, windows


def _popup_factory():
    popups = []

    def factory(session_id, **kwargs):
        popup = MagicMock()
        popup.session_id = session_id
        popup.is_open = True
        popup.kwargs = kwargs
        popups.append(popup)
        return popup

    return factory, popups


def _pending(session_id, state="claimed", role="guest", **extra):
    data = {
        "session_id": session_id,
        "state": state,
        "role": role,
        "device_name": f"Device {session_id}",
        "platform": "android",
        "source_ip": "192.168.1.20",
        "code": "ABCD-EFGH-JKLM",
        "phone_confirmed": state in ("phone_confirmed", "approved", "consumed"),
        "expires_in": 120,
        "origin": "phone",
    }
    data.update(extra)
    return data


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_format_pairing_countdown():
    assert format_pairing_countdown(None) == "until turned off"
    assert format_pairing_countdown(0) == "expired"
    assert format_pairing_countdown(45) == "45s"
    assert format_pairing_countdown(60) == "1m"
    assert format_pairing_countdown(840) == "14m"
    assert format_pairing_countdown(125) == "2m 05s"
    assert format_pairing_countdown("bad") == ""


def test_mode_status_text():
    assert mode_status_text(None) == "Pairing mode: Off"
    assert mode_status_text(_status()) == "Pairing mode: Off"
    assert (
        mode_status_text(_status(enabled=True, expires_in=840))
        == "Pairing mode: On - about 14m left"
    )
    assert (
        mode_status_text(_status(enabled=True, expires_in=30))
        == "Pairing mode: On - <1 min left"
    )
    assert (
        mode_status_text(
            _status(enabled=True, indefinite=True, expires_in=None)
        )
        == "Pairing mode: On until you turn it off"
    )
    # expires_in None without indefinite still means indefinite.
    assert (
        mode_status_text(_status(enabled=True, expires_in=None))
        == "Pairing mode: On until you turn it off"
    )


def test_preset_for_ttl():
    assert preset_for_ttl(300) == "5m"
    assert preset_for_ttl(900) == "15m"
    assert preset_for_ttl(3600) == "60m"
    assert preset_for_ttl(None) == "indefinite"
    assert preset_for_ttl(0) == "indefinite"
    assert preset_for_ttl(120) == "120s"
    assert preset_for_ttl(True) is None


def test_request_role_wording():
    assert request_role_text("owner") == "Owner device (PC output)"
    assert request_role_text("guest") == "Guest (transcription only)"
    assert request_role_text("") == "Guest (transcription only)"
    assert (
        request_role_phrase("owner")
        == "wants to pair as Owner device (PC output)"
    )
    assert (
        request_role_phrase("guest")
        == "wants to pair as Guest (transcription only)"
    )


def test_request_row_signature_and_state_text():
    view = SimpleNamespace(
        state="claimed",
        role="guest",
        code="ABCD",
        heading="Device connected - compare the code",
        terminal=False,
        expires_in=90,
    )
    assert request_row_signature("s1", view, False, True) == (
        "s1",
        "claimed",
        "guest",
        "ABCD",
        False,
        True,
    )
    assert "expires in 1m 30s" in request_state_text(view)
    view.terminal = True
    assert request_state_text(view) == "Device connected - compare the code"


def test_pairing_mode_ui_imports_without_creating_tk_root():
    import src.pairing_mode_ui as module

    assert callable(module.PairingModeWindow)
    assert callable(module.PairingRequestPopup)


def test_pairing_window_title_is_pairing_mode(monkeypatch):
    import sys
    import types

    fake_tk = MagicMock()
    root = MagicMock()
    root.winfo_exists.return_value = True
    fake_tk.Tk.return_value = root
    fake_tk.StringVar = MagicMock(return_value=MagicMock())
    fake_tk.BooleanVar = MagicMock(return_value=MagicMock())
    fake_tk.LEFT = "left"
    fake_tk.RIGHT = "right"
    fake_tk.CENTER = "center"
    fake_tk.BOTH = "both"
    fake_tk.X = "x"
    fake_tk.HORIZONTAL = "horizontal"
    fake_mod = types.ModuleType("tkinter")
    fake_mod.ttk = MagicMock()
    for name in (
        "Tk",
        "StringVar",
        "BooleanVar",
        "LEFT",
        "RIGHT",
        "CENTER",
        "BOTH",
        "X",
        "HORIZONTAL",
    ):
        setattr(fake_mod, name, getattr(fake_tk, name))
    monkeypatch.setitem(sys.modules, "tkinter", fake_mod)

    window = PairingModeWindow(
        get_mode_status=lambda: _status(enabled=True, expires_in=600),
        list_requests=lambda: [],
        decide=MagicMock(),
        cancel=MagicMock(),
        enable_mode=MagicMock(),
        disable_mode=MagicMock(),
        set_allow_owner=MagicMock(),
        get_endpoints=lambda: [],
        copy_text=MagicMock(),
        on_close=MagicMock(),
        monospace_font="Courier",
    )
    window.show(turn_off_on_close=False)

    root.title.assert_called_once_with("Pairing Mode - VoxNote")
    window.close(notify=False)


def test_pairing_begin_failure_message_owner_403_appends_hint():
    from src import main as main_mod

    hint = main_mod.OWNER_PAIRING_DISALLOWED_HINT
    server = (
        "Host returned HTTP 403: Pairing mode does not allow Owner "
        "(pair_role_not_allowed)"
    )
    message = main_mod._pairing_begin_failure_message(
        ["https://host:9000"],
        [f"https://host:9000: {server}"],
        requested_role="owner",
        owner_blocked=True,
    )
    assert server in message  # server message preserved verbatim
    assert hint in message


def test_pairing_begin_failure_message_detects_code_in_detail():
    from src import main as main_mod

    message = main_mod._pairing_begin_failure_message(
        ["https://host:9000"],
        ["https://host:9000: Host returned HTTP 403: nope (pair_role_not_allowed)"],
        requested_role="owner",
    )
    assert main_mod.OWNER_PAIRING_DISALLOWED_HINT in message


def test_pairing_begin_failure_message_no_hint_for_other_errors():
    from src import main as main_mod

    guest = main_mod._pairing_begin_failure_message(
        ["https://host:9000"],
        ["https://host:9000: Host returned HTTP 409: Pairing mode is off"],
        requested_role="guest",
    )
    assert main_mod.OWNER_PAIRING_DISALLOWED_HINT not in guest
    guest_403 = main_mod._pairing_begin_failure_message(
        ["https://host:9000"],
        ["https://host:9000: Host returned HTTP 403: forbidden"],
        requested_role="guest",
    )
    assert main_mod.OWNER_PAIRING_DISALLOWED_HINT not in guest_403


# ---------------------------------------------------------------------------
# Tray submenu
# ---------------------------------------------------------------------------


def _make_tray(**overrides):
    history = MagicMock(spec=HistoryManager)
    history.get_recent.return_value = []
    defaults = dict(
        history=history,
        model_name="parakeet",
        model_labels={},
        on_toggle_api_hosting=lambda: None,
        on_pair_new_device=lambda: None,
    )
    defaults.update(overrides)
    return SystemTray(**defaults)


def _flatten_menu(menu):
    found = []
    queue = list(getattr(menu, "items", []) or [])
    while queue:
        item = queue.pop(0)
        found.append(item)
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])
    return found


def _find(items, text):
    return next(
        (i for i in items if getattr(i, "text", "") == text), None
    )


def _pairing_submenu(tray):
    root_items = _flatten_menu(tray._build_menu())
    parent = _find(root_items, "Pairing Mode")
    if parent is None:
        return None, []
    return parent, _flatten_menu(parent.submenu)


def _action(item):
    action = getattr(item, "_action", None)
    if action is None:
        action = getattr(item, "action", None)
    assert callable(action), "menu item has no callable action"
    return action


def test_tray_pairing_submenu_absent_without_callbacks():
    tray = _make_tray()
    parent, _sub = _pairing_submenu(tray)
    assert parent is None


def test_tray_pairing_submenu_off_state():
    tray = _make_tray(
        get_pairing_mode=lambda: _status(),
        on_enable_pairing_mode=MagicMock(),
        on_disable_pairing_mode=MagicMock(),
        on_set_pairing_allow_owner=MagicMock(),
    )
    parent, sub = _pairing_submenu(tray)
    assert parent is not None
    status_item = _find(sub, "Pairing mode: Off")
    assert status_item is not None
    assert status_item.enabled is False

    turn_off = _find(sub, "Turn off")
    assert turn_off is not None
    assert turn_off.enabled is False

    for label in (
        "On for 5 minutes",
        "On for 15 minutes",
        "On for 60 minutes",
        "On until turned off",
    ):
        item = _find(sub, label)
        assert item is not None
        assert item.checked is False

    allow_item = _find(sub, "Allow Owner (PC output) requests")
    assert allow_item is not None
    assert allow_item.checked is False


def test_tray_pairing_submenu_on_14_minutes_and_allow_owner():
    tray = _make_tray(
        get_pairing_mode=lambda: _status(
            enabled=True,
            expires_in=840,
            allow_owner=True,
            preset="15m",
        ),
        on_enable_pairing_mode=MagicMock(),
        on_disable_pairing_mode=MagicMock(),
        on_set_pairing_allow_owner=MagicMock(),
    )
    parent, sub = _pairing_submenu(tray)
    assert parent is not None
    status_item = _find(sub, "Pairing mode: On - about 14m left")
    assert status_item is not None
    assert status_item.enabled is False

    turn_off = _find(sub, "Turn off")
    assert turn_off is not None and turn_off.enabled is True

    assert _find(sub, "On for 5 minutes").checked is False
    assert _find(sub, "On for 15 minutes").checked is True
    assert _find(sub, "On for 60 minutes").checked is False
    assert _find(sub, "On until turned off").checked is False
    assert (
        _find(sub, "Allow Owner (PC output) requests").checked is True
    )


def test_tray_pairing_submenu_indefinite_state():
    tray = _make_tray(
        get_pairing_mode=lambda: _status(
            enabled=True,
            indefinite=True,
            expires_in=None,
            preset="indefinite",
        ),
        on_enable_pairing_mode=MagicMock(),
        on_disable_pairing_mode=MagicMock(),
        on_set_pairing_allow_owner=MagicMock(),
    )
    _parent, sub = _pairing_submenu(tray)
    assert _find(sub, "Pairing mode: On until you turn it off") is not None
    assert _find(sub, "On until turned off").checked is True
    assert _find(sub, "On for 15 minutes").checked is False


def test_tray_pairing_submenu_callbacks_receive_expected_args():
    enabled_calls = []
    disable_calls = []
    allow_calls = []
    current = {"allow_owner": True}
    tray = _make_tray(
        get_pairing_mode=lambda: _status(
            enabled=True,
            expires_in=600,
            allow_owner=current["allow_owner"],
            preset="15m",
        ),
        on_enable_pairing_mode=enabled_calls.append,
        on_disable_pairing_mode=lambda: disable_calls.append(True),
        on_set_pairing_allow_owner=allow_calls.append,
    )
    _parent, sub = _pairing_submenu(tray)

    for label, expected in (
        ("On for 5 minutes", 300),
        ("On for 15 minutes", 900),
        ("On for 60 minutes", 3600),
        ("On until turned off", None),
    ):
        item = _find(sub, label)
        _action(item)(None, item)
        assert enabled_calls[-1] == expected
    assert enabled_calls == [300, 900, 3600, None]

    turn_off = _find(sub, "Turn off")
    _action(turn_off)(None, turn_off)
    assert disable_calls == [True]

    allow_item = _find(sub, "Allow Owner (PC output) requests")
    _action(allow_item)(None, allow_item)
    assert allow_calls == [False]  # was True -> toggled off

    current["allow_owner"] = False
    _parent2, sub2 = _pairing_submenu(tray)
    allow_item2 = _find(sub2, "Allow Owner (PC output) requests")
    _action(allow_item2)(None, allow_item2)
    assert allow_calls == [False, True]


def test_tray_pairing_submenu_survives_status_callback_error():
    tray = _make_tray(
        get_pairing_mode=MagicMock(side_effect=RuntimeError("boom")),
        on_enable_pairing_mode=MagicMock(),
        on_disable_pairing_mode=MagicMock(),
        on_set_pairing_allow_owner=MagicMock(),
    )
    parent, sub = _pairing_submenu(tray)
    assert parent is not None
    assert _find(sub, "Pairing mode: Off") is not None


# ---------------------------------------------------------------------------
# Application pump / policy
# ---------------------------------------------------------------------------


def test_tray_request_opens_window_auto_enabling_mode(
    fake_pairing, monkeypatch
):
    app = _make_app()
    app.host.is_running = False
    started = []

    def start_hosting():
        started.append("host")
        app.host.is_running = True

    app._start_api_hosting = start_hosting
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._show_pair_new_device_dialog()
    assert app._pairing_window_requested.is_set()
    assert started == []  # tray callback must return before starting hosting
    app._run_dialog_on_main.assert_not_called()

    app._pump_pairing_ui()
    assert not app._pairing_window_requested.is_set()
    assert started == ["host"]
    assert fake_pairing["set_calls"] == [(True, 900, None)]
    assert app._pairing_mode_preset == "15m"
    window = app._pairing_mode_window
    assert window is windows[0]
    window.show.assert_called_once_with(turn_off_on_close=True)
    assert window.kwargs["on_close"] == app._on_pairing_window_closed
    assert app.tray.update_menu.called


def test_tray_request_when_mode_already_on_keeps_mode_on_close(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    fake_pairing["expires_in"] = 840
    fake_pairing["allow_owner"] = True
    app = _make_app()
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._show_pair_new_device_dialog()
    app._pump_pairing_ui()

    assert fake_pairing["set_calls"] == []
    assert app._start_api_hosting.call_count == 0
    assert len(windows) == 1
    windows[0].show.assert_called_once_with(turn_off_on_close=False)


def test_window_open_raises_existing_instead_of_creating_second(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    app = _make_app()
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._show_pair_new_device_dialog()
    app._pump_pairing_ui()
    existing = app._pairing_mode_window
    app._show_pair_new_device_dialog()
    app._pump_pairing_ui()

    assert len(windows) == 1
    existing.focus.assert_called_once()
    existing.pump_once.assert_called()


def test_hosting_failure_leaves_mode_off_and_still_opens_window(
    fake_pairing, monkeypatch
):
    app = _make_app()
    app.host.is_running = False
    app._start_api_hosting = MagicMock()  # leaves is_running False
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._show_pair_new_device_dialog()
    app._pump_pairing_ui()

    assert fake_pairing["enabled"] is False
    assert fake_pairing["set_calls"] == []
    assert app._pairing_mode_preset is None
    assert len(windows) == 1
    windows[0].show.assert_called_once_with(turn_off_on_close=False)
    assert app.logger.warning.called


def test_ensure_hosting_runs_before_enabling_mode(
    fake_pairing, monkeypatch
):
    app = _make_app()
    app.host.is_running = False
    order = []

    def start_hosting():
        order.append("host")
        app.host.is_running = True

    app._start_api_hosting = start_hosting

    def set_local(enabled, ttl_seconds=None, allow_owner=None):
        order.append("enable")
        return fake_pairing["set_calls"].append(
            (bool(enabled), ttl_seconds, allow_owner)
        )

    monkeypatch.setattr(pairing_ui, "set_pairing_mode_local", set_local)

    assert app._set_pairing_mode_enabled(300, "5m") is True
    assert order == ["host", "enable"]
    assert app._pairing_mode_preset == "5m"


def test_set_pairing_mode_enabled_false_when_hosting_fails(
    fake_pairing,
):
    app = _make_app()
    app.host.is_running = False
    app._start_api_hosting = MagicMock()
    assert app._set_pairing_mode_enabled(300, "5m") is False
    assert fake_pairing["set_calls"] == []
    assert app._pairing_mode_preset is None
    assert app.tray.update_menu.called
    warnings = " ".join(
        str(call.args) for call in app.logger.warning.call_args_list
    )
    assert "Pairing mode not enabled" in warnings


def test_tray_preset_enable_requests_pairing_window(fake_pairing, monkeypatch):
    app = _make_app()
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._on_tray_enable_pairing_mode(900)

    assert fake_pairing["set_calls"] == [(True, 900, None)]
    assert app._pairing_mode_preset == "15m"
    assert app._pairing_window_requested.is_set()
    assert windows == []  # tray callback returns before opening Tk
    app._pump_pairing_ui()
    assert not app._pairing_window_requested.is_set()
    assert len(windows) == 1
    # Enabled from the tray: closing the window keeps the mode on.
    windows[0].show.assert_called_once_with(turn_off_on_close=False)


def test_tray_preset_enable_failure_does_not_open_window(fake_pairing):
    app = _make_app()
    app.host.is_running = False
    app._start_api_hosting = MagicMock()  # leaves is_running False

    app._on_tray_enable_pairing_mode(300)

    assert fake_pairing["set_calls"] == []
    assert not app._pairing_window_requested.is_set()
    assert not getattr(app, "_pairing_window_keep_on_close", False)


def test_tray_preset_enable_clears_turn_off_on_close_on_open_window(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    fake_pairing["expires_in"] = 300
    app = _make_app()
    existing = MagicMock()
    existing.is_open = True
    existing._turn_off_on_close = True
    app._pairing_mode_window = existing
    factory, windows = _window_factory()
    monkeypatch.setattr(main_module, "PairingModeWindow", factory)

    app._on_tray_enable_pairing_mode(300)
    app._pump_pairing_ui()

    assert existing._turn_off_on_close is False
    existing.focus.assert_called_once()
    assert windows == []


def test_get_pairing_mode_for_tray_derives_preset_when_admin_enabled(
    fake_pairing,
):
    fake_pairing["enabled"] = True
    app = _make_app()
    assert app._pairing_mode_preset is None

    for expires_in, expected in (
        (300, "5m"),
        (900, "15m"),
        (3600, "60m"),
    ):
        fake_pairing["expires_in"] = expires_in
        assert app._get_pairing_mode_for_tray()["preset"] == expected

    fake_pairing["indefinite"] = True
    fake_pairing["expires_in"] = None
    assert app._get_pairing_mode_for_tray()["preset"] == "indefinite"

    # Unknown TTL (not one of the tray presets) -> no radio checked.
    fake_pairing["indefinite"] = False
    fake_pairing["expires_in"] = 120
    assert app._get_pairing_mode_for_tray()["preset"] is None
    fake_pairing["expires_in"] = 0
    assert app._get_pairing_mode_for_tray()["preset"] is None


def test_get_pairing_mode_for_tray_stored_preset_wins(fake_pairing):
    fake_pairing["enabled"] = True
    fake_pairing["expires_in"] = 280
    app = _make_app()
    app._pairing_mode_preset = "5m"
    assert app._get_pairing_mode_for_tray()["preset"] == "5m"


def test_stop_api_hosting_disables_pairing_mode(fake_pairing):
    fake_pairing["enabled"] = True
    fake_pairing["expires_in"] = 900
    app = _make_app()
    app._pairing_mode_preset = "15m"
    app._persist = MagicMock()
    app._update_tray_state = MagicMock()

    app._stop_api_hosting()

    assert fake_pairing["enabled"] is False
    assert fake_pairing["set_calls"][-1] == (False, None, None)
    assert app._pairing_mode_preset is None
    app.tray.update_menu.assert_called()


def test_stop_api_hosting_without_pairing_mode_does_not_touch_it(fake_pairing):
    app = _make_app()
    app._persist = MagicMock()
    app._update_tray_state = MagicMock()

    app._stop_api_hosting()

    assert fake_pairing["set_calls"] == []


def test_set_mode_helpers_and_tray_status(fake_pairing):
    app = _make_app()
    assert app._set_pairing_mode_enabled(900, "15m") is True
    assert fake_pairing["set_calls"] == [(True, 900, None)]
    assert app._pairing_mode_preset == "15m"
    app.tray.update_menu.assert_called()

    status = app._get_pairing_mode_for_tray()
    assert status["enabled"] is True
    assert status["preset"] == "15m"

    app.tray.update_menu.reset_mock()
    app._set_pairing_allow_owner(True)
    assert fake_pairing["allow_calls"] == [True]
    app.tray.update_menu.assert_called()

    app.tray.update_menu.reset_mock()
    app._set_pairing_mode_disabled()
    assert fake_pairing["set_calls"][-1] == (False, None, None)
    assert app._pairing_mode_preset is None
    app.tray.update_menu.assert_called()
    assert app._get_pairing_mode_for_tray()["preset"] is None


def test_get_pairing_mode_for_tray_handles_status_error(
    fake_pairing, monkeypatch
):
    app = _make_app()
    monkeypatch.setattr(
        pairing_ui,
        "pairing_mode_status_local",
        MagicMock(side_effect=RuntimeError("boom")),
    )
    status = app._get_pairing_mode_for_tray()
    assert status["enabled"] is False
    assert status["preset"] is None


def test_window_close_with_turn_off_true_disables_mode(fake_pairing):
    fake_pairing["enabled"] = True
    fake_pairing["expires_in"] = 900
    app = _make_app()
    app._pairing_mode_preset = "15m"
    app._pairing_mode_window = MagicMock()

    app._on_pairing_window_closed(True)

    assert app._pairing_mode_window is None
    assert fake_pairing["set_calls"][-1] == (False, None, None)
    assert fake_pairing["enabled"] is False
    assert app._pairing_mode_preset is None
    assert app._pairing_ui_dirty is True
    app.tray.update_menu.assert_called()


def test_window_close_with_turn_off_false_keeps_mode(fake_pairing):
    fake_pairing["enabled"] = True
    app = _make_app()
    app._pairing_mode_preset = "15m"
    app._pairing_mode_window = MagicMock()

    app._on_pairing_window_closed(False)

    assert app._pairing_mode_window is None
    assert fake_pairing["set_calls"] == []
    assert app._pairing_mode_preset == "15m"
    assert app._pairing_ui_dirty is True


def test_pump_detects_closed_window_and_collects_garbage(
    fake_pairing, monkeypatch
):
    app = _make_app()
    window = MagicMock()
    window.is_open = False
    app._pairing_mode_window = window
    monkeypatch.setattr(
        pairing_ui,
        "should_show_request_popup",
        lambda *args, **kwargs: None,
    )

    app._pump_pairing_ui()

    window.pump_once.assert_called_once()
    assert app._pairing_mode_window is None
    app._collect_tk_garbage.assert_called_once()


def test_popup_policy_mode_off_creates_no_popup(fake_pairing, monkeypatch):
    app = _make_app()
    factory, popups = _popup_factory()
    monkeypatch.setattr(main_module, "PairingRequestPopup", factory)
    fake_pairing["enabled"] = False
    fake_pairing["live"] = [_pending("s1")]

    app._pump_pairing_ui()

    assert popups == []
    assert app._pairing_popup_seen == set()


def test_popup_policy_opens_once_for_unseen_claimed_then_next_unseen(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    fake_pairing["live"] = [_pending("s1"), _pending("s2")]
    app = _make_app()
    factory, popups = _popup_factory()
    monkeypatch.setattr(main_module, "PairingRequestPopup", factory)

    app._pump_pairing_ui()
    assert len(popups) == 1
    first = popups[0]
    assert first.session_id == "s1"
    assert app._pairing_request_popup is first
    assert app._pairing_popup_session_id == "s1"
    assert "s1" in app._pairing_popup_seen
    first.show.assert_called_once()
    assert first.kwargs["get_status"] is pairing_ui.session_status_local
    assert first.kwargs["decide"] is pairing_ui.decide_session_local
    assert first.kwargs["cancel"] is pairing_ui.cancel_session_local
    assert first.kwargs["on_closed"] == app._on_pairing_popup_closed

    # Still open: never open a second popup.
    app._pump_pairing_ui()
    assert len(popups) == 1

    # Closing the first popup lets the next unseen candidate open.
    first.is_open = False
    app._pump_pairing_ui()
    assert len(popups) == 2
    assert popups[1].session_id == "s2"
    assert app._pairing_popup_session_id == "s2"


def test_popup_seen_id_not_repopped_and_pruned_when_session_leaves(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    fake_pairing["live"] = [_pending("s1")]
    app = _make_app()
    factory, popups = _popup_factory()
    monkeypatch.setattr(main_module, "PairingRequestPopup", factory)

    app._pump_pairing_ui()
    assert len(popups) == 1
    # Close popup; session remains live but was already seen.
    popups[0].is_open = False
    app._pump_pairing_ui()
    assert len(popups) == 1
    assert app._pairing_popup_seen == {"s1"}

    # Session leaves the live list -> seen set is pruned.
    fake_pairing["live"] = []
    app._pump_pairing_ui()
    assert app._pairing_popup_seen == set()
    assert len(popups) == 1


def test_popup_policy_ignores_approved_sessions(fake_pairing, monkeypatch):
    fake_pairing["enabled"] = True
    fake_pairing["live"] = [_pending("a1", state="approved")]
    app = _make_app()
    factory, popups = _popup_factory()
    monkeypatch.setattr(main_module, "PairingRequestPopup", factory)

    app._pump_pairing_ui()
    assert popups == []
    assert app._pairing_popup_seen == set()


def test_popup_opens_even_when_pairing_window_is_open(
    fake_pairing, monkeypatch
):
    fake_pairing["enabled"] = True
    fake_pairing["live"] = [_pending("s1")]
    app = _make_app()
    app._pairing_mode_window = MagicMock()
    app._pairing_mode_window.is_open = True
    app._pairing_mode_window.pump_once = MagicMock()
    popup_factory, popups = _popup_factory()
    monkeypatch.setattr(main_module, "PairingRequestPopup", popup_factory)

    app._pump_pairing_ui()
    assert len(popups) == 1


def test_popup_closed_callback_clears_ref(fake_pairing):
    app = _make_app()
    popup = MagicMock()
    app._pairing_request_popup = popup
    app._pairing_popup_session_id = "s1"

    app._on_pairing_popup_closed("other")
    assert app._pairing_request_popup is popup

    app._on_pairing_popup_closed("s1")
    assert app._pairing_request_popup is None
    assert app._pairing_popup_session_id is None
    assert app._pairing_ui_dirty is True


def test_close_pairing_ui_closes_controllers_without_mode_change(
    fake_pairing,
):
    fake_pairing["enabled"] = True
    app = _make_app()
    popup = MagicMock()
    window = MagicMock()
    app._pairing_request_popup = popup
    app._pairing_popup_session_id = "s1"
    app._pairing_mode_window = window
    app._pairing_window_requested.set()
    app._pairing_ui_dirty = True

    app._close_pairing_ui()

    popup.close.assert_called_once_with(notify=False)
    window.close.assert_called_once_with(notify=False)
    assert app._pairing_request_popup is None
    assert app._pairing_popup_session_id is None
    assert app._pairing_mode_window is None
    assert not app._pairing_window_requested.is_set()
    assert app._pairing_ui_dirty is False
    assert fake_pairing["set_calls"] == []


def test_close_pairing_ui_falls_back_to_zero_arg_close(fake_pairing):
    app = _make_app()
    closed = []

    class _SimpleController:
        def close(self):
            closed.append("closed")

    app._pairing_request_popup = _SimpleController()
    app._pairing_mode_window = _SimpleController()

    app._close_pairing_ui()

    assert closed == ["closed", "closed"]
    assert app._pairing_request_popup is None
    assert app._pairing_mode_window is None


# ---------------------------------------------------------------------------
# Controller behaviour without real Tk roots
# ---------------------------------------------------------------------------


def _make_pairing_window(on_close=None):
    return PairingModeWindow(
        get_mode_status=lambda: _status(),
        list_requests=lambda: [],
        decide=MagicMock(),
        cancel=MagicMock(),
        enable_mode=MagicMock(),
        disable_mode=MagicMock(),
        set_allow_owner=MagicMock(),
        get_endpoints=lambda: [],
        copy_text=MagicMock(),
        on_close=on_close or MagicMock(),
    )


def test_pairing_window_close_notifies_once():
    on_close = MagicMock()
    window = _make_pairing_window(on_close)
    root = MagicMock()
    window._root = root
    window._turn_off_on_close = True

    window.close()
    window.close()

    root.destroy.assert_called_once()
    on_close.assert_called_once_with(True)
    assert not window.is_open


def test_pairing_window_close_can_skip_notify_on_shutdown():
    on_close = MagicMock()
    window = _make_pairing_window(on_close)
    window._root = MagicMock()
    window._turn_off_on_close = True

    window.close(notify=False)

    on_close.assert_not_called()
    assert not window.is_open


def _popup_for_close(
    status,
    *,
    decide=None,
    cancel=None,
    on_closed=None,
    clock=None,
):
    popup = PairingRequestPopup(
        "s1",
        get_status=lambda sid: status,
        decide=decide or MagicMock(),
        cancel=cancel or MagicMock(),
        on_closed=on_closed or MagicMock(),
        clock=clock,
    )
    popup._root = MagicMock()
    return popup


def test_popup_close_pending_acts_as_deny():
    decide = MagicMock()
    cancel = MagicMock()
    on_closed = MagicMock()
    popup = _popup_for_close(
        {"session_id": "s1", "state": "claimed"},
        decide=decide,
        cancel=cancel,
        on_closed=on_closed,
    )

    popup._handle_user_close()

    decide.assert_called_once_with("s1", False)
    cancel.assert_not_called()
    on_closed.assert_called_once_with("s1")
    assert popup._root is None


@pytest.mark.parametrize("state", ["approved", "consumed", "denied"])
def test_popup_close_approved_or_terminal_does_not_deny(state):
    decide = MagicMock()
    on_closed = MagicMock()
    popup = _popup_for_close(
        {"session_id": "s1", "state": state},
        decide=decide,
        on_closed=on_closed,
    )

    popup._handle_user_close()

    decide.assert_not_called()
    on_closed.assert_called_once_with("s1")


def test_popup_close_deny_failure_falls_back_to_cancel():
    decide = MagicMock(side_effect=RuntimeError("deny failed"))
    cancel = MagicMock()
    on_closed = MagicMock()
    popup = _popup_for_close(
        {"session_id": "s1", "state": "claimed"},
        decide=decide,
        cancel=cancel,
        on_closed=on_closed,
    )

    popup._handle_user_close()

    decide.assert_called_once_with("s1", False)
    cancel.assert_called_once_with("s1")
    on_closed.assert_called_once_with("s1")


def test_popup_show_missing_status_closes_without_tk():
    on_closed = MagicMock()
    popup = PairingRequestPopup(
        "s1",
        get_status=lambda sid: None,
        decide=MagicMock(),
        cancel=MagicMock(),
        on_closed=on_closed,
    )

    popup.show()

    on_closed.assert_called_once_with("s1")
    assert not popup.is_open


def test_popup_refresh_missing_or_terminal_closes_immediately():
    on_closed = MagicMock()
    popup = _popup_for_close(
        None, on_closed=on_closed
    )
    popup.refresh()
    assert popup._root is None
    on_closed.assert_called_once_with("s1")

    on_closed2 = MagicMock()
    popup2 = _popup_for_close(
        {"session_id": "s1", "state": "cancelled"},
        on_closed=on_closed2,
    )
    popup2.refresh()
    assert popup2._root is None
    on_closed2.assert_called_once_with("s1")


def test_popup_consumed_closes_after_delay():
    clock = {"now": 100.0}
    on_closed = MagicMock()
    status = {"session_id": "s1", "state": "consumed"}
    popup = _popup_for_close(
        status,
        on_closed=on_closed,
        clock=lambda: clock["now"],
    )
    popup._next_tick = 0.0

    popup.pump_once()
    assert popup._root is not None
    on_closed.assert_not_called()

    clock["now"] += 2.0
    popup.pump_once()
    assert popup._root is None
    on_closed.assert_called_once_with("s1")


# ---------------------------------------------------------------------------
# Desktop client dialog role radio (source-level check, no Tk display)
# ---------------------------------------------------------------------------


def test_connect_to_host_dialog_has_role_radio_and_passes_role():
    source = Path(main_module.__file__).read_text(encoding="utf-8")
    assert 'requested_role_var = tk.StringVar(value="guest")' in source
    assert 'text="Guest - transcription only"' in source
    assert 'text="Owner device - PC output"' in source
    assert "role=requested_role" in source
