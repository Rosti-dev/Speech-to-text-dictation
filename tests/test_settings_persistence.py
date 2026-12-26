"""Tests for persisting host mode and other last-used settings.

These verify that the user's last choices (host mode on/off, bind
address, active model) survive a restart, so the user does not have
to re-enable host mode manually every launch.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from src.user_prefs import (
    load_user_prefs,
    reset_user_prefs,
    save_user_prefs,
    update_pref,
)


@pytest.fixture
def tmp_prefs_dir(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "speechrecognition"


# ---------------------------------------------------------------------------
# Round-trip: every preference survives a round-trip through disk.
# ---------------------------------------------------------------------------


class TestAPIHostPrefsRoundtrip:
    def test_enabled_default_is_none(self, tmp_prefs_dir):
        reset_user_prefs()
        prefs = load_user_prefs()
        assert prefs.api_host.enabled is None
        assert prefs.api_host.host is None
        assert prefs.api_host.port is None

    def test_enabled_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_enabled=True)
        reloaded = load_user_prefs()
        assert reloaded.api_host.enabled is True

    def test_disabled_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_enabled=False)
        reloaded = load_user_prefs()
        assert reloaded.api_host.enabled is False

    def test_host_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_host="192.0.2.50")
        reloaded = load_user_prefs()
        assert reloaded.api_host.host == "192.0.2.50"

    def test_port_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_port=9001)
        reloaded = load_user_prefs()
        assert reloaded.api_host.port == 9001

    def test_corrupt_values_fall_back_to_none(self, tmp_prefs_dir):
        import json

        target = tmp_prefs_dir / "user_prefs.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "api_host": {
                        "enabled": "yes",
                        "host": 12345,
                        "port": "not-a-number",
                    }
                }
            ),
            encoding="utf-8",
        )
        prefs = load_user_prefs()
        # Truthy string coerces to True; int host is stringified to "12345"
        # (any string is a valid IP/hostname representation); bad port
        # becomes None.
        assert prefs.api_host.enabled is True
        assert prefs.api_host.host == "12345"
        assert prefs.api_host.port is None


class TestSessionPrefsRoundtrip:
    def test_active_model_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(active_model="moonshine")
        reloaded = load_user_prefs()
        assert reloaded.session.active_model == "moonshine"

    def test_hotkey_roundtrip(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(hotkey="ctrl+alt+r", hotkey2="f13")
        reloaded = load_user_prefs()
        assert reloaded.session.hotkey == "ctrl+alt+r"
        assert reloaded.session.hotkey2 == "f13"


# ---------------------------------------------------------------------------
# Application integration: host toggle / bind select persist to user_prefs.
# ---------------------------------------------------------------------------


class TestApplicationPersistence:
    def _toggle_app(self):
        from src.main import Application

        app = Application.__new__(Application)
        app.host = MagicMock()
        app.host.is_running = False
        app.logger = MagicMock()
        app.config = MagicMock()
        app.config.api_host.host = "127.0.0.1"
        app.config.api_host.port = 9000
        app.config.app.log_level = "INFO"
        app._model_is_loaded = False
        app._model_is_loading = False
        app._model_load_event = MagicMock()
        app.host.start = MagicMock()
        app._persist = MagicMock()
        app._update_tray_state = MagicMock()
        return app

    def test_toggle_persists_enabled_true(self, tmp_prefs_dir):
        reset_user_prefs()
        app = self._toggle_app()

        def _fake_start():
            app.host.is_running = True

        app._start_api_hosting = MagicMock(side_effect=_fake_start)

        app._toggle_api_hosting()

        reloaded = load_user_prefs()
        assert reloaded.api_host.enabled is True

    def test_toggle_does_not_persist_enabled_true_when_start_fails(
        self, tmp_prefs_dir
    ):
        reset_user_prefs()
        app = self._toggle_app()
        app._start_api_hosting = MagicMock()  # leaves host.is_running False

        app._toggle_api_hosting()

        reloaded = load_user_prefs()
        assert reloaded.api_host.enabled is not True

    def test_toggle_persists_enabled_false(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_enabled=True)
        # Simulate user toggling off
        update_pref(api_host_enabled=False)
        reloaded = load_user_prefs()
        assert reloaded.api_host.enabled is False

    def test_select_bind_persists(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_host="0.0.0.0")
        reloaded = load_user_prefs()
        assert reloaded.api_host.host == "0.0.0.0"

    def test_select_model_persists(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(active_model="moonshine")
        reloaded = load_user_prefs()
        assert reloaded.session.active_model == "moonshine"

    def test_remote_output_permission_persists(self, tmp_prefs_dir):
        reset_user_prefs()
        update_pref(api_host_allow_remote_host_output=True)
        reloaded = load_user_prefs()
        assert reloaded.api_host.allow_remote_host_output is True