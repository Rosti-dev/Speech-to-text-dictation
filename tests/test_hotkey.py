"""Unit tests for ``src.hotkey`` hotkey normalization and registration logic.

These tests intentionally avoid real global keyboard hooks. The ``keyboard``
package is mocked at the module level so we can observe exactly which strings
get passed to ``keyboard.add_hotkey`` and that returned removal handlers are used.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

try:  # captured before any test installs the fake module in sys.modules
    import keyboard as _REAL_KEYBOARD
except Exception:  # pragma: no cover - dependency optional in minimal envs
    _REAL_KEYBOARD = None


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


@pytest.fixture
def live_manager(hotkey_module, monkeypatch):
    """HotkeyManager with the REAL health monitor, but no Win32 session thread."""
    monkeypatch.setattr(
        hotkey_module.HotkeyManager,
        "register_session_notifications",
        lambda self: None,
    )
    monkeypatch.setattr(hotkey_module, "RETRY_DELAY", 0)
    monkeypatch.setattr(hotkey_module, "MAX_RETRIES", 1)
    return hotkey_module.HotkeyManager


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        threading.Event().wait(0.01)
    return bool(predicate())


class _RealisticListener:
    """Mimics keyboard 0.13.5 _KeyboardListener.init() destructiveness."""

    def __init__(self):
        self.init_calls = 0
        self.active_modifiers = set()
        self.blocking_hooks = []
        self.blocking_keys = {}
        self.nonblocking_keys = {}
        self.blocking_hotkeys = {}
        self.nonblocking_hotkeys = {}
        self.filtered_modifiers = {}
        self.modifier_states = {}
        self.is_replaying = False
        self.handlers = []

    def init(self):
        # Mirrors keyboard 0.13.5: wipes hotkey tables and modifier state,
        # does NOT reinstall the Windows hook, does NOT clear hook handlers.
        self.init_calls += 1
        self.active_modifiers = set()
        self.blocking_hooks = []
        self.blocking_keys = {}
        self.nonblocking_keys = {}
        self.blocking_hotkeys = {}
        self.nonblocking_hotkeys = {}
        self.filtered_modifiers = {}
        self.modifier_states = {}
        self.is_replaying = False

    def is_alive(self):
        return True


class _RealisticKeyboard:
    """In-memory keyboard backend whose add_hotkey bindings live in the
    listener's nonblocking_hotkeys dict, so listener.init() really wipes them."""

    def __init__(self):
        self._listener = _RealisticListener()
        self._pressed_events_lock = _FakeLock()
        self._pressed_events = {}
        self._logically_pressed_keys = {}
        self.added = []
        self.removed = []
        self.hook_handlers = []

    def add_hotkey(self, combo, callback, **kwargs):
        entry = {
            "callback": callback,
            "trigger_on_release": bool(kwargs.get("trigger_on_release")),
        }
        self._listener.nonblocking_hotkeys.setdefault(combo, []).append(entry)
        self.added.append((combo, callback, kwargs))

        def _remove():
            entries = self._listener.nonblocking_hotkeys.get(combo, [])
            if entry in entries:
                entries.remove(entry)
            self.removed.append(combo)

        return _remove

    def remove_hotkey(self, combo):
        self._listener.nonblocking_hotkeys.pop(combo, None)
        self.removed.append(combo)

    def hook(self, callback, **kwargs):
        self.hook_handlers.append(callback)
        return callback

    def unhook(self, handle):
        if handle in self.hook_handlers:
            self.hook_handlers.remove(handle)

    def fire(self, combo, trigger_on_release=False):
        for entry in list(
            self._listener.nonblocking_hotkeys.get(combo, [])
        ):
            if entry["trigger_on_release"] == trigger_on_release:
                entry["callback"]()


@pytest.fixture
def realistic_keyboard(hotkey_module, monkeypatch):
    fake = _RealisticKeyboard()
    monkeypatch.setattr(hotkey_module, "keyboard", fake)
    return fake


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


