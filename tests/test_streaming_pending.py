"""Streaming pending-start lifecycle: idempotence and cancellation.

Starting a streaming session while the model loads defers capture to a
background waiter. These tests pin the two properties users depend on:

* pressing record twice does not stack two waiters;
* pressing stop during the wait cancels cleanly without starting.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.main import Application, AppState


def _pending_app(*, loaded=False, loading=True):
    app = Application.__new__(Application)
    app._pending_streaming_start = False
    app._pending_streaming_cancel_event = threading.Event()
    app._pending_streaming_thread = None
    app._model_is_loaded = loaded
    app._model_is_loading = loading
    app.state = SimpleNamespace(
        state=AppState.IDLE,
        transition=MagicMock(return_value=True),
    )
    app.audio = MagicMock()
    app.logger = MagicMock()
    app._update_tray_state = MagicMock()
    app._load_model_background = MagicMock()
    return app


def _stop_waiter(app, timeout=5.0):
    thread = app._pending_streaming_thread
    if thread is not None:
        app._pending_streaming_cancel_event.set()
        thread.join(timeout=timeout)


def test_begin_pending_start_is_idempotent():
    app = _pending_app()
    try:
        Application._begin_pending_streaming_start(app)
        first = app._pending_streaming_thread
        assert first is not None and first.is_alive()
        Application._begin_pending_streaming_start(app)
        assert app._pending_streaming_thread is first
        assert app._pending_streaming_start is True
    finally:
        _stop_waiter(app)


def test_pending_start_cancel_never_records():
    app = _pending_app()
    try:
        Application._begin_pending_streaming_start(app)
        assert app._pending_streaming_start is True
        app._pending_streaming_cancel_event.set()
        app._pending_streaming_thread.join(timeout=5.0)
        assert not app._pending_streaming_thread.is_alive()
        assert app._pending_streaming_start is False
        app.audio.start.assert_not_called()
        app.state.transition.assert_not_called()
    finally:
        _stop_waiter(app)


def test_cancel_pending_start_is_safe_when_idle():
    app = _pending_app()
    # Must be a no-op, never raise, when nothing is pending.
    Application._cancel_pending_streaming_start(app)
    assert app._pending_streaming_start is False


# ---------------------------------------------------------------------------
# Offline dictation: a host that is DOWN must never block recording
# ---------------------------------------------------------------------------


def _offline_start_app(*, host_loading: bool):
    app = _pending_app(loaded=False, loading=False)
    app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
    app._client_host_loading = host_loading
    app._is_streaming_mode_enabled = lambda: True
    app._update_active_api_endpoint_output_destination = MagicMock()
    app._begin_pending_streaming_start = MagicMock()
    app._pending_enable_after_load = False
    app.vad = MagicMock()
    app.tray = MagicMock()
    app._recording_source = None
    return app


def test_streaming_start_offline_falls_back_to_batch_recording():
    """Host unreachable + streaming mode: the mic must open anyway
    (batch capture), not wait for the host. On stop the recording is
    queued in the outbox for delivery when the host returns."""
    app = _offline_start_app(host_loading=False)

    Application._start_recording(app)

    app._begin_pending_streaming_start.assert_not_called()
    app.audio.start.assert_called_once()
    app.state.transition.assert_called_once_with(AppState.RECORDING)


def test_streaming_start_still_waits_when_host_model_is_warming():
    """Host reachable but its model still loading: the established
    queued-start behavior is kept (it auto-starts when the model is
    ready), because the audio would get HTTP 500 otherwise."""
    app = _offline_start_app(host_loading=True)

    Application._start_recording(app)

    app._begin_pending_streaming_start.assert_called_once()
    app.audio.start.assert_not_called()
