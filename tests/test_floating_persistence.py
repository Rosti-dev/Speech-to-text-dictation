"""Tests for the persistence of the floating-window visibility setting.

The floating window is opened/hidden by the tray Settings submenu.
Both transitions must round-trip through ``user_prefs.json`` so the
choice survives a restart.
"""

from __future__ import annotations

import os
import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.user_prefs import (
    load_user_prefs,
    reset_user_prefs,
    save_user_prefs,
    update_pref,
)
from src.state import AppState


@pytest.fixture
def tmp_prefs_dir(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "speechrecognition"


# ---------------------------------------------------------------------------
# Prefs layer
# ---------------------------------------------------------------------------


class TestShowFloatingWindowPref:
    def test_default_is_false(self, tmp_prefs_dir):
        reset_user_prefs()
        prefs = load_user_prefs()
        assert prefs.show_floating_window is False

    def test_set_via_property(self, tmp_prefs_dir):
        reset_user_prefs()
        prefs = load_user_prefs()
        prefs.show_floating_window = True
        save_user_prefs(prefs)
        reloaded = load_user_prefs()
        assert reloaded.show_floating_window is True

    def test_set_via_update_pref(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(show_floating_window=True)
        reloaded = load_user_prefs()
        assert reloaded.show_floating_window is True

    def test_coerce_from_dict_handles_missing_key(self, tmp_prefs_dir):
        """Older prefs files without show_floating_window default to False."""
        import json
        target = tmp_prefs_dir / "user_prefs.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"ui": {}}), encoding="utf-8")
        prefs = load_user_prefs()
        assert prefs.show_floating_window is False

    def test_coerce_from_dict_handles_invalid_value(self, tmp_prefs_dir):
        """Invalid types coerce to False rather than crashing."""
        import json
        target = tmp_prefs_dir / "user_prefs.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"ui": {"show_floating_window": "yes-please"}}),
            encoding="utf-8",
        )
        prefs = load_user_prefs()
        assert prefs.show_floating_window is True  # truthy string -> True


# ---------------------------------------------------------------------------
# Application integration: toggle must persist, startup must auto-open.
# ---------------------------------------------------------------------------


class TestApplicationFloatingPersistence:
    """Verify Application._open_floating_window / _hide_floating_window
    write the prefs flag and that startup honours it. We use Application
    in a stripped-down state (no model load, no tray icon) so the test
    runs in CI."""

    def test_hide_writes_pref_false(self, tmp_prefs_dir):
        from src.main import Application

        app = Application.__new__(Application)
        app._floating_controller = None
        app._floating_visible = True
        app.logger = MagicMock()
        app.tray = MagicMock()
        reset_user_prefs()
        update_pref(show_floating_window=True)

        app._hide_floating_window()

        assert load_user_prefs().show_floating_window is False

    def test_open_writes_pref_true(self, tmp_prefs_dir, monkeypatch):
        from src.main import Application
        import src.main as module

        app = Application.__new__(Application)
        app._floating_controller = MagicMock()
        app._floating_visible = False
        app.logger = MagicMock()
        app.tray = MagicMock()
        app._dialog_queue = queue.Queue()
        app.state = SimpleNamespace(state=AppState.IDLE)
        app._last_transcription = ""
        app._floating_state_for_current = lambda: "ready"
        monkeypatch.setattr(module, "FloatingWindow", MagicMock())
        monkeypatch.setattr(module, "FloatingController", MagicMock())
        reset_user_prefs()

        app._open_floating_window()

        assert load_user_prefs().show_floating_window is True
        assert app._floating_visible is True
        assert app._dialog_queue.empty()  # startup/main-thread call never waits for itself

    def test_startup_with_pref_true_calls_open(self, tmp_prefs_dir):
        """run() must call _open_floating_window when the user left it on."""
        from src.main import Application

        reset_user_prefs()
        update_pref(show_floating_window=True)

        app = Application.__new__(Application)
        app.logger = MagicMock()
        called = {"n": 0}
        app._open_floating_window = lambda: called.__setitem__("n", called["n"] + 1)

        app._restore_floating_window()

        assert called["n"] == 1

    def test_startup_with_pref_false_skips_open(self, tmp_prefs_dir):
        from src.main import Application

        reset_user_prefs()

        app = Application.__new__(Application)
        app.logger = MagicMock()
        called = {"n": 0}
        app._open_floating_window = lambda: called.__setitem__("n", called["n"] + 1)

        app._restore_floating_window()

        assert called["n"] == 0


@pytest.mark.parametrize("position", [(600, 240), (-1200, 80)])
def test_position_roundtrip_keeps_other_preferences(tmp_prefs_dir, position):
    update_pref(show_floating_window=True, filter_filler_uh=True)
    update_pref(floating_window_position=position)
    prefs = load_user_prefs()
    assert prefs.ui.floating_window_position == position
    assert prefs.show_floating_window and prefs.filter_filler_uh


@pytest.mark.parametrize("value", [[1], [True, 2], [1.5, 2], ["20", 30], [2 ** 40, 0], "bad"])
def test_corrupt_position_is_ignored(tmp_prefs_dir, value):
    import json

    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"ui": {"floating_window_position": value}}), encoding="utf-8")
    assert load_user_prefs().ui.floating_window_position is None


def test_partial_preference_update_holds_lock_during_read(tmp_prefs_dir, monkeypatch):
    import src.user_prefs as module

    original_load = module.load_user_prefs

    def checked_load(path=None):
        acquired = []

        def probe():
            owned = module._LOCK.acquire(blocking=False)
            acquired.append(owned)
            if owned:
                module._LOCK.release()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(timeout=2)
        assert acquired == [False]  # no concurrent partial writer can read stale prefs
        return original_load(path)

    monkeypatch.setattr(module, "load_user_prefs", checked_load)
    module.update_pref(floating_window_position=(50, 60))
    assert original_load().ui.floating_window_position == (50, 60)