def test_combo_candidates_ctrl_lt_has_no_dead_oem_fallback(hotkey_module):
    # keyboard 0.13.5 rejects "oem 102" (ValueError), so it must not be
    # advertised as a fallback candidate anymore.
    candidates = hotkey_module._combo_candidates("ctrl+<")
    assert candidates == ["ctrl+<"]


def test_symbol_fallbacks_only_list_keyboard_mapped_names(hotkey_module):
    # Every fallback must be a name the backend actually maps on every
    # platform where it is tried; dead names waste a registration attempt
    # (and on macOS raise).
    for literal, fallbacks in hotkey_module._SYMBOL_FALLBACKS.items():
        assert literal not in fallbacks, (literal, fallbacks)
        for name in fallbacks:
            assert name not in {
                "oem 102", "oem 5", "divide", "quoteright", "minus",
                "equals", "plus", "open bracket", "close bracket",
            }, (literal, name)


def test_combo_candidates_uses_clean_fallbacks_for_backslash(hotkey_module):
    assert hotkey_module._combo_candidates("ctrl+\\") == [
        "ctrl+\\",
        "ctrl+backslash",
    ]
    assert hotkey_module._combo_candidates("ctrl+/") == ["ctrl+/", "ctrl+slash"]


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


def test_register_ctrl_backslash_falls_back_to_named_candidate(manager, fake_keyboard):
    # Simulate the layout where the literal character is not directly
    # accepted: the first add_hotkey call raises, the named fallback works.
    fake_keyboard.add_hotkey.side_effect = [
        ValueError("unknown key '\\'"),
        MagicMock(),
    ]
    mgr = manager(["ctrl+\\"])
    assert mgr.register(lambda: None) is True
    assert fake_keyboard.add_hotkey.call_count == 2
    first_call = fake_keyboard.add_hotkey.call_args_list[0]
    second_call = fake_keyboard.add_hotkey.call_args_list[1]
    assert first_call.args[0] == "ctrl+\\"
    assert second_call.args[0] == "ctrl+backslash"
    # User-facing string preserved.
    assert mgr.registered_combos == ["ctrl+\\"]


def test_register_unregister_calls_returned_handlers(manager, fake_keyboard):
    first_handler = MagicMock()
    second_handler = MagicMock()
    fake_keyboard.add_hotkey.side_effect = [first_handler, second_handler]
    mgr = manager(["ctrl+shift+y", "alt_gr"])
    assert mgr.register(lambda: None) is True

    mgr.unregister()

    # The removal handles must be called, not a raw combo string.
    first_handler.assert_called_once_with()
    second_handler.assert_called_once_with()
    fake_keyboard.remove_hotkey.assert_not_called()
    assert mgr.registered_combos == []


def test_register_primary_failure_returns_false_and_cleans_state(manager, fake_keyboard):
    # All candidates fail -> primary registration is reported as failed.
    fake_keyboard.add_hotkey.side_effect = ValueError("primary nope")
    mgr = manager(["ctrl+shift+y"])
    assert mgr.register(lambda: None) is False
    assert mgr.is_registered is False
    assert mgr.registered_combos == []
    assert mgr._active is False


def test_register_optional_failure_does_not_fail_primary(manager, fake_keyboard):
    # Primary registers fine. The optional combo fails (mapped fallback).
    def _add(combo, cb, **kwargs):
        if combo == "ctrl+shift+y":
            return None
        raise ValueError("nope")

    fake_keyboard.add_hotkey.side_effect = _add
    mgr = manager(["ctrl+shift+y", "ctrl+\\"])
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


def test_start_health_check_does_not_create_duplicate_threads(hotkey_module, live_manager, monkeypatch):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 60)

    mgr = live_manager(["ctrl+shift+y"])
    try:
        mgr.register(lambda: None)
        first_thread = mgr._health_monitor_thread
        assert first_thread is not None and first_thread.is_alive()
        assert mgr._health_monitor_running is True

        mgr.start_health_check()
        mgr.start_health_check()

        assert mgr._health_monitor_thread is first_thread
        assert mgr._health_monitor_running is True
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


