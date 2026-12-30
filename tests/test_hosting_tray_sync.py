"""Tray menu must not go stale across hosting start/stop.

Regression for the "icon is orange (hosting) but the menu says Turn on..."
bug: the pystray menu items are evaluated when the menu is built, while
``tray.set_state`` only swaps the icon image.  Starting hosting during
startup restore (or via the pairing dialog) changed the icon but left the
"Turn on..." entry cached; clicking it then toggled the live server OFF.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from src.main import AppState, Application, LoadState


def _app(*, hosting: bool = False, loaded: bool = True) -> Application:
    app = Application.__new__(Application)
    app.host = MagicMock()
    app.host.is_running = hosting

    def _fake_start(**_kwargs):
        app.host.is_running = True

    def _fake_stop():
        app.host.is_running = False

    app.host.start = MagicMock(side_effect=_fake_start)
    app.host.stop = MagicMock(side_effect=_fake_stop)
    app.host.endpoint = "https://0.0.0.0:9000"

    app.tray = MagicMock()
    app.logger = MagicMock()
    app.config = MagicMock()
    app.config.model.active = "parakeet"
    app.config.api_host.host = "0.0.0.0"
    app.config.api_host.port = 9000
    app.config.api_host.admin_port = 9001
    app.config.app.log_level = "INFO"
    app.state = MagicMock()
    app.state.state = AppState.IDLE
    app._load_state = LoadState.IDLE
    app._load_state_lock = threading.Lock()
    app._model_is_loaded = loaded
    app._client_is_connecting = False
    app._client_host_loading = False
    app._last_client_connect_error = None
    app._last_error_time = 0.0
    app._update_floating_state = MagicMock()
    app._persist = MagicMock()
    app._apply_remote_host_output_pref = MagicMock(return_value=True)
    app.transcription = MagicMock()
    app._model_load_event = MagicMock()
    # Simulate the menu built by tray.start() while hosting was still off
    # (the hosting restore happens later in Application.run()).
    app._tray_menu_hosting_state = hosting
    return app


def test_start_and_stop_hosting_rebuild_tray_menu() -> None:
    app = _app(hosting=False)

    # Unchanged state: no pointless menu rebuild.
    app._update_tray_state()
    app.tray.update_menu.assert_not_called()

    # Startup restore (or pairing-dialog auto-enable / tray toggle): the
    # icon flips to orange and the menu must be rebuilt so it reads
    # "Turn off" instead of the stale "Turn on...".
    app._start_api_hosting()
    app.tray.update_menu.assert_called_once()
    assert app._tray_menu_hosting_state is True
    app.tray.set_state.assert_called_with("api_hosting")

    # Repeated state updates must not rebuild again.
    app.tray.update_menu.reset_mock()
    app._update_tray_state()
    app._update_tray_state()
    app.tray.update_menu.assert_not_called()

    # Stopping hosting rebuilds once more ("Turn on..." returns).
    app._stop_api_hosting()
    app.tray.update_menu.assert_called_once()
    assert app._tray_menu_hosting_state is False


def test_menu_sync_runs_before_loading_early_return() -> None:
    app = _app(hosting=True, loaded=False)
    app._load_state = LoadState.LOADING
    app._tray_menu_hosting_state = False

    app._update_tray_state()

    # The loading branch returns early, but the hosting label must still
    # be refreshed.
    app.tray.update_menu.assert_called_once()
    assert app._tray_menu_hosting_state is True


def test_failed_menu_rebuild_is_retried() -> None:
    app = _app(hosting=False)
    app.tray.update_menu.side_effect = RuntimeError("transient menu failure")
    app.host.is_running = True

    app._update_tray_state()  # must not raise
    assert app._tray_menu_hosting_state is False

    app.tray.update_menu.side_effect = None
    app._update_tray_state()
    app.tray.update_menu.assert_called()
    assert app._tray_menu_hosting_state is True


def test_background_sync_defers_menu_rebuild_to_main_thread() -> None:
    app = _app(hosting=False)
    app.host.is_running = True

    worker = threading.Thread(target=app._sync_tray_menu_hosting_state)
    worker.start()
    worker.join()

    # Native menu rebuilds must not run on worker/liveness threads.
    app.tray.update_menu.assert_not_called()
    assert app._tray_menu_hosting_pending is True

    app._flush_tray_menu_hosting_sync()
    app.tray.update_menu.assert_called_once()
    assert app._tray_menu_hosting_state is True
    assert app._tray_menu_hosting_pending is None


def test_sync_is_safe_on_partial_test_stubs() -> None:
    app = Application.__new__(Application)
    app.logger = MagicMock()
    # No tray/host attributes at all.
    app._sync_tray_menu_hosting_state()
