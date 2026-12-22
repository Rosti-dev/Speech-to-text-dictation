"""Unit tests for ``src.hotkey`` hotkey normalization and registration logic.

These tests intentionally avoid real global keyboard hooks. The ``keyboard``
package is mocked at the module level so we can observe exactly which strings
get passed to ``keyboard.add_hotkey`` and that returned removal handlers are used.
"""

from __future__ import annotations

import logging
import sys
import threading
import types
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Module isolation: install a fake ``keyboard`` package before importing
# ``src.hotkey`` so the production module's top-level ``import keyboard``
# succeeds even when the real dependency is missing from the test env.
# ---------------------------------------------------------------------------

def _install_fake_keyboard():
    fake = types.ModuleType("keyboard")
    fake.add_hotkey = MagicMock(return_value=MagicMock())
    fake.remove_hotkey = MagicMock(return_value=None)
    sys.modules["keyboard"] = fake
    return fake


@pytest.fixture
def fake_keyboard():
    return _install_fake_keyboard()


@pytest.fixture
def hotkey_module(fake_keyboard):
    """Import ``src.hotkey`` with a stubbed ``keyboard`` module."""
    # Drop any cached import so the stub is picked up.
    sys.modules.pop("src.hotkey", None)
    import src.hotkey as hotkey_module
    return hotkey_module


@pytest.fixture
def manager(hotkey_module, monkeypatch):
    """Build a HotkeyManager that doesn't start background threads.

    We monkey-patch the two side-effect entry points that the manager calls
    after a successful primary registration so the tests stay fast and
    Windows-free.
    """
    monkeypatch.setattr(
        "src.hotkey.HotkeyManager.start_health_check",
        lambda self: None,
    )
    monkeypatch.setattr(
        "src.hotkey.HotkeyManager.register_session_notifications",
        lambda self: None,
    )
    # Don't sleep 1s between retries in tests; use a tiny delay.
    monkeypatch.setattr("src.hotkey.RETRY_DELAY", 0)
    monkeypatch.setattr("src.hotkey.MAX_RETRIES", 1)
    return hotkey_module.HotkeyManager


# ---------------------------------------------------------------------------
# Normalization: pure-function tests, no manager needed
# ---------------------------------------------------------------------------


def test_normalize_token_aliases(hotkey_module):
    n = hotkey_module._normalize_token
    assert n("Control") == "ctrl"
    assert n("CTRL") == "ctrl"
    assert n("cmd") == "windows"
    assert n("super") == "windows"
    assert n("altgr") == "alt gr"
    assert n("alt_gr") == "alt gr"
    assert n("escape") == "esc"
    assert n("esc") == "esc"
    # Whitespace tolerant
    assert n("  ctrl  ") == "ctrl"
    # Multi-word modifiers stay multi-word
    assert n("left shift") == "left shift"
    assert n("right ctrl") == "right ctrl"
    # Non-modifiers pass through (lowercased, whitespace-normalized)
    assert n("F13") == "f13"
    assert n("Page Up") == "page up"


def test_combo_candidates_ctrl_shift_y(hotkey_module):
    candidates = hotkey_module._combo_candidates("ctrl+shift+y")
    assert candidates[0] == "ctrl+shift+y"
    # No fallbacks needed for a plain alpha key.
    assert candidates == ["ctrl+shift+y"]


def test_combo_candidates_normalizes_aliases_and_case(hotkey_module):
    candidates = hotkey_module._combo_candidates("Control+Shift+Y")
    assert candidates[0] == "ctrl+shift+y"


def test_combo_candidates_ctrl_lt_includes_oem_fallback(hotkey_module):
    candidates = hotkey_module._combo_candidates("ctrl+<")
    assert candidates[0] == "ctrl+<"
    # Must include the OEM-102 fallback used on European layouts.
    assert "ctrl+oem 102" in candidates
    # Order: literal character first, then fallbacks.
    assert candidates.index("ctrl+<") < candidates.index("ctrl+oem 102")


def test_combo_candidates_handles_whitespace(hotkey_module):
    candidates = hotkey_module._combo_candidates(" ctrl + shift + y ")
    assert candidates[0] == "ctrl+shift+y"


def test_combo_candidates_altgr_normalized_to_alt_space_gr(hotkey_module):
    # The `keyboard` package's canonical form for the right Alt key is
    # "alt gr" (with a space). Normalization must produce that.
    candidates = hotkey_module._combo_candidates("alt_gr")
    assert candidates[0] == "alt gr"


