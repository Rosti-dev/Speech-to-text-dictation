"""Tests for the single Settings tray entry and the narrowed tray menu."""

from __future__ import annotations

from unittest.mock import MagicMock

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


def _top_items(menu):
    return list(getattr(menu, "items", []) or [])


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


def test_exactly_one_top_level_settings_entry_and_no_settings_submenu():
    tray = _make_tray(on_open_settings=lambda: None)
    menu = tray._build_menu()
    top = _top_items(menu)
    settings_entries = [
        i for i in top if getattr(i, "text", "") == "Settings..."
    ]
    assert len(settings_entries) == 1
    assert settings_entries[0].submenu is None
    assert callable(settings_entries[0]._action)
    # No legacy "Settings" submenu anywhere in the tree.
    items = _flatten_menu(menu)
    assert _find_item(items, lambda i: getattr(i, "text", "") == "Settings") is None
    assert not [
        i
        for i in items
        if getattr(i, "submenu", None) is not None
        and getattr(i, "text", "") == "Settings..."
    ]


def test_top_level_settings_item_present_and_invokes_callback():
    called = {"n": 0}

    def open_settings():
        called["n"] += 1

    tray = _make_tray(on_open_settings=open_settings)
    menu = tray._build_menu()
    top_items = _top_items(menu)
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
    top_items = _top_items(tray._build_menu())
    assert _find_item(
        top_items, lambda i: getattr(i, "text", "") == "Settings..."
    ) is None


def test_tray_menu_has_no_removed_settings_submenu_items():
    """The former Settings submenu items now live in the Settings dialog."""
    tray = _make_tray(on_open_settings=lambda: None)
    texts = [
        getattr(i, "text", "") for i in _flatten_menu(tray._build_menu())
    ]
    for forbidden in (
        "Open Settings",
        "Floating control window",
        "Load model on startup",
        "Auto-update",
        "Check for updates now",
        "Last checked",
        "Show level meter",
        "Reset all preferences",
    ):
        assert not [t for t in texts if forbidden in t], forbidden


def test_host_api_submenu_contains_endpoint_and_copy_when_hosting_on():
    tray = _make_tray(
        on_toggle_api_hosting=lambda: None,
        is_api_hosting_enabled=lambda: True,
        get_api_endpoint=lambda: "https://192.168.1.20:9000",
        on_pair_new_device=lambda: None,
    )
    top = _top_items(tray._build_menu())
    top_texts = [getattr(i, "text", "") for i in top]
    assert not any(t.startswith("Endpoint:") for t in top_texts)
    assert "Copy API Endpoint" not in top_texts
    host = _find_item(top, lambda i: getattr(i, "text", "") == "Host API Server")
    assert host is not None and host.submenu is not None
    sub_texts = [
        getattr(i, "text", "")
        for i in _flatten_menu(host.submenu)
    ]
    assert "Endpoint: https://192.168.1.20:9000" in sub_texts
    assert "Copy API Endpoint" in sub_texts


def test_host_api_submenu_contains_starting_endpoint_when_hosting_on():
    tray = _make_tray(
        on_toggle_api_hosting=lambda: None,
        is_api_hosting_enabled=lambda: True,
        get_api_endpoint=lambda: "",
        on_pair_new_device=lambda: None,
    )
    top = _top_items(tray._build_menu())
    host = _find_item(top, lambda i: getattr(i, "text", "") == "Host API Server")
    sub_texts = [
        getattr(i, "text", "")
        for i in _flatten_menu(host.submenu)
    ]
    assert "Endpoint: (starting...)" in sub_texts
    assert not any(t.startswith("Endpoint:") for t in (getattr(i, "text", "") for i in top))


def test_api_endpoint_is_submenu_with_current_and_set():
    tray = _make_tray(
        on_set_api_endpoint=lambda: None,
        get_api_endpoint_target=lambda: "https://100.64.0.5:9000 (fallback)",
    )
    top = _top_items(tray._build_menu())
    top_texts = [getattr(i, "text", "") for i in top]
    assert not any(t.startswith("API Endpoint:") for t in top_texts)
    assert "Set API Endpoint..." not in top_texts
    parent = _find_item(top, lambda i: getattr(i, "text", "") == "API Endpoint")
    assert parent is not None and parent.submenu is not None
    sub_texts = [
        getattr(i, "text", "")
        for i in _flatten_menu(parent.submenu)
    ]
    assert "Current: https://100.64.0.5:9000 (fallback)" in sub_texts
    assert "Set API Endpoint..." in sub_texts


def test_api_endpoint_submenu_without_target_still_sensible():
    tray = _make_tray(
        on_set_api_endpoint=lambda: None,
        get_api_endpoint_target=lambda: "",
    )
    top = _top_items(tray._build_menu())
    parent = _find_item(top, lambda i: getattr(i, "text", "") == "API Endpoint")
    assert parent is not None and parent.submenu is not None
    sub = _flatten_menu(parent.submenu)
    sub_texts = [getattr(i, "text", "") for i in sub]
    assert "Current: (not set)" in sub_texts
    assert "Set API Endpoint..." in sub_texts
    current = _find_item(sub, lambda i: getattr(i, "text", "") == "Current: (not set)")
    assert current is not None and current.enabled is False


def test_api_endpoint_submenu_has_no_top_level_current_item():
    tray = _make_tray(
        on_set_api_endpoint=lambda: None,
        get_api_endpoint_target=lambda: "https://192.0.2.9:9000",
    )
    top_texts = [
        getattr(i, "text", "")
        for i in _top_items(tray._build_menu())
    ]
    assert not any(t.startswith("Current:") for t in top_texts)
    assert "API Endpoint" in top_texts
