"""AudioCapture hot-switch (switch_device) tests.

These mock sounddevice so no real microphone is needed. They verify that
switching the input device while recording swaps the stream without
clearing the buffered frames (so batch audio and the streaming worker's
absolute sample cursor stay valid), and that a failed switch falls back
to the previous device.
"""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from src.audio.capture import AudioCapture


class _FakeStream:
    """Minimal stand-in for sd.InputStream."""

    def __init__(self) -> None:
        self.active = True
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False
        self.stopped = True

    def close(self) -> None:
        self.closed = True


def _make_capture(device_id: int = 1) -> AudioCapture:
    return AudioCapture(sample_rate=16000, device_id=device_id)


def test_switch_device_while_recording_keeps_frames():
    """Hot-switching during recording must swap the stream and keep frames."""
    cap = _make_capture(device_id=1)
    stream = _FakeStream()
    opened = {}

    def _factory(**kwargs):
        opened["device"] = kwargs.get("device")
        return stream

    with patch("src.audio.capture.sd.InputStream", side_effect=_factory):
        cap.start()
        assert cap.is_recording

        # Simulate captured frames on device 1.
        cap._callback(np.zeros(1024, dtype=np.float32), 1024, None, None)
        cap._callback(np.ones(1024, dtype=np.float32), 1024, None, None)
        assert len(cap.get_frames()) == 2

        cap.switch_device(2)

        assert opened["device"] == 2
        assert stream.closed is True  # old stream replaced
        assert cap.is_recording
        # Frames must NOT be cleared by the switch.
        assert len(cap.get_frames()) == 2
        # The level meter state survives too.
        assert cap.current_level == 1.0
        cap.stop()


def test_switch_device_to_same_device_is_noop():
    """Switching to the currently active device must not reopen the stream."""
    cap = _make_capture(device_id=1)
    opened = {"count": 0}

    def _factory(**kwargs):
        opened["count"] += 1
        return _FakeStream()

    with patch("src.audio.capture.sd.InputStream", side_effect=_factory):
        cap.start()
        assert opened["count"] == 1

        cap.switch_device(1)

        assert cap.device_id == 1
        assert opened["count"] == 1  # no reopen
        assert cap.is_recording
        cap.stop()


def test_switch_device_restores_previous_device_on_failure():
    """If the new device fails to open, fall back to the previous one."""
    cap = _make_capture(device_id=1)
    opened = []

    def _factory(**kwargs):
        device = kwargs.get("device")
        opened.append(device)
        if device == 2:
            raise RuntimeError("boom: device 2 unavailable")
        return _FakeStream()

    with patch("src.audio.capture.sd.InputStream", side_effect=_factory):
        cap.start()
        cap._callback(np.ones(1024, dtype=np.float32), 1024, None, None)

        cap.switch_device(2)

        # Fell back to device 1; recording still active; frames kept.
        assert opened == [1, 2, 1]  # initial, failed switch, fallback
        assert cap.device_id == 1
        assert cap.is_recording
        assert len(cap.get_frames()) == 1
        cap.stop()


def test_switch_device_restore_failure_stops_recording():
    """If both new and old device fail, recording must stop cleanly."""
    cap = _make_capture(device_id=1)
    state = {"calls": 0}

    def _factory(**kwargs):
        state["calls"] += 1
        # First open (start) succeeds; every open after that fails.
        if state["calls"] == 1:
            return _FakeStream()
        raise RuntimeError("boom: no devices at all")

    with patch("src.audio.capture.sd.InputStream", side_effect=_factory):
        cap.start()
        cap._callback(np.zeros(1024, dtype=np.float32), 1024, None, None)

        with pytest.raises(RuntimeError):
            cap.switch_device(2)

        assert cap.is_recording is False
        # Frames are preserved for what was captured before the failure.
        assert len(cap.get_frames()) == 1


def test_switch_device_while_idle_only_sets_device():
    """When not recording, switch_device behaves like set_device."""
    cap = _make_capture(device_id=1)

    with patch("src.audio.capture.sd.InputStream") as mock_input_stream:
        cap.switch_device(5)
        assert cap.device_id == 5
        assert cap.is_recording is False
        # No stream should have been opened at all.
        assert cap._stream is None
        mock_input_stream.assert_not_called()


def test_switch_device_accepts_none_device():
    """device_id=None (system default) must be a valid switch target."""
    cap = _make_capture(device_id=1)

    with patch("src.audio.capture.sd.InputStream") as mock_input_stream:
        cap.switch_device(None)
        assert cap.device_id is None
        assert cap._stream is None
        assert cap.is_recording is False
        mock_input_stream.assert_not_called()