def test_combo_candidates_single_key_passthrough(hotkey_module):
    # Existing single-key hotkeys (f13, alt gr, ...) should still work and
    # produce exactly one candidate with no spurious fallbacks.
    assert hotkey_module._combo_candidates("f13") == ["f13"]
    assert hotkey_module._combo_candidates("alt gr") == ["alt gr"]


# ---------------------------------------------------------------------------
# Registration: tests that exercise the manager against a mocked keyboard
# ---------------------------------------------------------------------------


def test_register_ctrl_shift_y_passes_normalized_combo(manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    assert mgr.register(lambda: None) is True
    fake_keyboard.add_hotkey.assert_called_once()
    args, _kwargs = fake_keyboard.add_hotkey.call_args
    assert args[0] == "ctrl+shift+y"
    # suppress=False is critical: do not block Ctrl+Shift+C/V etc.
    assert _kwargs.get("suppress", False) is False
    assert mgr.registered_combos == ["ctrl+shift+y"]


def test_register_ctrl_lt_falls_back_to_oem_candidate(manager, fake_keyboard):
    # Simulate the layout where ``<`` is not directly accepted: the first
    # call to add_hotkey raises, the second succeeds with the OEM-102
    # fallback.
    fake_keyboard.add_hotkey.side_effect = [
        ValueError("unknown key '<'"),
        MagicMock(),
    ]
    mgr = manager(["ctrl+<"])
    assert mgr.register(lambda: None) is True
    # Two candidates attempted.
    assert fake_keyboard.add_hotkey.call_count == 2
    first_call = fake_keyboard.add_hotkey.call_args_list[0]
    second_call = fake_keyboard.add_hotkey.call_args_list[1]
    assert first_call.args[0] == "ctrl+<"
    assert second_call.args[0] == "ctrl+oem 102"
    # User-facing string preserved.
    assert mgr.registered_combos == ["ctrl+<"]


def test_register_unregister_calls_returned_handlers(manager, fake_keyboard):
    first_handler = MagicMock()
    second_handler = MagicMock()
    # First call for the primary combo raises with a name that the
    # normalized combo is not going to use; we still expect unregister to
    # call the handler returned for the backend string we ended up registering.
    fake_keyboard.add_hotkey.side_effect = [
        ValueError("unknown key '<'"),
        first_handler,  # succeeds with ctrl+oem 102
        second_handler,  # secondary alt gr
    ]
    mgr = manager(["ctrl+<", "alt_gr"])
    assert mgr.register(lambda: None) is True

    mgr.unregister()

    # The removal handles must be called, not a raw combo string.
    first_handler.assert_called_once_with()
    second_handler.assert_called_once_with()
    fake_keyboard.remove_hotkey.assert_not_called()
    assert mgr.registered_combos == []


def test_register_primary_failure_returns_false_and_cleans_state(manager, fake_keyboard):
    # All candidates fail -> primary registration is reported as failed.
    fake_keyboard.add_hotkey.side_effect = [
        ValueError("primary nope"),
        ValueError("primary fallback nope"),
    ]
    mgr = manager(["ctrl+<"])
    assert mgr.register(lambda: None) is False
    assert mgr.is_registered is False
    assert mgr.registered_combos == []


def test_register_optional_failure_does_not_fail_primary(manager, fake_keyboard):
    # Primary registers fine. The optional combo fails on every candidate.
    fake_keyboard.add_hotkey.side_effect = [
        None,  # ctrl+shift+y primary
        ValueError("nope"),  # ctrl+< literal
        ValueError("nope"),  # ctrl+oem 102
    ]
    mgr = manager(["ctrl+shift+y", "ctrl+<"])
    assert mgr.register(lambda: None) is True
    assert mgr.registered_combos == ["ctrl+shift+y"]


def test_register_single_key_f13_still_works(manager, fake_keyboard):
    # Regression guard: existing single-key hotkeys keep working.
    mgr = manager(["f13"])
    assert mgr.register(lambda: None) is True
    fake_keyboard.add_hotkey.assert_called_once()
    assert fake_keyboard.add_hotkey.call_args.args[0] == "f13"


def test_register_alt_gr_normalized_to_canonical_form(manager, fake_keyboard):
    mgr = manager(["alt_gr"])
    assert mgr.register(lambda: None) is True
    args, _ = fake_keyboard.add_hotkey.call_args
    assert args[0] == "alt gr"


def test_register_does_not_duplicate_callbacks_for_same_combo(manager, fake_keyboard):
    # Calling register twice without unregistering should not produce two
    # callbacks for the same backend string; the second call goes through
    # the same registration path, but we mainly check that the manager
    # doesn't fan-out into multiple internal registrations for one combo.
    mgr = manager(["ctrl+shift+y"])
    assert mgr.register(lambda: None) is True
    assert fake_keyboard.add_hotkey.call_count == 1
    # Unregistering and re-registering is the supported recovery path.
    mgr.unregister()
    assert mgr.register(lambda: None) is True
    assert fake_keyboard.add_hotkey.call_count == 2


def test_unregister_when_nothing_registered_is_safe(manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    # Never registered -> unregister should be a no-op.
    mgr.unregister()
    fake_keyboard.remove_hotkey.assert_not_called()


def test_unregister_logs_handler_failure_and_falls_back_to_backend_combo(
    manager,
    fake_keyboard,
    caplog,
):
    failing_handler = MagicMock(side_effect=KeyError("already removed"))
    fake_keyboard.add_hotkey.return_value = failing_handler
    mgr = manager(["ctrl+shift+y"])

    assert mgr.register(lambda: None) is True
    with caplog.at_level(logging.WARNING):
        mgr.unregister()

    failing_handler.assert_called_once_with()
    fake_keyboard.remove_hotkey.assert_called_once_with("ctrl+shift+y")
    assert "Error removing hotkey handler" in caplog.text
    assert "falling back to backend combo removal" in caplog.text
    assert mgr.registered_combos == []


def test_concurrent_register_unregister_keeps_single_registration_state(manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    errors = []

    def register_worker():
        for _ in range(25):
            try:
                mgr.register(lambda: None)
            except Exception as exc:  # pragma: no cover - failure detail for debugging
                errors.append(exc)

    def unregister_worker():
        for _ in range(25):
            try:
                mgr.unregister()
            except Exception as exc:  # pragma: no cover - failure detail for debugging
                errors.append(exc)

    threads = [threading.Thread(target=register_worker), threading.Thread(target=unregister_worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    mgr.unregister()
    assert len(mgr.registered_combos) <= 1
    assert len(mgr._registered_handlers) <= 1


def test_start_health_check_does_not_create_duplicate_threads(hotkey_module, manager, monkeypatch):
    original_start = hotkey_module.HotkeyManager.start_health_check
    monkeypatch.setattr(manager, "start_health_check", original_start)
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 60)

    mgr = manager(["ctrl+shift+y"])
    mgr.register(lambda: None)
    first_thread = mgr._health_monitor_thread

    mgr.start_health_check()
    mgr.start_health_check()

    assert mgr._health_monitor_thread is first_thread
    mgr.unregister()


def test_health_monitor_serializes_concurrent_refresh_cycles(hotkey_module, manager, monkeypatch):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 0)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hotkey_module, "FORCED_REREGISTER_INTERVAL", 0)

    mgr = manager(["ctrl+shift+y"])
    mgr.register(lambda: None)
    mgr._health_monitor_running = True
    mgr._last_health_recover = 0

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def fake_reregister(reason):
        calls.append(reason)
        entered.set()
        release.wait(1)

    monkeypatch.setattr(mgr, "_reregister", fake_reregister)

    threads = [
        threading.Thread(target=mgr._health_monitor, daemon=True),
        threading.Thread(target=mgr._health_monitor, daemon=True),
    ]
    for thread in threads:
        thread.start()

    assert entered.wait(1)
    assert calls == ["health monitor"]

    release.set()
    mgr.unregister()
    for thread in threads:
        thread.join(2)

    assert not any(thread.is_alive() for thread in threads)
    assert calls == ["health monitor"]


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_session_unlock_triggers_hotkey_reregister(hotkey_module, manager, fake_keyboard):
    fake_keyboard._pressed_events_lock = _FakeLock()
    fake_keyboard._pressed_events = {"l": object()}

    class FakeListener:
        active_modifiers = {"ctrl"}
        _logically_pressed_keys = {"l": object()}
        modifier_states = {"ctrl": "suppressed"}

    fake_keyboard._listener = FakeListener()

    mgr = manager(["ctrl+shift+y"])
    mgr._reregister = MagicMock()

    mgr._session_wnd_proc(0, hotkey_module.WM_WTSSESSION_CHANGE, hotkey_module.WTS_SESSION_UNLOCK, 0)

    mgr._reregister.assert_called_once_with(reason="Windows session/power event")


def test_non_unlock_session_message_does_not_clear_keyboard_state(hotkey_module, manager, fake_keyboard):
    stuck_ctrl = object()
    stuck_logical = object()
    fake_keyboard._pressed_events_lock = _FakeLock()
    fake_keyboard._pressed_events = {"ctrl": stuck_ctrl}

    class FakeListener:
        active_modifiers = {"ctrl"}
        _logically_pressed_keys = {"ctrl": stuck_logical}
        modifier_states = {"ctrl": "suppressed"}

    fake_keyboard._listener = FakeListener()

    mgr = manager(["ctrl+shift+y"])
    mgr._reregister = MagicMock()

    mgr._session_wnd_proc(0, hotkey_module.WM_WTSSESSION_CHANGE, 1, 0)

    assert fake_keyboard._pressed_events == {"ctrl": stuck_ctrl}
    assert FakeListener.active_modifiers == {"ctrl"}
    assert FakeListener._logically_pressed_keys == {"ctrl": stuck_logical}
    assert FakeListener.modifier_states == {"ctrl": "suppressed"}
    mgr._reregister.assert_not_called()


# ---------------------------------------------------------------------------
# Extra modifiers must not fire a chord (2026-11-10)
# ---------------------------------------------------------------------------


def test_extra_modifiers_do_not_trigger_a_chord(manager, fake_keyboard):
    pressed = {"ctrl", "shift", "alt"}
    fake_keyboard.is_pressed = lambda name: name in pressed
    mgr = manager(["ctrl+shift+y"])
    fired = []
    assert mgr.register(lambda: fired.append("toggle")) is True
    callback = fake_keyboard.add_hotkey.call_args.args[1]

    callback()  # ctrl+shift+ALT+y
    assert fired == []

    pressed.discard("alt")  # exact ctrl+shift+y
    callback()
    assert fired == ["toggle"]


def test_ctrl_shift_alt_x_does_not_trigger_ctrl_shift_x(manager, fake_keyboard):
    pressed = {"ctrl", "shift", "alt"}
    fake_keyboard.is_pressed = lambda name: name in pressed
    mgr = manager(["ctrl+shift+x"])
    fired = []
    mgr.register(lambda: fired.append(1))
    callback = fake_keyboard.add_hotkey.call_args.args[1]

    callback()
    assert fired == []

    pressed.discard("alt")
    callback()
    assert fired == [1]


def test_backend_without_is_pressed_keeps_the_old_behaviour(manager, fake_keyboard):
    if hasattr(fake_keyboard, "is_pressed"):
        del fake_keyboard.is_pressed
    mgr = manager(["ctrl+shift+y"])
    fired = []
    mgr.register(lambda: fired.append(1))
    fake_keyboard.add_hotkey.call_args.args[1]()
    assert fired == [1]


def test_ptt_press_with_extra_modifiers_and_its_release_are_ignored(
    manager, fake_keyboard
):
    pressed = {"ctrl", "shift", "alt"}
    fake_keyboard.is_pressed = lambda name: name in pressed
    mgr = manager(["ctrl+shift+y"], ptt_combo="ctrl+shift+u")
    presses, releases = [], []
    mgr.register(
        lambda: None,
        on_ptt_press=lambda: presses.append(1),
        on_ptt_release=lambda: releases.append(1),
    )
    calls = fake_keyboard.add_hotkey.call_args_list
    press_cb = next(
        call.args[1] for call in calls
        if call.args[0] == "ctrl+shift+u"
        and not call.kwargs.get("trigger_on_release")
    )
    release_cb = next(
        call.args[1] for call in calls
        if call.args[0] == "ctrl+shift+u"
        and call.kwargs.get("trigger_on_release")
    )

    press_cb()    # ctrl+shift+ALT+u
    release_cb()  # must not stop someone else's recording
    assert presses == [] and releases == []

    pressed.discard("alt")
    press_cb()
    release_cb()
    assert presses == [1] and releases == [1]


def test_reset_keyboard_state_reinstalls_listener_hook(hotkey_module, manager, fake_keyboard):
    class FakeListener:
        active_modifiers = {"ctrl"}
        _logically_pressed_keys = {"ctrl": object()}
        modifier_states = {"ctrl": "suppressed"}

        @staticmethod
        def init():
            FakeListener.active_modifiers.clear()
            FakeListener._logically_pressed_keys.clear()
            FakeListener.modifier_states.clear()

    fake_keyboard._pressed_events_lock = _FakeLock()
    fake_keyboard._pressed_events = {"ctrl": object()}
    fake_keyboard._listener = FakeListener()

    mgr = manager(["ctrl+shift+y"])

    mgr._reset_keyboard_state()

    assert fake_keyboard._pressed_events == {}
    assert FakeListener.active_modifiers == set()
    assert FakeListener._logically_pressed_keys == {}
    assert FakeListener.modifier_states == {}


def test_power_resume_event_triggers_hotkey_reregister(hotkey_module, manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    mgr._reregister = MagicMock()

    mgr._session_wnd_proc(0, hotkey_module.WM_POWERBROADCAST, hotkey_module.PBT_APMRESUMEAUTOMATIC, 0)

    mgr._reregister.assert_called_once_with(reason="Windows session/power event")


def test_health_monitor_forces_periodic_reregister(hotkey_module, manager, fake_keyboard, monkeypatch):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 0)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)

    mgr = manager(["ctrl+shift+y"])
    mgr.register(lambda: None)
    mgr._health_monitor_running = True
    mgr._last_health_recover = 0
    mgr._reregister = MagicMock(side_effect=lambda reason: setattr(mgr, "_health_monitor_running", False))

    mgr._health_monitor()

    mgr._reregister.assert_called_once_with(reason="health monitor")


# ---------------------------------------------------------------------------
# capture_combo: press-the-keys hotkey setup
# ---------------------------------------------------------------------------


def _capture_events(hotkey_module, fake_keyboard, events):
    """Install a fake hook that replays scripted (kind, name) events."""
    from unittest.mock import MagicMock as _MagicMock

    def fake_hook(callback):
        for kind, name in events:
            event = _MagicMock()
            event.event_type = kind
            event.name = name
            callback(event)
        return object()

    fake_keyboard.hook = fake_hook
    fake_keyboard.unhook = _MagicMock()


def test_capture_combo_ctrl_lt(hotkey_module, fake_keyboard):
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [("down", "ctrl"), ("down", "<"), ("up", "<"), ("up", "ctrl")],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "ctrl+<"
    fake_keyboard.unhook.assert_called_once()


def test_capture_combo_orders_modifiers_canonically(hotkey_module, fake_keyboard):
    # Pressed shift-first, but the combo must read ctrl+shift+y.
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "shift"),
            ("down", "ctrl"),
            ("down", "y"),
            ("up", "y"),
            ("up", "ctrl"),
            ("up", "shift"),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "ctrl+shift+y"