def test_health_monitor_restarts_dead_thread_and_keeps_single_incarnation(
    hotkey_module, live_manager, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 60)
    mgr = live_manager(["ctrl+shift+y"])
    try:
        mgr.register(lambda: None)
        first_thread = mgr._health_monitor_thread
        first_generation = mgr._health_monitor_generation
        # Simulate a monitor thread that died without the flag being cleared.
        mgr._health_monitor_thread = None
        assert mgr._health_monitor_running is True
        mgr.start_health_check()
        second_thread = mgr._health_monitor_thread
        assert second_thread is not None and second_thread is not first_thread
        assert second_thread.is_alive()
        assert mgr._health_monitor_generation == first_generation + 1
        assert mgr._health_monitor_running is True
        # Old incarnation's thread (if still alive) exits at the next tick.
        if first_thread is not None:
            first_thread.join(2)
            assert not first_thread.is_alive()
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


def test_health_monitor_serializes_concurrent_refresh_cycles(
    hotkey_module, live_manager, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 0.01)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hotkey_module, "FORCED_REREGISTER_INTERVAL", 0)

    mgr = live_manager(["ctrl+shift+y"])
    calls = []
    in_flight = {"now": 0, "max": 0}
    lock = threading.Lock()
    entered = threading.Event()

    original_replace = mgr._replace_registrations

    def fake_replace(reason="manual"):
        with lock:
            in_flight["now"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["now"])
            calls.append(reason)
        entered.set()
        threading.Event().wait(0.05)
        result = original_replace(reason)
        with lock:
            in_flight["now"] -= 1
        return result

    monkeypatch.setattr(mgr, "_replace_registrations", fake_replace)
    try:
        mgr.register(lambda: None)
        assert entered.wait(2)
        assert _wait_until(lambda: len(calls) >= 2, timeout=3)
        assert in_flight["max"] == 1
        assert set(calls) == {"health monitor"}
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_session_unlock_schedules_reregister_on_worker(hotkey_module, manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    caller_thread = threading.current_thread()
    called = threading.Event()
    seen = {}

    def fake_reregister(reason="manual"):
        seen["reason"] = reason
        seen["thread"] = threading.current_thread()
        called.set()

    mgr._reregister = fake_reregister

    mgr._session_wnd_proc(0, hotkey_module.WM_WTSSESSION_CHANGE, hotkey_module.WTS_SESSION_UNLOCK, 0)

    # WndProc returns before the (slow) re-registration worker finishes.
    assert called.wait(2)
    assert seen["reason"] == "Windows session/power event"
    assert seen["thread"] is not caller_thread
    assert seen["thread"].daemon is True
    assert _wait_until(lambda: mgr._recovery_in_progress is False, timeout=2)


def test_session_unlock_guard_blocks_concurrent_recovery_workers(hotkey_module, manager):
    mgr = manager(["ctrl+shift+y"])
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fake_reregister(reason="manual"):
        calls.append(reason)
        started.set()
        release.wait(2)

    mgr._reregister = fake_reregister

    mgr._session_wnd_proc(0, hotkey_module.WM_WTSSESSION_CHANGE, hotkey_module.WTS_SESSION_UNLOCK, 0)
    assert started.wait(2)
    # Second event while the first worker is still running is ignored.
    mgr._session_wnd_proc(0, hotkey_module.WM_POWERBROADCAST, hotkey_module.PBT_APMRESUMEAUTOMATIC, 0)
    release.set()
    assert _wait_until(lambda: mgr._recovery_in_progress is False, timeout=2)
    assert calls == ["Windows session/power event"]


def test_session_unlock_keeps_monitor_alive_and_reregisters(
    hotkey_module, live_manager, realistic_keyboard, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 60)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)
    mgr = live_manager(["ctrl+shift+y"])
    fired = []
    try:
        assert mgr.register(lambda: fired.append(1)) is True
        monitor_thread = mgr._health_monitor_thread
        monitor_generation = mgr._health_monitor_generation
        assert monitor_thread is not None and monitor_thread.is_alive()

        # Simulate stale key state left over by lock/sleep.
        realistic_keyboard._pressed_events["l"] = object()
        mgr._session_wnd_proc(
            0, hotkey_module.WM_WTSSESSION_CHANGE, hotkey_module.WTS_SESSION_UNLOCK, 0
        )
        assert _wait_until(lambda: mgr._recovery_in_progress is False, timeout=3)

        assert mgr._health_monitor_thread is monitor_thread
        assert monitor_thread.is_alive()
        assert mgr._health_monitor_generation == monitor_generation
        assert mgr._health_monitor_running is True
        assert mgr.is_registered is True
        assert realistic_keyboard._pressed_events == {}
        # Re-registered handler fires.
        realistic_keyboard.fire("ctrl+shift+y")
        assert fired == [1]
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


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


