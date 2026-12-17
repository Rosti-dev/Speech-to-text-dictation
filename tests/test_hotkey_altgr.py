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


def _key(name):
    return SimpleNamespace(name=name)


def _make_manager():
    """HotkeyManager with global keyboard hooks captured instead of real."""
    mgr = HotkeyManager(combos=["alt_gr"])
    hooks = {}
    fired = []

    def _record() -> None:
        fired.append(1)

    mgr._callback = _record

    def _on_press(cb):
        hooks["press"] = cb
        return ("press-hook", cb)

    def _on_release(cb):
        hooks["release"] = cb
        return ("release-hook", cb)

    with patch.object(
        hotkey_mod.keyboard, "on_press", side_effect=_on_press
    ), patch.object(
        hotkey_mod.keyboard, "on_release", side_effect=_on_release
    ):
        ok, backend, remove = mgr._register_altgr_tap()

    assert ok is True
    assert "tap" in backend
    assert "press" in hooks and "release" in hooks
    return mgr, hooks, fired, remove


def _tap(hooks, hold=0.0):
    hooks["press"](_key("alt gr"))
    if hold:
        time.sleep(hold)
    hooks["release"](_key("alt gr"))


def test_clean_tap_fires_once():
    mgr, hooks, fired, _ = _make_manager()
    _tap(hooks)
    assert len(fired) == 1


def test_altgr_char_typing_does_not_fire():
    """AltGr+q (typing '@') must never toggle."""
    mgr, hooks, fired, _ = _make_manager()
    hooks["press"](_key("alt gr"))
    hooks["press"](_key("q"))          # real key during tap -> dirty
    hooks["release"](_key("q"))
    hooks["release"](_key("alt gr"))
    assert fired == []


def test_phantom_ctrl_alt_ignored():
    """Windows emits ctrl/alt around AltGr; they must not dirty the tap."""
    mgr, hooks, fired, _ = _make_manager()
    # Phantom modifiers BEFORE the AltGr press (tap not active yet).
    hooks["press"](_key("ctrl"))
    hooks["press"](_key("alt gr"))
    hooks["release"](_key("ctrl"))     # release during tap: never dirties
    hooks["release"](_key("alt gr"))
    assert len(fired) == 1

    # Phantom modifier AFTER the AltGr press (ignorable while active).
    fired.clear()
    hooks["press"](_key("alt gr"))
    hooks["press"](_key("ctrl"))
    hooks["press"](_key("alt"))
    hooks["release"](_key("alt gr"))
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
    hooks["press"](_key("alt gr"))
    hooks["press"](_key(None))
    hooks["release"](_key("alt gr"))
    assert fired == []


def test_auto_repeat_does_not_retrigger_press_state():
    mgr, hooks, fired, _ = _make_manager()
    hooks["press"](_key("alt gr"))
    hooks["press"](_key("alt gr"))     # auto-repeat: ignored
    hooks["release"](_key("alt gr"))
    hooks["release"](_key("alt gr"))   # duplicate release: ignored
    assert len(fired) == 1


def test_removal_unhooks_both_global_hooks():
    mgr, hooks, fired, remove = _make_manager()
    with patch.object(hotkey_mod.keyboard, "unhook") as unhook:
        remove()
    assert unhook.call_count == 2


def test_register_combo_uses_tap_detection_not_add_hotkey():
    """The registration path must special-case bare alt_gr."""
    mgr = HotkeyManager(combos=["alt_gr"])
    mgr._callback = MagicMock()
    with patch.object(
        hotkey_mod.keyboard, "on_press", return_value=("p",)
    ), patch.object(
        hotkey_mod.keyboard, "on_release", return_value=("r",)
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
        "on_press",
        side_effect=RuntimeError("no hooks"),
    ), patch.object(
        hotkey_mod.keyboard, "add_hotkey", return_value=removal
    ) as add_hotkey:
        ok, backend, handler = mgr._register_combo("alt_gr", is_primary=False)
    assert ok is True
    assert backend == "alt gr"
    add_hotkey.assert_called_once()
