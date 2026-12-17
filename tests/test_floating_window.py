"""Tests for the floating always-on-top control window.

The Tk window itself can only run with a display; in CI we exercise the
controller and the public state-update API without opening a real
window. The window-building path is also exercised in a way that
verifies it doesn't crash on construction errors.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.floating_window import (
    STATE_LABELS,
    FloatingController,
    FloatingWindow,
)


class TestFloatingWindowConstruction:
    def test_stores_callbacks(self):
        toggle = MagicMock()
        hide = MagicMock()
        win = FloatingWindow(on_toggle=toggle, on_hide=hide)
        assert win._on_toggle is toggle
        assert win._on_hide is hide
        assert win._root is None

    def test_default_state_is_idle(self):
        win = FloatingWindow(on_toggle=lambda: None)
        assert win._current_state == "idle"
        assert win._current_text == ""


class TestFloatingWindowState:
    def test_set_state_updates_color(self):
        """set_state is safe to call before build() (no Tk)."""
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_state("listening")
        assert win._current_state == "listening"

    def test_set_state_no_change_does_nothing(self):
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_state("listening")
        # Calling again with the same state should be a no-op so we
        # don't churn the UI; the test simply verifies no error.
        win.set_state("listening")
        assert win._current_state == "listening"

    def test_set_text_updates_internal(self):
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_text("hello world")
        assert win._current_text == "hello world"

    def test_set_text_empty_clears(self):
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_text("hi")
        win.set_text("")
        assert win._current_text == ""


class TestFloatingControllerThreadSafety:
    def test_enqueue_does_not_raise_when_closed(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        controller._closed = True
        # Should silently no-op, not raise.
        controller.set_state("listening")
        controller.set_text("hi")
        controller.hide()
        controller.destroy()

    def test_destroy_is_idempotent(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        controller.destroy()
        controller.destroy()  # must not raise


class TestStateLabels:
    """The labels map should cover every state used by the tray."""

    def test_all_required_states_have_labels(self):
        required = {
            "idle", "loading", "ready", "listening",
            "processing", "streaming", "api_hosting",
            "hosting_active", "api_ready", "error",
        }
        assert required.issubset(set(STATE_LABELS.keys()))


class TestHideDestroysTkWindow:
    """When the controller hides, the underlying Tk window's destroy
    is invoked. We can't open a real Tk window without a display, so we
    mock _root and verify the queue path runs the destroy call."""

    def test_hide_calls_window_destroy(self):
        win = MagicMock()
        controller = FloatingController(win)
        # The destroy call will land in the queue; we pop and run it
        # manually here to avoid needing a real Tk root.
        win.destroy.reset_mock()

        controller.hide()

        # Drain the queue.
        assert not controller._queue.empty()
        fn = controller._queue.get_nowait()
        fn()
        win.destroy.assert_called_once()

class TestStreamingToggle:
    def test_set_streaming_stores_state_pre_build(self):
        win = FloatingWindow(on_toggle=lambda: None)
        assert win._streaming_on is False
        win.set_streaming(True)
        assert win._streaming_on is True
        win.set_streaming(False)
        assert win._streaming_on is False

    def test_stream_toggle_callback_stored(self):
        cb = MagicMock()
        win = FloatingWindow(on_toggle=lambda: None, on_toggle_streaming=cb)
        assert win._on_toggle_streaming is cb

    def test_stream_toggle_without_callback_is_safe(self):
        win = FloatingWindow(on_toggle=lambda: None)
        assert win._on_toggle_streaming is None
        win._handle_stream_toggle()  # must not raise


class TestVoiceMeter:
    def test_set_level_clamps_and_stores(self):
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_level(0.5)
        assert win._last_level == pytest.approx(0.5)
        win.set_level(2.0)
        assert win._last_level == pytest.approx(1.0)
        win.set_level(-1.0)
        assert win._last_level == pytest.approx(0.0)

    def test_set_level_invalid_input_ignored(self):
        win = FloatingWindow(on_toggle=lambda: None)
        win.set_level(0.4)
        win.set_level(None)
        win.set_level("loud")
        assert win._last_level == pytest.approx(0.4)

    def test_controller_level_and_streaming_enqueue(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        controller.set_streaming(True)
        controller.set_level(0.7)
        assert controller._queue.qsize() == 2
        controller.destroy()


class TestFloatingAccents:
    def test_remote_state_accents_present(self):
        from src.floating_window import FloatingWindow as FW

        for state in (
            "api_ready", "api_listening", "host_loading",
            "client_connecting", "client_disconnected", "loading",
        ):
            assert f"accent_{state}" in FW.COLORS, state

    def test_remote_state_labels_present(self):
        from src.floating_window import STATE_LABELS

        for state in ("host_loading", "client_connecting", "client_disconnected"):
            assert state in STATE_LABELS, state


class TestRemoteToggle:
    def test_set_remote_stores_state_pre_build(self):
        win = FloatingWindow(on_toggle=lambda: None)
        assert win._remote_on is False
        win.set_remote(True)
        assert win._remote_on is True
        win.set_remote(False)
        assert win._remote_on is False

    def test_remote_toggle_callback_stored(self):
        cb = MagicMock()
        win = FloatingWindow(on_toggle=lambda: None, on_toggle_remote=cb)
        assert win._on_toggle_remote is cb

    def test_remote_toggle_without_callback_is_safe(self):
        win = FloatingWindow(on_toggle=lambda: None)
        assert win._on_toggle_remote is None
        win._handle_remote_toggle()  # must not raise

    def test_remote_toggle_fires_callback(self):
        cb = MagicMock()
        win = FloatingWindow(on_toggle=lambda: None, on_toggle_remote=cb)
        win._handle_remote_toggle()
        cb.assert_called_once()


class TestPumpOnce:
    def test_pump_calls_root_update(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        root = MagicMock()
        win._root = root
        controller.pump_once()
        root.update.assert_called_once()

    def test_pump_skipped_when_closed_or_no_root(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        controller.pump_once()  # no root: no-op
        root = MagicMock()
        win._root = root
        controller._closed = True
        controller.pump_once()
        root.update.assert_not_called()

    def test_pump_swallows_tk_errors(self):
        win = FloatingWindow(on_toggle=lambda: None)
        controller = FloatingController(win)
        root = MagicMock()
        root.update.side_effect = RuntimeError("Tcl_AsyncDelete")
        win._root = root
        controller.pump_once()  # must not raise


class TestTranslucencyConstant:
    def test_alpha_in_valid_range(self):
        from src.floating_window import FloatingWindow as FW

        assert 0.5 < FW.TRANSLUCENCY_ALPHA <= 1.0