def test_refresh_keyboard_hook_does_not_wipe_bindings(
    hotkey_module, manager, realistic_keyboard
):
    mgr = manager(["ctrl+shift+y"])
    fired = []
    assert mgr.register(lambda: fired.append(1)) is True
    listener = realistic_keyboard._listener
    # Stale modifier state, no physical key held.
    listener.active_modifiers = {"ctrl"}
    listener.modifier_states = {"ctrl": "suppressed"}
    listener.filtered_modifiers = {"ctrl": 1}
    listener.blocking_hooks = [object()]
    realistic_keyboard.add_hotkey("ctrl+shift+y", lambda: None)  # extra binding
    hooks_before = list(realistic_keyboard.hook_handlers)

    mgr._refresh_keyboard_hook()

    assert listener.init_calls == 0
    assert listener.active_modifiers == set()
    assert listener.modifier_states == {}
    # Never touched: suppression tables, hook handlers, hotkey bindings.
    assert listener.filtered_modifiers == {"ctrl": 1}
    assert len(listener.blocking_hooks) == 1
    assert "ctrl+shift+y" in listener.nonblocking_hotkeys
    assert realistic_keyboard.hook_handlers == hooks_before
    realistic_keyboard.fire("ctrl+shift+y")
    assert fired == [1]


def test_refresh_keyboard_hook_skips_clear_while_key_held(
    hotkey_module, manager, realistic_keyboard
):
    mgr = manager(["ctrl+shift+y"])
    assert mgr.register(lambda: None) is True
    held = object()
    realistic_keyboard._pressed_events["ctrl"] = held
    realistic_keyboard._listener.active_modifiers = {"ctrl"}

    mgr._refresh_keyboard_hook()

    assert mgr._health_monitor_running is False  # manager fixture
    assert realistic_keyboard._listener.init_calls == 0
    assert realistic_keyboard._pressed_events == {"ctrl": held}
    assert realistic_keyboard._listener.active_modifiers == {"ctrl"}
    assert "ctrl+shift+y" in realistic_keyboard._listener.nonblocking_hotkeys


def test_refresh_keyboard_hook_skips_clear_while_ptt_press_is_active(
    hotkey_module, manager, realistic_keyboard
):
    mgr = manager(["ctrl+shift+y"], ptt_combo="ctrl+shift+u")
    presses, releases = [], []
    assert mgr.register(
        lambda: None,
        on_ptt_press=lambda: presses.append(1),
        on_ptt_release=lambda: releases.append(1),
    ) is True
    # Simulate the PTT key being held down (stale pressed event present).
    realistic_keyboard.fire("ctrl+shift+u", trigger_on_release=False)
    assert presses == [1]
    assert mgr._ptt_active is True
    realistic_keyboard._pressed_events["ctrl"] = object()
    realistic_keyboard._listener.active_modifiers = {"ctrl"}

    mgr._refresh_keyboard_hook()

    # State must not be cleared while PTT is held, or the release is lost.
    assert realistic_keyboard._listener.init_calls == 0
    assert "ctrl" in realistic_keyboard._pressed_events
    assert realistic_keyboard._listener.active_modifiers == {"ctrl"}

    # Release still reaches the callback.
    realistic_keyboard.fire("ctrl+shift+u", trigger_on_release=True)
    assert releases == [1]
    assert mgr._ptt_active is False

    # Once no key is held and PTT is released, the next refresh clears
    # stale modifier state (without init()).
    realistic_keyboard._pressed_events.clear()
    mgr._refresh_keyboard_hook()
    assert realistic_keyboard._listener.init_calls == 0
    assert realistic_keyboard._listener.active_modifiers == set()


