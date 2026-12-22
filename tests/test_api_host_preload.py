"""Regression: enabling API hosting must always preload the ASR model.

A remote client cannot trigger the initial model load on its own: while the
host has no model, ``/health`` reports ``model_loaded=false`` (so the paired
client refuses to send audio) and the host's ``/asr`` rejects requests with
503 ``model_not_ready``. Waiting for a "first request to load it" therefore
deadlocks every client until someone loads the model locally.

Host mode is an explicit statement of intent to serve remote dictation, so
``_start_api_hosting`` preloads unconditionally, independent of the
local-only "Load model on startup" preference. These tests use a bare
Application with mocked collaborators and never import torch/NeMo, so they
are safe to run while the live host app is running.
"""

from __future__ import annotations

import inspect
from unittest.mock import MagicMock

from src.main import Application


def _make_app(*, model_loaded: bool = False, model_loading: bool = False) -> Application:
    app = Application.__new__(Application)
    app.config = MagicMock()
    app.config.api_host.host = "0.0.0.0"
    app.config.api_host.port = 9000
    app.config.api_host.admin_port = 9001
    app.config.app.log_level = "INFO"
    app.host = MagicMock()
    app.host.endpoint = "https://0.0.0.0:9000"
    app.transcription = MagicMock()
    app.logger = MagicMock()
    app._show_pairing_error_dialog = MagicMock()
    app._model_is_loaded = model_loaded
    app._model_is_loading = model_loading
    app._load_model_background = MagicMock()
    app._persist = MagicMock()
    app._update_tray_state = MagicMock()
    return app


def test_start_api_hosting_preloads_even_when_local_startup_load_is_off():
    """Hosting preloads regardless of the load-on-startup preference.

    This is the exact regression that stranded the laptop client: startup
    used to pass ``preload_model=self._load_model_on_startup`` (False), so
    the host came up with no model and no client could load it.
    """
    app = _make_app()
    app._load_model_on_startup = False

    app._start_api_hosting()

    app.host.start.assert_called_once()
    app._load_model_background.assert_called_once_with()


def test_start_api_hosting_has_no_lazy_preload_switch():
    """Guard against reintroducing a way to start a host without preloading."""
    params = inspect.signature(Application._start_api_hosting).parameters
    assert "preload_model" not in params


def test_start_api_hosting_does_not_stack_a_second_load():
    """An already-loaded or already-loading model is not loaded twice."""
    for loaded, loading in ((True, False), (False, True)):
        app = _make_app(model_loaded=loaded, model_loading=loading)
        app._start_api_hosting()
        app._load_model_background.assert_not_called()
