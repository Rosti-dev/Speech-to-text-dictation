"""Unit tests for the macOS pynput hotkey backend (src.hotkey_darwin).

No pynput/Quartz dependency is needed: fake key objects drive the pure
``HotkeyEngine`` directly. Runtime pynput/Quartz behaviour is marked for
verification on a real Mac.
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import hotkey_darwin as hd
from src.hotkey_darwin import DarwinBackend, HotkeyEngine
import src.hotkey as hotkey_mod


class FakeKey:
    """Mimics a pynput Key enum member (only ``.name``)."""

    def __init__(self, name):
        self.name = name


class FakeKeyCode:
    """Mimics a pynput KeyCode (``.vk`` and optional ``.char``)."""

    def __init__(self, vk=None, char=None):
        self.vk = vk
        self.char = char


# Common keys (macOS ANSI virtual keycodes: h=4, y=16, j=38, k=40, f9=101).
CTRL_L = FakeKey("ctrl_l")
CTRL_R = FakeKey("ctrl_r")
SHIFT_L = FakeKey("shift_l")
SHIFT_R = FakeKey("shift_r")
ALT_L = FakeKey("alt_l")
ALT_R = FakeKey("alt_r")
ALT_GR = FakeKey("alt_gr")
CMD = FakeKey("cmd")
CMD_L = FakeKey("cmd_l")
CMD_R = FakeKey("cmd_r")
F9 = FakeKey("f9")
SPACE = FakeKey("space")
H = FakeKeyCode(vk=4, char="h")


# ---------------------------------------------------------------------------
# Chord triggering
# ---------------------------------------------------------------------------


def test_engine_ctrl_alt_f9():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+alt+f9", lambda: fired.append("f9"))

    engine.process_press(CTRL_L)
    engine.process_press(ALT_L)
    assert fired == []
    engine.process_press(F9)
    assert fired == ["f9"]

    engine.process_release(F9)
    engine.process_release(ALT_L)
    engine.process_release(CTRL_L)
    assert fired == ["f9"]


def test_engine_ctrl_shift_h_matches_shifted_letter():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+shift+h", lambda: fired.append(1))

    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    engine.process_press(FakeKeyCode(vk=4, char="H"))
    assert fired == [1]


def test_engine_command_combo_uses_windows_names():
    engine = HotkeyEngine()
    fired = []
    # hotkey.py normalizes cmd/command -> windows before calling the backend.
    engine.add_hotkey("windows+space", lambda: fired.append("cmd-space"))

    engine.process_press(CMD_L)
    engine.process_press(SPACE)
    assert fired == ["cmd-space"]

    # Direct cmd/command aliases are accepted by the engine parser too.
    fired2 = []
    engine.add_hotkey("cmd+f9", lambda: fired2.append(1))
    engine.process_release(SPACE)
    engine.process_release(CMD_L)
    engine.process_press(CMD_R)
    engine.process_press(F9)
    assert fired2 == [1]


def test_engine_option_modifier_combo_with_transformed_char():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("alt+h", lambda: fired.append(1))

    engine.process_press(ALT_L)
    # Option+h produces a transformed character; physical vk still matches h.
    engine.process_press(FakeKeyCode(vk=4, char="Ó"))
    assert fired == [1]


def test_engine_transformed_option_char_is_not_a_key_identity():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("alt+ó", lambda: fired.append(1))

    engine.process_press(ALT_L)
    engine.process_press(FakeKeyCode(vk=4, char="Ó"))
    assert fired == []

    # Even without a vk, an Option-transformed char is not a base identity.
    engine2 = HotkeyEngine()
    fired2 = []
    engine2.add_hotkey("alt+ó", lambda: fired2.append(1))
    engine2.process_press(ALT_L)
    engine2.process_press(FakeKeyCode(vk=None, char="Ó"))
    assert fired2 == []


def test_engine_non_us_symbol_char_matches_ctrl_lt():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+<", lambda: fired.append(1))

    engine.process_press(CTRL_L)
    # vk 50 maps to "`" in the ANSI table, but the event reports "<".
    engine.process_press(FakeKeyCode(vk=50, char="<"))
    assert fired == [1]


def test_engine_option_combo_from_right_option():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("alt+h", lambda: fired.append(1))

    engine.process_press(ALT_GR)  # macOS pynput reports right Option as alt_gr
    engine.process_press(H)
    assert fired == [1]


def test_engine_extra_modifiers_reject_chord():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+shift+y", lambda: fired.append(1))

    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    engine.process_press(ALT_L)
    engine.process_press(FakeKeyCode(vk=16, char="y"))
    assert fired == []

    engine.process_release(FakeKeyCode(vk=16))
    engine.process_release(ALT_L)
    engine.process_release(SHIFT_L)
    engine.process_release(CTRL_L)

    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    engine.process_press(FakeKeyCode(vk=16, char="y"))
    assert fired == [1]


def test_engine_autorepeat_ignored():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+h", lambda: fired.append(1))
    engine.add_hotkey("f9", lambda: fired.append("f9"))

    engine.process_press(CTRL_L)
    engine.process_press(H)
    engine.process_press(H)  # autorepeat
    engine.process_press(H)
    assert fired == [1]
    engine.process_release(H)
    engine.process_release(CTRL_L)

    engine.process_press(F9)
    engine.process_press(F9)
    assert fired == [1, "f9"]


def test_engine_trigger_on_release_when_modifiers_released_first():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey(
        "ctrl+h", lambda: fired.append("release"), trigger_on_release=True
    )

    engine.process_press(CTRL_L)
    engine.process_press(H)
    assert fired == []
    engine.process_release(CTRL_L)  # modifiers released before trigger key
    assert fired == []
    engine.process_release(H)
    assert fired == ["release"]


def test_engine_trigger_on_release_releases_key_before_modifiers():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+h", lambda: fired.append(1), trigger_on_release=True)

    engine.process_press(CTRL_L)
    engine.process_press(H)
    engine.process_release(H)
    assert fired == [1]
    engine.process_release(CTRL_L)
    assert fired == [1]


def test_engine_ptt_press_and_release_edges():
    engine = HotkeyEngine()
    presses, releases = [], []
    engine.add_hotkey("ctrl+space", lambda: presses.append(1))
    engine.add_hotkey(
        "ctrl+space", lambda: releases.append(1), trigger_on_release=True
    )

    engine.process_press(CTRL_L)
    engine.process_press(SPACE)
    assert presses == [1] and releases == []
    engine.process_release(SPACE)
    assert presses == [1] and releases == [1]

    # Modifiers released before the PTT trigger key still stops recording.
    engine.process_release(CTRL_L)
    engine.process_press(CTRL_L)
    engine.process_press(SPACE)
    engine.process_release(CTRL_L)
    engine.process_release(SPACE)
    assert presses == [1, 1] and releases == [1, 1]


def test_engine_ptt_extra_modifier_rejects_press_and_release():
    engine = HotkeyEngine()
    presses, releases = [], []
    engine.add_hotkey("ctrl+space", lambda: presses.append(1))
    engine.add_hotkey(
        "ctrl+space", lambda: releases.append(1), trigger_on_release=True
    )

    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    engine.process_press(SPACE)
    engine.process_release(SPACE)
    assert presses == [] and releases == []


def test_engine_modifier_only_combo_arms_and_fires_on_release():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+shift", lambda: fired.append(1))

    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    assert fired == []
    engine.process_release(SHIFT_L)
    assert fired == [1]
    engine.process_release(CTRL_L)
    assert fired == [1]

    # Extra modifier breaks exact-set match and must not fire.
    fired.clear()
    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    engine.process_press(ALT_L)
    engine.process_release(SHIFT_L)
    engine.process_release(ALT_L)
    engine.process_release(CTRL_L)
    assert fired == []


def test_engine_trigger_on_release_modifier_only():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey(
        "ctrl+shift", lambda: fired.append(1), trigger_on_release=True
    )
    engine.process_press(CTRL_L)
    engine.process_press(SHIFT_L)
    assert fired == []
    engine.process_release(CTRL_L)
    assert fired == [1]


def test_engine_unknown_token_raises():
    engine = HotkeyEngine()
    with pytest.raises(ValueError):
        engine.add_hotkey("ctrl+bogus", lambda: None)
    with pytest.raises(ValueError):
        engine.add_hotkey("ctrl+oem 102", lambda: None)
    with pytest.raises(ValueError):
        engine.add_hotkey("", lambda: None)

    # Valid single-character and named tokens are accepted.
    engine.add_hotkey("ctrl+<", lambda: None)
    engine.add_hotkey("f9", lambda: None)
    engine.add_hotkey("right option+space", lambda: None)


# ---------------------------------------------------------------------------
# is_pressed
# ---------------------------------------------------------------------------


def test_engine_is_pressed_left_and_right_modifiers():
    engine = HotkeyEngine()

    engine.process_press(CTRL_L)
    assert engine.is_pressed("ctrl") is True
    assert engine.is_pressed("left ctrl") is True
    assert engine.is_pressed("right ctrl") is False

    engine.process_press(CTRL_R)
    engine.process_release(CTRL_L)
    assert engine.is_pressed("ctrl") is True
    assert engine.is_pressed("left ctrl") is False
    assert engine.is_pressed("right ctrl") is True

    engine.process_release(CTRL_R)
    assert engine.is_pressed("ctrl") is False

    engine.process_press(ALT_GR)  # right Option
    assert engine.is_pressed("alt") is True
    assert engine.is_pressed("option") is True
    assert engine.is_pressed("right option") is True
    assert engine.is_pressed("left option") is False
    # Right Option must not masquerade as AltGr/right alt.
    assert engine.is_pressed("right alt") is False
    assert engine.is_pressed("alt gr") is False
    engine.process_release(ALT_GR)
    assert engine.is_pressed("option") is False

    engine.process_press(CMD_R)
    assert engine.is_pressed("windows") is True
    assert engine.is_pressed("cmd") is True
    assert engine.is_pressed("right windows") is True
    assert engine.is_pressed("left windows") is False
    engine.process_release(CMD_R)


def test_engine_is_pressed_main_keys():
    engine = HotkeyEngine()
    assert engine.is_pressed("h") is False
    engine.process_press(FakeKeyCode(vk=4, char="H"))
    assert engine.is_pressed("h") is True
    assert engine.is_pressed("H") is True
    engine.process_release(FakeKeyCode(vk=4))
    assert engine.is_pressed("h") is False

    engine.process_press(FakeKey("f9"))
    assert engine.is_pressed("f9") is True
    engine.process_release(FakeKey("f9"))
    assert engine.is_pressed("f9") is False

    engine.process_press(FakeKeyCode(char="<"))  # char-only fake
    assert engine.is_pressed("<") is True
    engine.process_release(FakeKeyCode(char="<"))


# ---------------------------------------------------------------------------
# Capture hooks / event attributes
# ---------------------------------------------------------------------------


def test_engine_hook_event_attributes_and_canonical_names():
    engine = HotkeyEngine(clock=lambda: 123.5)
    events = []
    engine.hook(events.append)

    engine.process_press(CTRL_L)
    engine.process_press(ALT_GR)  # right Option
    engine.process_press(FakeKeyCode(vk=101))
    engine.process_release(FakeKeyCode(vk=101))
    engine.process_release(ALT_GR)
    engine.process_release(CTRL_L)

    assert [e.name for e in events] == [
        "left ctrl",
        "right option",
        "f9",
        "f9",
        "right option",
        "left ctrl",
    ]
    assert [e.event_type for e in events] == [
        "down", "down", "down", "up", "up", "up",
    ]
    assert all(isinstance(e.scan_code, int) for e in events)
    f9_down = events[2]
    assert f9_down.scan_code == 101
    assert isinstance(f9_down.time, float) and f9_down.time == 123.5


def test_on_press_and_on_release_wrappers():
    engine = HotkeyEngine()
    downs, ups = [], []
    press_handle = engine.on_press(lambda e: downs.append(e.name))
    release_handle = engine.on_release(lambda e: ups.append(e.name))

    engine.process_press(F9)
    engine.process_release(F9)
    assert downs == ["f9"]
    assert ups == ["f9"]

    engine.unhook(press_handle)
    engine.unhook(release_handle)
    engine.process_press(F9)
    engine.process_release(F9)
    assert downs == ["f9"]
    assert ups == ["f9"]


def test_hotkey_capture_combo_with_engine_shim(monkeypatch):
    engine = HotkeyEngine()

    class _Shim:
        def hook(self, callback):
            return engine.hook(callback)

        def unhook(self, handle):
            engine.unhook(handle)

        def is_pressed(self, name):
            return engine.is_pressed(name)

    monkeypatch.setattr(hotkey_mod, "keyboard", _Shim())

    result = []
    errors = []

    def _run():
        try:
            result.append(hotkey_mod.capture_combo(timeout=2.0))
        except Exception as exc:  # pragma: no cover - diagnostic
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2.0
    while not engine._hooks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert engine._hooks, "capture hook was not installed"

    engine.process_press(CTRL_L)
    engine.process_press(ALT_L)
    engine.process_press(F9)
    engine.process_release(F9)
    engine.process_release(ALT_L)
    engine.process_release(CTRL_L)
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert errors == []
    assert result == ["ctrl+alt+f9"]
    assert not engine._hooks, "capture hook was not removed"


def test_hotkey_capture_right_option_is_alt_not_altgr(monkeypatch):
    engine = HotkeyEngine()

    class _Shim:
        def hook(self, callback):
            return engine.hook(callback)

        def unhook(self, handle):
            engine.unhook(handle)

        def is_pressed(self, name):
            return engine.is_pressed(name)

    monkeypatch.setattr(hotkey_mod, "keyboard", _Shim())

    result = []
    errors = []

    def _run():
        try:
            result.append(hotkey_mod.capture_combo(timeout=2.0))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2.0
    while not engine._hooks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert engine._hooks, "capture hook was not installed"

    engine.process_press(ALT_GR)  # pynput reports right Option as Key.alt_gr
    engine.process_press(H)
    engine.process_release(H)
    thread.join(timeout=3.0)
    assert errors == []
    assert result == ["alt+h"]


def test_hotkey_capture_escape_cancels_with_engine(monkeypatch):
    engine = HotkeyEngine()

    class _Shim:
        def hook(self, callback):
            return engine.hook(callback)

        def unhook(self, handle):
            engine.unhook(handle)

    monkeypatch.setattr(hotkey_mod, "keyboard", _Shim())

    result = []
    thread = threading.Thread(
        target=lambda: result.append(hotkey_mod.capture_combo(timeout=2.0)),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 2.0
    while not engine._hooks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert engine._hooks

    engine.process_press(FakeKey("esc"))
    thread.join(timeout=3.0)
    assert result == [None]


# ---------------------------------------------------------------------------
# Right Option / AltGr separation
# ---------------------------------------------------------------------------


def test_right_option_is_never_reported_as_altgr():
    engine = HotkeyEngine()
    names = []
    engine.hook(lambda e: names.append(e.name))

    for key in (ALT_R, ALT_GR, FakeKeyCode(vk=61)):
        engine.process_press(key)
        engine.process_release(key)

    assert names == ["right option"] * 6
    assert "alt gr" not in names
    assert "right alt" not in names

    assert hotkey_mod.HotkeyManager._is_altgr_key("right option") is False
    assert "right option" not in hotkey_mod._ALTGR_KEY_NAMES
    # Windows table stays intact.
    assert "right alt" in hotkey_mod._ALTGR_KEY_NAMES
    assert hotkey_mod.HotkeyManager._is_altgr_key("right alt") is True


# ---------------------------------------------------------------------------
# Removal / unhook isolation
# ---------------------------------------------------------------------------


def test_remove_hotkey_and_unhook_are_isolated():
    engine = HotkeyEngine()
    fired = []
    hook_events = []

    handle = engine.add_hotkey("ctrl+h", lambda: fired.append("h"))
    hook_handle = engine.hook(
        lambda e: hook_events.append((e.event_type, e.name))
    )
    assert callable(handle)
    assert callable(hook_handle)

    engine.process_press(CTRL_L)
    engine.process_press(H)
    engine.process_release(H)
    engine.process_release(CTRL_L)
    assert fired == ["h"]
    assert len(hook_events) == 4

    # Calling the removal handle removes only that hotkey.
    handle()
    engine.process_press(CTRL_L)
    engine.process_press(H)
    engine.process_release(H)
    engine.process_release(CTRL_L)
    assert fired == ["h"]
    assert len(hook_events) == 8

    # remove_hotkey by combo string works too.
    fired_j = []
    engine.add_hotkey("ctrl+j", lambda: fired_j.append(1))
    engine.remove_hotkey("ctrl+j")
    engine.process_press(CTRL_L)
    engine.process_press(FakeKeyCode(vk=38, char="j"))
    engine.process_release(FakeKeyCode(vk=38))
    engine.process_release(CTRL_L)
    assert fired_j == []

    # Unhooking the hook must not remove hotkeys, and vice versa.
    engine.add_hotkey("ctrl+k", lambda: fired.append("k"))
    engine.unhook(hook_handle)
    before = len(hook_events)
    engine.process_press(CTRL_L)
    engine.process_press(FakeKeyCode(vk=40, char="k"))
    engine.process_release(FakeKeyCode(vk=40))
    engine.process_release(CTRL_L)
    assert len(hook_events) == before
    assert fired[-1] == "k"


def test_remove_hotkey_by_string_removes_both_ptt_handlers():
    engine = HotkeyEngine()
    presses, releases = [], []
    engine.add_hotkey("ctrl+u", lambda: presses.append(1))
    engine.add_hotkey("ctrl+u", lambda: releases.append(1), trigger_on_release=True)

    engine.remove_hotkey("ctrl+u")
    engine.process_press(CTRL_L)
    engine.process_press(FakeKeyCode(vk=32, char="u"))
    engine.process_release(FakeKeyCode(vk=32))
    engine.process_release(CTRL_L)
    assert presses == [] and releases == []


def test_reset_state_clears_pressed_but_keeps_hotkeys():
    engine = HotkeyEngine()
    fired = []
    engine.add_hotkey("ctrl+h", lambda: fired.append(1))

    engine.process_press(CTRL_L)
    engine.process_press(H)
    assert fired == [1]
    assert engine.is_pressed("ctrl") is True

    engine.reset_state()
    assert engine.is_pressed("ctrl") is False
    assert engine.is_pressed("h") is False

    # Hotkey still works after reset (stale pressed state does not stick).
    engine.process_press(CTRL_L)
    engine.process_press(H)
    assert fired == [1, 1]


# ---------------------------------------------------------------------------
# Backend listener lifecycle with fake runtime
# ---------------------------------------------------------------------------


class _FakeRuntime:
    def __init__(self, engine):
        self.engine = engine
        self.alive = False
        self.start_count = 0
        self.stop_count = 0

    def start(self):
        self.alive = True
        self.start_count += 1

    def stop(self):
        self.alive = False
        self.stop_count += 1

    def is_alive(self):
        return self.alive


def test_listener_alive_false_then_true_with_fake_runtime():
    runtimes = []

    def factory(engine):
        runtime = _FakeRuntime(engine)
        runtimes.append(runtime)
        return runtime

    backend = DarwinBackend(runtime_factory=factory)
    assert backend.listener_alive() is False

    backend.add_hotkey("f9", lambda: None)
    assert len(runtimes) == 1
    assert runtimes[0].start_count == 1
    assert backend.listener_alive() is True

    # A second registration reuses the live runtime.
    backend.add_hotkey("ctrl+h", lambda: None)
    assert len(runtimes) == 1

    # Runtime death is reported and restart_listener creates a fresh one.
    runtimes[0].alive = False
    assert backend.listener_alive() is False
    assert backend.restart_listener() is True
    assert runtimes[0].stop_count == 1
    assert len(runtimes) == 2
    assert runtimes[1].alive is True
    assert backend.listener_alive() is True


def test_hook_starts_listener_and_restart_resets_state():
    runtimes = []

    def factory(engine):
        runtime = _FakeRuntime(engine)
        runtimes.append(runtime)
        return runtime

    backend = DarwinBackend(runtime_factory=factory)
    backend.engine.process_press(CTRL_L)
    assert backend.engine.is_pressed("ctrl") is True

    backend.hook(lambda e: None)
    assert backend.listener_alive() is True
    backend.restart_listener()
    # State reset on both the old engine and the new listener lifecycle.
    assert backend.engine.is_pressed("ctrl") is False
    assert runtimes[0].stop_count == 1
    assert runtimes[1].start_count == 1


def test_invalid_hotkey_does_not_start_runtime():
    runtimes = []

    def factory(engine):
        runtime = _FakeRuntime(engine)
        runtimes.append(runtime)
        return runtime

    backend = DarwinBackend(runtime_factory=factory)
    with pytest.raises(ValueError):
        backend.add_hotkey("ctrl+bogus", lambda: None)
    assert runtimes == []
    assert backend.listener_alive() is False


def test_module_level_listener_alive_uses_default_backend():
    runtimes = []

    def factory(engine):
        runtime = _FakeRuntime(engine)
        runtimes.append(runtime)
        return runtime

    backend = DarwinBackend(runtime_factory=factory)
    hd.set_default_backend(backend)
    try:
        assert hd.listener_alive() is False
        hd.hook(lambda e: None)
        assert hd.listener_alive() is True
        assert hd.is_pressed("ctrl") is False
        hd.reset_state()
        hd.unhook(SimpleNamespace(_hook_id=999))  # idempotent no-op
    finally:
        hd.set_default_backend(None)
    assert hd.listener_alive() is False


# ---------------------------------------------------------------------------
# hotkey.py option alias tables and simulated Darwin behaviour
# ---------------------------------------------------------------------------


def test_option_alias_tables_in_hotkey_module():
    assert hotkey_mod._normalize_token("option") == "alt"
    assert hotkey_mod._normalize_token("Left Option") == "left alt"
    assert hotkey_mod._normalize_token("RIGHT OPTION") == "right alt"

    assert hotkey_mod._combo_modifiers("option+space") == {"alt"}
    assert hotkey_mod._combo_modifiers("left option+space") == {"alt"}
    assert hotkey_mod._combo_modifiers("right option+space") == {"alt"}
    assert hotkey_mod._combo_candidates("option+space") == ["alt+space"]
    assert hotkey_mod._combo_candidates("left option+space") == [
        "left alt+space"
    ]

    assert hotkey_mod._capture_base_name("option") == "alt"
    assert hotkey_mod._capture_base_name("left option") == "alt"
    assert hotkey_mod._capture_base_name("right option") == "alt"

    for name in ("option", "left option", "right option"):
        assert name in hotkey_mod._CAPTURE_MODIFIERS
        assert hotkey_mod._MODIFIER_BASE_NAMES[name] == "alt"

    alt_probes = hotkey_mod._PRESSED_MODIFIER_KEYS["alt"]
    for name in (
        "option",
        "left option",
        "right option",
        "right alt",
        "alt gr",
    ):
        assert name in alt_probes


def test_simulated_darwin_skips_altgr_clean_tap(monkeypatch, caplog):
    monkeypatch.setattr(hotkey_mod, "IS_DARWIN", True)
    monkeypatch.setattr(hotkey_mod, "_altgr_darwin_notice_logged", False)
    hook_mock = MagicMock()
    monkeypatch.setattr(hotkey_mod.keyboard, "hook", hook_mock)

    mgr = hotkey_mod.HotkeyManager(combos=["alt_gr"])
    with caplog.at_level(logging.INFO):
        first = mgr._register_altgr_tap()
        second = mgr._register_altgr_tap()

    assert first == (False, "", None)
    assert second == (False, "", None)
    hook_mock.assert_not_called()
    notices = [
        record.message
        for record in caplog.records
        if "AltGr clean-tap" in record.message
    ]
    assert len(notices) == 1


def test_simulated_darwin_listener_alive_and_refresh_use_backend_hooks(monkeypatch):
    monkeypatch.setattr(hotkey_mod, "IS_DARWIN", True)
    calls = []
    fake_keyboard = SimpleNamespace(
        listener_alive=lambda: True,
        restart_listener=lambda: calls.append("restart"),
        reset_state=lambda: calls.append("reset"),
        # Poison the Windows-only attribute to prove it is not consulted.
        _listener=SimpleNamespace(
            is_alive=lambda: (_ for _ in ()).throw(AssertionError("_listener used"))
        ),
    )
    monkeypatch.setattr(hotkey_mod, "keyboard", fake_keyboard)

    mgr = hotkey_mod.HotkeyManager(combos=["f9"])
    assert mgr._keyboard_listener_alive() is True

    # Healthy listener: refresh resets state without restarting.
    mgr._refresh_keyboard_hook()
    assert calls == ["reset"]

    # Dead listener: refresh restarts the backend listener.
    calls.clear()
    fake_keyboard.listener_alive = lambda: False
    assert mgr._keyboard_listener_alive() is False
    mgr._refresh_keyboard_hook()
    assert calls == ["restart"]


def test_simulated_darwin_refresh_skips_reset_while_keys_or_ptt_active(monkeypatch):
    monkeypatch.setattr(hotkey_mod, "IS_DARWIN", True)
    calls = []
    pressed = {"ctrl"}
    fake_keyboard = SimpleNamespace(
        listener_alive=lambda: True,
        restart_listener=lambda: calls.append("restart"),
        reset_state=lambda: calls.append("reset"),
        is_pressed=lambda name: name in pressed,
    )
    monkeypatch.setattr(hotkey_mod, "keyboard", fake_keyboard)

    mgr = hotkey_mod.HotkeyManager(combos=["f9"])
    # A modifier key is held: skip reset_state so the release is not lost.
    mgr._refresh_keyboard_hook()
    assert calls == []

    pressed.clear()
    mgr._ptt_active = True
    mgr._refresh_keyboard_hook()
    assert calls == []

    mgr._ptt_active = False
    mgr._refresh_keyboard_hook()
    assert calls == ["reset"]


def test_darwin_permission_helpers_non_darwin_defaults():
    # On non-macOS (and when PyObjC is unavailable) helpers are safe no-ops.
    assert hotkey_mod.ensure_accessibility() is True
    assert hotkey_mod.ensure_input_monitoring() is True
    assert isinstance(hotkey_mod.permission_hint(), str)


def test_simulated_darwin_permission_helpers_are_best_effort(monkeypatch):
    monkeypatch.setattr(hotkey_mod, "IS_DARWIN", True)
    # PyObjC is not installed on the Windows dev box: unavailable -> True,
    # and the hint explains both macOS permissions.
    assert hotkey_mod.ensure_accessibility() is True
    assert hotkey_mod.ensure_input_monitoring() is True
    hint = hotkey_mod.permission_hint()
    assert "Accessibility" in hint
    assert "Input Monitoring" in hint


def test_manager_integration_with_darwin_engine(monkeypatch):
    """HotkeyManager registers/press/release against the darwin engine."""
    engine = HotkeyEngine()

    class _Shim:
        def add_hotkey(self, combo, callback, suppress=False, trigger_on_release=False):
            return engine.add_hotkey(
                combo,
                callback,
                suppress=suppress,
                trigger_on_release=trigger_on_release,
            )

        def remove_hotkey(self, handle_or_combo):
            engine.remove_hotkey(handle_or_combo)

        def hook(self, callback):
            return engine.hook(callback)

        def unhook(self, handle):
            engine.unhook(handle)

        def is_pressed(self, name):
            return engine.is_pressed(name)

    monkeypatch.setattr(hotkey_mod, "keyboard", _Shim())
    monkeypatch.setattr(
        hotkey_mod.HotkeyManager, "start_health_check", lambda self: None
    )
    monkeypatch.setattr(
        hotkey_mod.HotkeyManager,
        "register_session_notifications",
        lambda self: None,
    )
    monkeypatch.setattr(hotkey_mod, "RETRY_DELAY", 0)
    monkeypatch.setattr(hotkey_mod, "MAX_RETRIES", 1)

    toggles, presses, releases = [], [], []
    mgr = hotkey_mod.HotkeyManager(
        combos=["ctrl+shift+y"], ptt_combo="ctrl+space"
    )
    try:
        assert mgr.register(
            lambda: toggles.append(1),
            on_ptt_press=lambda: presses.append(1),
            on_ptt_release=lambda: releases.append(1),
        ) is True

        engine.process_press(CTRL_L)
        engine.process_press(SHIFT_L)
        engine.process_press(FakeKeyCode(vk=16, char="y"))
        assert toggles == [1]
        engine.process_release(FakeKeyCode(vk=16))
        engine.process_release(SHIFT_L)

        engine.process_press(SPACE)
        assert presses == [1] and releases == []
        engine.process_release(SPACE)
        assert releases == [1]

        # Extra modifier rejected by both engine and manager checks.
        engine.process_press(ALT_L)
        engine.process_press(FakeKeyCode(vk=16, char="y"))
        engine.process_release(FakeKeyCode(vk=16))
        assert toggles == [1]
        engine.process_release(ALT_L)
    finally:
        mgr.unregister()
        engine.process_release(CTRL_L)