def test_refresh_keyboard_hook_skips_clear_while_altgr_tap_active(
    hotkey_module, manager, realistic_keyboard
):
    mgr = manager(["alt_gr"])
    assert mgr.register(lambda: None) is True
    mgr._on_global_key_press(types.SimpleNamespace(name="alt gr"))
    realistic_keyboard._pressed_events["alt gr"] = object()

    mgr._refresh_keyboard_hook()

    assert realistic_keyboard._listener.init_calls == 0
    assert "alt gr" in realistic_keyboard._pressed_events
    mgr._on_global_key_release(types.SimpleNamespace(name="alt gr"))
    assert mgr._altgr_tap_active is False


def test_register_unregister_register_keeps_single_live_monitor(
    hotkey_module, live_manager, realistic_keyboard, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 60)

    mgr = live_manager(["ctrl+shift+y"])
    try:
        assert mgr.register(lambda: None) is True
        first_thread = mgr._health_monitor_thread
        assert first_thread is not None and first_thread.is_alive()
        assert mgr._health_monitor_running is True

        mgr.unregister()
        assert mgr._health_monitor_running is False
        assert mgr._active is False
        first_thread.join(2)
        assert not first_thread.is_alive()

        assert mgr.register(lambda: None) is True
        second_thread = mgr._health_monitor_thread
        assert second_thread is not None
        assert second_thread is not first_thread
        assert second_thread.is_alive()
        # Invariant: running flag == current thread alive.
        assert mgr._health_monitor_running == second_thread.is_alive()
        assert mgr._health_monitor_running is True

        # Only one monitor thread is alive.
        alive = [
            t for t in threading.enumerate()
            if t.name == "HotkeyHealthMonitor" and t.is_alive()
        ]
        assert alive == [second_thread]
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


def test_set_combos_is_locked_setter(hotkey_module, manager):
    mgr = manager(["ctrl+shift+y"], ptt_combo="ctrl+shift+u")
    mgr.set_combos(["ctrl+alt+f9", "f13", ""], "ctrl+space")
    assert mgr.combos == ["ctrl+alt+f9", "f13"]
    assert mgr.ptt_combo == "ctrl+space"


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


def test_reset_keyboard_state_clears_state_but_init_wipes_bindings(
    hotkey_module, manager, realistic_keyboard
):
    """Documents keyboard 0.13.5: listener.init() wipes add_hotkey bindings.

    The destructive reset is only used before an immediate full
    re-registration; the non-destructive clear must NOT call init.
    """
    mgr = manager(["ctrl+shift+y"])
    listener = realistic_keyboard._listener
    listener.active_modifiers = {"ctrl"}
    listener.modifier_states = {"ctrl": "suppressed"}
    realistic_keyboard._pressed_events = {"ctrl": object()}
    realistic_keyboard._logically_pressed_keys = {"ctrl": object()}

    # Non-destructive clear: no init(), bindings and modifiers untouched
    # in the tables that matter; pressed state is cleared.
    realistic_keyboard.add_hotkey("ctrl+shift+y", lambda: None)
    mgr._clear_stale_keyboard_state()
    assert listener.init_calls == 0
    assert "ctrl+shift+y" in listener.nonblocking_hotkeys
    assert realistic_keyboard._pressed_events == {}
    assert realistic_keyboard._logically_pressed_keys == {}

    # Destructive reset: init() is called (and wipes bindings).
    mgr._reset_keyboard_state()
    assert listener.init_calls == 1
    assert listener.nonblocking_hotkeys == {}
    assert listener.active_modifiers == set()
    assert listener.modifier_states == {}


