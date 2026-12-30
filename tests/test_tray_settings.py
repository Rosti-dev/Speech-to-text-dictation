"""Tests for the Settings tray submenu."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.tray.tray import SystemTray
from src.output.history import HistoryManager


def _make_tray(**overrides):
    """Build a tray without invoking the real pystray icon."""
    history = MagicMock(spec=HistoryManager)
    history.get_recent.return_value = []

    defaults = dict(
        history=history,
        model_name="parakeet",
        model_labels={"parakeet": "Parakeet v3", "moonshine": "Moonshine"},
    )
    defaults.update(overrides)
    return SystemTray(**defaults)


def _flatten_menu(menu):
    """Walk a pystray.Menu tree and return every MenuItem in a flat list."""
    found = []
    queue = list(getattr(menu, "items", []) or [])
    while queue:
        item = queue.pop(0)
        found.append(item)
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])
    return found


def _find_item(items, predicate):
    for it in items:
        if predicate(it):
            return it
    return None


def test_host_api_menu_exposes_manage_paired_devices():
    """The tray must expose per-device approval without digging into Settings."""
    def callback() -> None:
        return None

    tray = _make_tray(
        on_toggle_api_hosting=lambda: None,
        is_api_hosting_enabled=lambda: True,
        on_pair_new_device=lambda: None,
        on_manage_paired_devices=callback,
    )
    items = _flatten_menu(tray._build_menu())
    manage = _find_item(
        items,
        lambda i: getattr(i, "text", "") == "Manage Paired Devices...",
    )
    assert manage is not None
    assert manage.enabled is True
    assert callable(manage._action)


def test_settings_submenu_present_when_autoupdate_callback_wired():
    tray = _make_tray(
        on_toggle_autoupdate=lambda: None,
        on_check_for_updates_now=lambda: None,
        get_autoupdate_enabled=lambda: False,
        get_autoupdate_last_check=lambda: None,
        get_autoupdate_last_update=lambda: None,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    assert settings is not None, "Settings submenu not in tray menu"
    assert settings.submenu is not None


def test_settings_submenu_absent_when_no_callbacks_wired():
    tray = _make_tray()  # no settings callbacks
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    assert settings is None


def test_settings_autoupdate_label_shows_check_when_enabled():
    tray = _make_tray(
        on_toggle_autoupdate=lambda: None,
        get_autoupdate_enabled=lambda: True,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    toggle = _find_item(sub_items, lambda i: "Auto-update" in getattr(i, "text", ""))
    assert toggle is not None
    assert "On" in toggle.text
    assert "✓" in toggle.text


def test_settings_autoupdate_label_shows_no_check_when_disabled():
    tray = _make_tray(
        on_toggle_autoupdate=lambda: None,
        get_autoupdate_enabled=lambda: False,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    toggle = _find_item(sub_items, lambda i: "Auto-update" in getattr(i, "text", ""))
    assert "Off" in toggle.text
    assert "✓" not in toggle.text


def test_settings_submenu_includes_check_now_item():
    tray = _make_tray(
        on_check_for_updates_now=lambda: None,
        on_toggle_autoupdate=lambda: None,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    check_now = _find_item(sub_items, lambda i: "Check for updates now" in getattr(i, "text", ""))
    assert check_now is not None
    # Even when autoupdate is off, "Check now" must be present (escape hatch).
    assert check_now.submenu is None


def test_settings_submenu_shows_last_checked_label():
    tray = _make_tray(
        on_toggle_autoupdate=lambda: None,
        get_autoupdate_last_check=lambda: "2026-06-25T12:00:00Z",
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    last_checked = _find_item(sub_items, lambda i: "Last checked" in getattr(i, "text", ""))
    assert last_checked is not None


def test_settings_submenu_shows_last_checked_never_when_no_callback():
    tray = _make_tray(on_toggle_autoupdate=lambda: None)
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    last_checked = _find_item(sub_items, lambda i: "Last checked" in getattr(i, "text", ""))
    # Callback not wired -> label absent.
    assert last_checked is None


def test_settings_submenu_includes_level_meter():
    tray = _make_tray(
        on_toggle_level_meter=lambda: None,
        get_show_level_meter=lambda: True,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    level = _find_item(sub_items, lambda i: "level meter" in getattr(i, "text", "").lower())
    assert level is not None
    assert "✓" in level.text


def test_settings_submenu_never_contains_destructive_reset():
    """Reset stays in the Settings window footer, never in the tray menu."""
    tray = _make_tray(
        on_reset_preferences=lambda: None,
        on_toggle_autoupdate=lambda: None,
        on_check_for_updates_now=lambda: None,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    reset = _find_item(sub_items, lambda i: "Reset" in getattr(i, "text", ""))
    assert reset is None


def test_settings_submenu_callback_invoked_when_clicked():
    """Clicking the autoupdate item must call the toggle callback."""
    called = {"n": 0}

    def toggle():
        called["n"] += 1

    tray = _make_tray(
        on_toggle_autoupdate=toggle,
        get_autoupdate_enabled=lambda: False,
    )
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    toggle_item = _find_item(sub_items, lambda i: "Auto-update" in getattr(i, "text", ""))

    # Invoke the callback pystray wires up. Use the documented action
    # accessor (pystray.MenuItem stores it as ``_action``).
    action = getattr(toggle_item, "_action", None) or getattr(
        toggle_item, "action", None
    )
    assert action is not None, "MenuItem has no callable action"
    action(tray._icon, toggle_item)
    assert called["n"] == 1


def test_top_level_settings_item_present_and_invokes_callback():
    called = {"n": 0}

    def open_settings():
        called["n"] += 1

    tray = _make_tray(on_open_settings=open_settings)
    menu = tray._build_menu()
    top_items = list(getattr(menu, "items", []) or [])
    top = _find_item(
        top_items, lambda i: getattr(i, "text", "") == "Settings..."
    )
    assert top is not None
    assert top.default is False
    action = getattr(top, "_action", None) or getattr(top, "action", None)
    assert callable(action)
    action(tray._icon, top)
    assert called["n"] == 1
    # Left-click default stays Start Recording.
    defaults = [i for i in top_items if getattr(i, "default", False)]
    assert [str(i.text) for i in defaults] == ["Start Recording"]


def test_top_level_settings_item_absent_without_callback():
    tray = _make_tray()
    top_items = list(getattr(tray._build_menu(), "items", []) or [])
    assert _find_item(
        top_items, lambda i: getattr(i, "text", "") == "Settings..."
    ) is None


def test_settings_open_dialog_callback_invoked():
    called = {"n": 0}

    def open_settings():
        called["n"] += 1

    tray = _make_tray(on_open_settings=open_settings)
    items = _flatten_menu(tray._build_menu())
    settings = _find_item(items, lambda i: getattr(i, "text", "") == "Settings")
    sub_items = _flatten_menu(settings.submenu)
    open_item = _find_item(sub_items, lambda i: "Open Settings" in getattr(i, "text", ""))
    assert open_item is not None
    action = getattr(open_item, "_action", None) or getattr(
        open_item, "action", None
    )
    action(tray._icon, open_item)
    assert called["n"] == 1