def test_capture_combo_collapses_left_right_modifiers(hotkey_module, fake_keyboard):
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [("down", "left ctrl"), ("down", "y"), ("up", "y")],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "ctrl+y"


def test_capture_combo_escape_cancels(hotkey_module, fake_keyboard):
    _capture_events(hotkey_module, fake_keyboard, [("down", "esc")])
    assert hotkey_module.capture_combo(timeout=5.0) is None


def test_capture_combo_modifiers_only_returns_none(hotkey_module, fake_keyboard):
    _capture_events(
        hotkey_module, fake_keyboard, [("down", "ctrl"), ("up", "ctrl")]
    )
    assert hotkey_module.capture_combo(timeout=5.0) is None


def test_capture_combo_bare_altgr(hotkey_module, fake_keyboard):
    """A bare AltGr tap (with Windows' phantom Ctrl) captures as alt_gr."""
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "left ctrl"),
            ("down", "alt gr"),
            ("up", "alt gr"),
            ("up", "left ctrl"),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "alt_gr"


def test_capture_combo_bare_right_alt_alias(hotkey_module, fake_keyboard):
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [("down", "right alt"), ("up", "right alt")],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "alt_gr"


def test_capture_combo_altgr_plus_key_is_not_bare_altgr(
    hotkey_module, fake_keyboard
):
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "alt gr"),
            ("down", "q"),
            ("up", "q"),
            ("up", "alt gr"),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "alt+q"


def test_capture_combo_timeout_returns_none(hotkey_module, fake_keyboard):
    _capture_events(hotkey_module, fake_keyboard, [])
    assert hotkey_module.capture_combo(timeout=0.05) is None
    fake_keyboard.unhook.assert_called_once()