def test_power_resume_event_triggers_hotkey_reregister(hotkey_module, manager, fake_keyboard):
    mgr = manager(["ctrl+shift+y"])
    called = threading.Event()
    reasons = []

    def fake_reregister(reason="manual"):
        reasons.append(reason)
        called.set()

    mgr._reregister = fake_reregister

    mgr._session_wnd_proc(0, hotkey_module.WM_POWERBROADCAST, hotkey_module.PBT_APMRESUMEAUTOMATIC, 0)

    assert called.wait(2)
    assert reasons == ["Windows session/power event"]
    assert _wait_until(lambda: mgr._recovery_in_progress is False, timeout=2)


def test_health_monitor_forces_periodic_reregister_and_keeps_running(
    hotkey_module, live_manager, realistic_keyboard, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 0.01)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hotkey_module, "FORCED_REREGISTER_INTERVAL", 0)

    mgr = live_manager(["ctrl+shift+y", "ctrl+alt+f9"])
    fired = []
    try:
        assert mgr.register(lambda: fired.append(1)) is True
        monitor_thread = mgr._health_monitor_thread
        monitor_generation = mgr._health_monitor_generation

        # Two forced cycles must happen on the same monitor incarnation.
        assert _wait_until(
            lambda: len(realistic_keyboard.added) >= 6, timeout=3
        )
        assert monitor_thread.is_alive()
        assert mgr._health_monitor_thread is monitor_thread
        assert mgr._health_monitor_generation == monitor_generation
        assert mgr._health_monitor_running is True

        # Bindings are restored after each cycle and still fire.
        realistic_keyboard.added.clear()
        realistic_keyboard.fire("ctrl+shift+y")
        assert fired == [1]
        assert mgr.registered_combos == ["ctrl+shift+y", "ctrl+alt+f9"]
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


def test_health_monitor_retries_failed_replacement_without_dying(
    hotkey_module, live_manager, realistic_keyboard, monkeypatch
):
    monkeypatch.setattr(hotkey_module, "HEALTH_CHECK_INTERVAL", 0.01)
    monkeypatch.setattr(hotkey_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hotkey_module, "FORCED_REREGISTER_INTERVAL", 0)

    mgr = live_manager(["ctrl+shift+y"])
    calls = {"total": 0, "failed": 0}
    real_add = realistic_keyboard.add_hotkey

    def flaky_add(combo, cb, **kwargs):
        calls["total"] += 1
        # Initial registration is call #1; fail the first re-registration
        # attempt (#2) only, then succeed on the monitor's retry (#3+).
        if combo == "ctrl+shift+y" and calls["total"] == 2:
            calls["failed"] += 1
            raise ValueError("transient")
        return real_add(combo, cb, **kwargs)

    realistic_keyboard.add_hotkey = flaky_add
    try:
        assert mgr.register(lambda: None) is True
        assert _wait_until(
            lambda: calls["failed"] >= 1 and calls["total"] >= 3 and mgr.is_registered,
            timeout=3,
        )
        assert mgr._health_monitor_running is True
        assert mgr._health_monitor_thread.is_alive()
    finally:
        mgr.unregister()
        if mgr._health_monitor_thread is not None:
            mgr._health_monitor_thread.join(2)
    assert mgr._health_monitor_running is False


# ---------------------------------------------------------------------------
# capture_combo: press-the-keys hotkey setup
# ---------------------------------------------------------------------------


def _capture_events(hotkey_module, fake_keyboard, events):
    """Install a fake hook that replays scripted (kind, name[, scan_code]) events."""
    from unittest.mock import MagicMock as _MagicMock

    def fake_hook(callback):
        for item in events:
            kind, name = item[0], item[1]
            scan_code = item[2] if len(item) > 2 else None
            event = _MagicMock()
            event.event_type = kind
            event.name = name
            event.scan_code = scan_code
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


# ---------------------------------------------------------------------------
# Windows layout-aware capture, validation and ambiguity warning
# ---------------------------------------------------------------------------


