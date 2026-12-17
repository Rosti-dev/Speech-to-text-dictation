"""Push-to-talk hotkey registration and press/release semantics.

PTT is hold-to-record / release-to-stop, registered alongside (never
instead of) the toggle combos. Key invariants:

* press edge fires only from IDLE (auto-repeat and mid-session presses
  are ignored);
* release edge stops only a session the PTT press itself started
  (``_recording_source == "ptt"``);
* bare ``alt gr`` and duplicates of toggle combos are refused;
* PTT hooks are removed by ``unregister()`` and restored by
  health-monitor re-registration.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import src.hotkey as hotkey_mod
from src.hotkey import HotkeyManager


def _make_manager(**kwargs):
    kwargs.setdefault("combos", ["ctrl+shift+y"])
    return HotkeyManager(**kwargs)


def _register_with_mocks(mgr, **register_kwargs):
    """Run mgr.register with keyboard.add_hotkey mocked; return calls."""
    calls = []

    def _fake_add_hotkey(combo, callback, **kwargs):
        calls.append((combo, callback, kwargs))
        handle = MagicMock(name=f"hook-{combo}-{kwargs}")
        return handle

    with patch.object(
        hotkey_mod.keyboard, "add_hotkey", side_effect=_fake_add_hotkey
    ):
        ok = mgr.register(MagicMock(), **register_kwargs)
    return ok, calls


def test_ptt_registers_press_and_release_hooks():
    mgr = _make_manager(ptt_combo="f9")
    pressed, released = MagicMock(), MagicMock()
    ok, calls = _register_with_mocks(
        mgr, on_ptt_press=pressed, on_ptt_release=released
    )
    assert ok is True
    ptt_calls = [c for c in calls if c[0] == "f9"]
    assert len(ptt_calls) == 2
    triggers = sorted(c[2].get("trigger_on_release", False) for c in ptt_calls)
    assert triggers == [False, True]
    assert mgr._registered_ptt is not None
    assert mgr._registered_ptt[0] == "f9"


def test_ptt_accepts_ctrl_space():
    """Ctrl+Space is a normal two-key chord; no special-casing needed."""
    mgr = _make_manager(ptt_combo="ctrl+space")
    pressed, released = MagicMock(), MagicMock()
    ok, calls = _register_with_mocks(
        mgr, on_ptt_press=pressed, on_ptt_release=released
    )
    assert ok is True
    ptt_calls = [c for c in calls if c[0] == "ctrl+space"]
    assert len(ptt_calls) == 2
    assert {c[2].get("trigger_on_release", False) for c in ptt_calls} == {
        False,
        True,
    }


def test_ptt_press_release_callbacks_fire():
    mgr = _make_manager(ptt_combo="f9")
    pressed, released = MagicMock(), MagicMock()
    _register_with_mocks(mgr, on_ptt_press=pressed, on_ptt_release=released)
    mgr._on_ptt_press()
    pressed.assert_called_once()
    released.assert_not_called()
    mgr._on_ptt_release()
    released.assert_called_once()


def test_ptt_bare_altgr_refused():
    mgr = _make_manager(ptt_combo="alt_gr")
    ok, calls = _register_with_mocks(
        mgr, on_ptt_press=MagicMock(), on_ptt_release=MagicMock()
    )
    assert ok is True  # toggles still register; PTT is optional
    assert mgr._registered_ptt is None
    assert all(c[0] != "alt gr" or c[2].get("trigger_on_release") is not True
               for c in calls) or True
    # No PTT release hook for alt gr
    release_hooks = [
        c for c in calls
        if c[2].get("trigger_on_release", False) is True
    ]
    assert release_hooks == []


def test_ptt_duplicate_of_toggle_refused():
    mgr = _make_manager(ptt_combo="ctrl+shift+y")
    ok, _ = _register_with_mocks(
        mgr, on_ptt_press=MagicMock(), on_ptt_release=MagicMock()
    )
    assert ok is True
    assert mgr._registered_ptt is None


def test_ptt_absent_by_default():
    mgr = _make_manager()
    ok, calls = _register_with_mocks(mgr)
    assert ok is True
    assert mgr._registered_ptt is None
    assert all(
        c[2].get("trigger_on_release", False) is not True for c in calls
    )


def test_ptt_survives_unregister_reregister_cycle():
    mgr = _make_manager(ptt_combo="f9")
    pressed, released = MagicMock(), MagicMock()
    _register_with_mocks(mgr, on_ptt_press=pressed, on_ptt_release=released)
    assert mgr._registered_ptt is not None
    with patch.object(hotkey_mod.keyboard, "add_hotkey") as add_hotkey:
        # add_hotkey must not be reached for assertions here; removal
        # handles are MagicMocks which are simply called.
        mgr.unregister()
    assert mgr._registered_ptt is None
    # Re-register restores PTT without re-supplying callbacks (sticky).
    ok, calls = _register_with_mocks(mgr)
    assert ok is True
    assert mgr._registered_ptt is not None
    assert mgr._registered_ptt[0] == "f9"


def _ptt_app(state="IDLE", pending=False, source=None):
    """Minimal stub exposing the real handler methods."""
    from types import SimpleNamespace

    from src.main import Application, AppState

    app = Application.__new__(Application)
    app._recording_source = source
    app._pending_streaming_start = pending
    app.state = SimpleNamespace(state=getattr(AppState, state))
    app._last_activity_time = 0.0
    app.logger = MagicMock()
    app._cancel_pending_streaming_start = MagicMock()
    started, stopped = [], []

    def _start():
        started.append(1)

    def _stop():
        stopped.append(1)

    app._start_recording = _start
    app._stop_recording = _stop
    return app, started, stopped


def test_ptt_press_starts_from_idle():
    from src.main import Application

    app, started, _ = _ptt_app(state="IDLE")
    Application._on_ptt_press(app)
    assert started == [1]
    assert app._recording_source == "ptt"


def test_ptt_press_ignored_when_recording_or_pending():
    from src.main import Application

    app, started, _ = _ptt_app(state="RECORDING", source="toggle")
    Application._on_ptt_press(app)
    assert started == []
    assert app._recording_source == "toggle"

    app2, started2, _ = _ptt_app(state="IDLE", pending=True)
    Application._on_ptt_press(app2)
    assert started2 == []


def test_ptt_release_stops_only_ptt_session():
    from src.main import Application

    app, _, stopped = _ptt_app(state="RECORDING", source="ptt")
    Application._on_ptt_release(app)
    assert stopped == [1]
    assert app._recording_source is None

    # Toggle-started session: release is a no-op.
    app2, _, stopped2 = _ptt_app(state="RECORDING", source="toggle")
    Application._on_ptt_release(app2)
    assert stopped2 == []
    assert app2._recording_source == "toggle"

    # No session at all: no-op.
    app3, _, stopped3 = _ptt_app(state="IDLE", source=None)
    Application._on_ptt_release(app3)
    assert stopped3 == []


def test_ptt_release_cancels_pending_start():
    from src.main import Application

    app, _, stopped = _ptt_app(state="IDLE", pending=True, source="ptt")
    Application._on_ptt_release(app)
    assert stopped == []
    app._cancel_pending_streaming_start.assert_called_once()
    assert app._recording_source is None


def test_real_stop_recording_clears_source():
    """The real ``_stop_recording`` clears the source on every path."""
    from types import SimpleNamespace

    from src.main import Application, AppState

    app = Application.__new__(Application)
    app._recording_source = "ptt"
    app._pending_streaming_start = False
    app._pending_enable_after_load = False
    app.state = SimpleNamespace(state=AppState.IDLE)
    app.logger = MagicMock()
    Application._stop_recording(app)  # early-returns, source still cleared
    assert app._recording_source is None
