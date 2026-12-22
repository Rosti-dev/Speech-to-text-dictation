"""Clean-tap detection for the bare ``alt gr`` hotkey.

A plain ``keyboard.add_hotkey("alt gr")`` fires on AltGr keydown --
including when the user is typing characters with it (``@ { } \\`` on
European layouts), which started and toggled recordings in the middle of
normal typing. The tap detector must only fire when AltGr goes down and
back up with no real key pressed in between. Phantom ``ctrl``/``alt``
events (Windows emulates AltGr as Ctrl+Alt at scan-code level) must be
ignored.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import src.hotkey as hotkey_mod
from src.hotkey import HotkeyManager


def _ev(kind, name):
    return SimpleNamespace(event_type=kind, name=name)


def _make_manager():
    """HotkeyManager with global keyboard hook captured instead of real."""
    mgr = HotkeyManager(combos=["alt_gr"])
    hooks = {}
    fired = []

    def _record() -> None:
        fired.append(1)

    mgr._callback = _record

    def _hook(cb):
        hooks["hook"] = cb
        return ("hook", cb)

    with patch.object(hotkey_mod.keyboard, "hook", side_effect=_hook):
        ok, backend, remove = mgr._register_altgr_tap()

    assert ok is True
    assert "tap" in backend
    assert "hook" in hooks
    return mgr, hooks, fired, remove


def _down(hooks, name):
    return hooks["hook"](_ev("down", name))


def _up(hooks, name):
    return hooks["hook"](_ev("up", name))


def _tap(hooks, hold=0.0):
    _down(hooks, "alt gr")
    if hold:
        time.sleep(hold)
    _up(hooks, "alt gr")


def test_clean_tap_fires_once():
    mgr, hooks, fired, _ = _make_manager()
    _tap(hooks)
    assert len(fired) == 1


def test_altgr_char_typing_does_not_fire():
    """AltGr+q (typing '@') must never toggle."""
    mgr, hooks, fired, _ = _make_manager()
    _down(hooks, "alt gr")
    _down(hooks, "q")          # real key during tap -> dirty
    _up(hooks, "q")
    _up(hooks, "alt gr")
    assert fired == []


def test_phantom_ctrl_alt_ignored():
    """Windows emits ctrl/alt around AltGr; they must not dirty the tap."""
    mgr, hooks, fired, _ = _make_manager()
    # Phantom modifiers BEFORE the AltGr press (tap not active yet).
    _down(hooks, "ctrl")
    _down(hooks, "alt gr")
    _up(hooks, "ctrl")     # release during tap: never dirties
    _up(hooks, "alt gr")
    assert len(fired) == 1

    # Phantom modifier AFTER the AltGr press (ignorable while active).
    fired.clear()
    _down(hooks, "alt gr")
    _down(hooks, "ctrl")
    _down(hooks, "alt")
    _up(hooks, "alt gr")
    assert len(fired) == 1


def test_hold_too_long_does_not_fire():
    mgr, hooks, fired, _ = _make_manager()
    original = hotkey_mod._ALTGR_TAP_MAX_SECONDS
    hotkey_mod._ALTGR_TAP_MAX_SECONDS = 0.05
    try:
        _tap(hooks, hold=0.15)
    finally:
        hotkey_mod._ALTGR_TAP_MAX_SECONDS = original
    assert fired == []


def test_two_consecutive_taps_fire_twice():
    mgr, hooks, fired, _ = _make_manager()
    _tap(hooks)
    _tap(hooks)
    assert len(fired) == 2


def test_unknown_key_name_dirties_tap():
    """Keys the library cannot name are real keys -- they dirty the tap."""
    mgr, hooks, fired, _ = _make_manager()
    _down(hooks, "alt gr")
    _down(hooks, None)
    _up(hooks, "alt gr")
    assert fired == []


def test_auto_repeat_does_not_retrigger_press_state():
    mgr, hooks, fired, _ = _make_manager()
    _down(hooks, "alt gr")
    _down(hooks, "alt gr")     # auto-repeat: ignored
    _up(hooks, "alt gr")
    _up(hooks, "alt gr")       # duplicate release: ignored
    assert len(fired) == 1


def test_removal_unhooks_global_hook():
    mgr, hooks, fired, remove = _make_manager()
    with patch.object(hotkey_mod.keyboard, "unhook") as unhook:
        remove()
    assert unhook.call_count == 1
    assert unhook.call_args.args[0] == ("hook", hooks["hook"])


def test_hook_dispatch_returns_falsy_and_does_not_starve_later_handlers():
    """Regression: alt_gr registration must not stop the keyboard handler chain.

    ``keyboard.invoke_handlers`` stops as soon as a handler returns truthy.
    The old on_press/on_release wrappers returned True on the opposite event
    type, so every hook added afterwards (for example the hotkey-capture
    hook) received no events at all while bare alt_gr was active.
    """
    mgr = HotkeyManager(combos=["alt_gr"])
    handlers = []

    def fake_hook(cb):
        handlers.append(cb)
        return cb

    def fake_unhook(handle):
        if handle in handlers:
            handlers.remove(handle)

    seen = []

    def later_handler(event):
        seen.append((event.event_type, event.name))
        return None      # a normal hook, like capture_combo's

    with patch.object(
        hotkey_mod.keyboard, "hook", side_effect=fake_hook
    ), patch.object(
        hotkey_mod.keyboard, "unhook", side_effect=fake_unhook
    ):
        ok, _backend, remove = mgr._register_altgr_tap()
        assert ok is True
        later = hotkey_mod.keyboard.hook(later_handler)

        def dispatch(kind, name):
            ev = _ev(kind, name)
            for handler in list(handlers):
                if handler(ev):
                    break

        dispatch("down", "q")
        dispatch("up", "q")
        dispatch("down", "alt gr")
        dispatch("up", "alt gr")
        hotkey_mod.keyboard.unhook(later)
        remove()

    assert ("down", "q") in seen
    assert ("up", "q") in seen
    assert ("down", "alt gr") in seen
    assert ("up", "alt gr") in seen


def test_register_combo_uses_tap_detection_not_add_hotkey():
    """The registration path must special-case bare alt_gr."""
    mgr = HotkeyManager(combos=["alt_gr"])
    mgr._callback = MagicMock()
    with patch.object(
        hotkey_mod.keyboard, "hook", return_value=("h",)
    ), patch.object(
        hotkey_mod.keyboard, "add_hotkey"
    ) as add_hotkey:
        ok, backend, handler = mgr._register_combo("alt_gr", is_primary=False)
    assert ok is True
    assert "tap" in backend
    add_hotkey.assert_not_called()
    assert handler is not None


def test_register_combo_falls_back_when_hooks_unavailable():
    """If global hooking fails, the plain add_hotkey candidate path runs."""
    mgr = HotkeyManager(combos=["alt_gr"])
    mgr._callback = MagicMock()
    removal = MagicMock()
    with patch.object(
        hotkey_mod.keyboard,
        "hook",
        side_effect=RuntimeError("no hooks"),
    ), patch.object(
        hotkey_mod.keyboard, "add_hotkey", return_value=removal
    ) as add_hotkey:
        ok, backend, handler = mgr._register_combo("alt_gr", is_primary=False)
    assert ok is True
    assert backend == "alt gr"
    add_hotkey.assert_called_once()