def _german_mini_keyboard(fake_keyboard):
    """Add the minimal scan-code table of a German layout to the fake."""
    mapping = {
        "<": (-226, 86),
        ">": (-226,),
        "y": (21, 44),
        "z": (44, 21),
        "ctrl": (29,),
    }
    fake_keyboard.key_to_scan_codes = lambda name: mapping[name]
    fake_keyboard.parse_hotkey_combinations = lambda combo: ((tuple(
        mapping[p] for p in combo.split("+") if p in mapping
    ),),)
    return mapping


def test_capture_german_shift_lt_maps_to_unshifted_physical_key(
    hotkey_module, fake_keyboard, monkeypatch
):
    """Live German evidence: Shift+< reports name '>' with scan_code 86."""
    _german_mini_keyboard(fake_keyboard)
    monkeypatch.setattr(
        hotkey_module,
        "_unshifted_key_name_from_scan_code",
        lambda scan, is_extended=0: "<" if scan == 86 else None,
    )
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "ctrl", 29),
            ("down", "shift", 42),
            ("down", ">", 86),
            ("up", ">", 86),
            ("up", "shift", 42),
            ("up", "ctrl", 29),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "ctrl+shift+<"


def test_capture_rejects_phantom_shift_gt_on_german_layout(
    hotkey_module, fake_keyboard, monkeypatch
):
    _german_mini_keyboard(fake_keyboard)
    monkeypatch.setattr(
        hotkey_module, "_unshifted_key_name_from_scan_code", lambda *a, **k: None
    )
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "ctrl", 29),
            ("down", "shift", 42),
            ("down", ">", None),
            ("up", ">", None),
            ("up", "shift", 42),
            ("up", "ctrl", 29),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) is None


def test_capture_shift_letter_keeps_physical_name_and_warns_ambiguous(
    hotkey_module, fake_keyboard, monkeypatch
):
    _german_mini_keyboard(fake_keyboard)
    # On a German layout Shift+Y reports "y" (physical scan 21 is Z), and
    # "y" resolves to scans 21 and 44 -> captures ctrl+shift+y with warning.
    monkeypatch.setattr(
        hotkey_module, "_unshifted_key_name_from_scan_code", lambda *a, **k: None
    )
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "ctrl", 29),
            ("down", "shift", 42),
            ("down", "y", 21),
            ("up", "y", 21),
        ],
    )
    combo = hotkey_module.capture_combo(timeout=5.0)
    assert combo == "ctrl+shift+y"
    assert hotkey_module.validate_hotkey_combo(combo) is None
    assert hotkey_module.hotkey_combo_warning(combo) == (
        "Note: this key also matches another key on this layout (e.g. Y/Z)."
    )


def test_validate_hotkey_combo_rejects_phantom_and_accepts_shifted_lt(
    hotkey_module, fake_keyboard
):
    _german_mini_keyboard(fake_keyboard)
    assert hotkey_module.validate_hotkey_combo("ctrl+shift+>") == (
        "This key combination cannot be registered on this keyboard layout; "
        "choose another key."
    )
    assert hotkey_module.validate_hotkey_combo("ctrl+shift+<") is None
    assert hotkey_module.validate_hotkey_combo("ctrl+alt+f9") is not None  # not in fake map
    assert hotkey_module.validate_hotkey_combo("ctrl+alt+f9") == (
        "This key combination cannot be registered on this keyboard layout; "
        "choose another key."
    )
    # Ambiguous y (scans 21 and 44) is valid but warns.
    assert hotkey_module.validate_hotkey_combo("ctrl+y") is None
    assert hotkey_module.hotkey_combo_warning("ctrl+y") is not None
    assert hotkey_module.hotkey_combo_warning("ctrl+shift+<") is None


def test_register_combo_skips_phantom_candidate_and_uses_next(
    hotkey_module, manager, fake_keyboard
):
    """A phantom-only candidate is a failure even though add_hotkey won't raise."""
    mapping = {
        "<": (-226, 86),
        ">": (-226,),
    }
    fake_keyboard.key_to_scan_codes = lambda name: mapping[name]
    fake_keyboard.parse_hotkey_combinations = lambda combo: ((tuple(
        mapping.get(p, (1,)) for p in combo.split("+")
    ),),)
    # Literal "<" resolves to a real scan -> succeeds directly.
    mgr = manager(["ctrl+shift+<"])
    assert mgr.register(lambda: None) is True
    fake_keyboard.add_hotkey.assert_called_once()
    assert fake_keyboard.add_hotkey.call_args.args[0] == "ctrl+shift+<"


def test_register_primary_phantom_only_combo_fails(
    hotkey_module, manager, fake_keyboard
):
    mapping = {">": (-226,)}
    fake_keyboard.key_to_scan_codes = lambda name: mapping[name]
    fake_keyboard.parse_hotkey_combinations = lambda combo: ((tuple(
        mapping.get(p, (1,)) for p in combo.split("+")
    ),),)
    mgr = manager(["ctrl+shift+>"])
    assert mgr.register(lambda: None) is False
    fake_keyboard.add_hotkey.assert_not_called()
    assert mgr.is_registered is False
    assert mgr.registered_combos == []


def test_register_phantom_candidate_skipped_when_fallback_registers(
    hotkey_module, manager, fake_keyboard
):
    # ">" phantom-only; backslash literal phantom-only, named fallback real.
    mapping = {
        "\\": (-226,),
        "backslash": (-226, 26),
    }
    fake_keyboard.key_to_scan_codes = lambda name: mapping[name]
    fake_keyboard.parse_hotkey_combinations = lambda combo: ((tuple(
        mapping.get(p, (1,)) for p in combo.split("+")
    ),),)
    mgr = manager(["ctrl+\\"])
    assert mgr.register(lambda: None) is True
    fake_keyboard.add_hotkey.assert_called_once()
    assert fake_keyboard.add_hotkey.call_args.args[0] == "ctrl+backslash"


def test_unshifted_mapping_live_german_layout(monkeypatch, hotkey_module):
    """Real keyboard 0.13.5 + active Windows layout: scan 86 -> '<', not '>'."""
    if sys.platform != "win32" or _REAL_KEYBOARD is None:
        pytest.skip("requires Windows and the real keyboard package")
    real_kb = _REAL_KEYBOARD
    if not hasattr(real_kb, "key_to_scan_codes"):
        pytest.skip("keyboard package unavailable")
    if real_kb.key_to_scan_codes(">") != (-226,):
        pytest.skip("active layout is not the German layout this test encodes")
    old = sys.modules.get("keyboard")
    sys.modules["keyboard"] = real_kb
    monkeypatch.setattr(hotkey_module, "keyboard", real_kb)
    try:
        # Only meaningful when the real _winkeyboard backend is importable.
        try:
            import keyboard._winkeyboard  # noqa: F401
        except Exception:
            pytest.skip("keyboard._winkeyboard unavailable")
        assert hotkey_module._unshifted_key_name_from_scan_code(86) == "<"
        assert hotkey_module.validate_hotkey_combo("ctrl+shift+<") is None
        assert hotkey_module.validate_hotkey_combo("ctrl+shift+>") is not None
        assert hotkey_module.hotkey_combo_warning("ctrl+shift+<") is None
        assert hotkey_module.hotkey_combo_warning("ctrl+y") is not None
    finally:
        if old is not None:
            sys.modules["keyboard"] = old
        else:
            sys.modules.pop("keyboard", None)


def test_darwin_capture_does_not_apply_windows_unshifted_mapping(
    monkeypatch, hotkey_module, fake_keyboard
):
    monkeypatch.setattr(hotkey_module, "IS_DARWIN", True)
    called = []
    monkeypatch.setattr(
        hotkey_module,
        "_unshifted_key_name_from_scan_code",
        lambda *a, **k: called.append(1) or "<",
    )
    _capture_events(
        hotkey_module,
        fake_keyboard,
        [
            ("down", "ctrl"),
            ("down", "shift"),
            ("down", ">"),
            ("up", ">"),
        ],
    )
    assert hotkey_module.capture_combo(timeout=5.0) == "ctrl+shift+>"
    assert called == []

