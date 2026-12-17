"""Tests for audio input sources (mic / system loopback / mic+system).

All sounddevice calls are faked; no real audio devices are opened.
"""

from __future__ import annotations

import sys

import numpy as np
import pytest

from src.audio import capture
from src.audio.capture import (
    INPUT_SOURCES,
    SOURCE_MIC,
    SOURCE_MIC_SYSTEM,
    SOURCE_SYSTEM,
    AudioCapture,
    list_system_audio_devices,
)


class FakeStream:
    """Stand-in for sd.InputStream that can inject callback blocks."""

    def __init__(self, kwargs, start_error=None) -> None:
        self.kwargs = kwargs
        self.callback = kwargs.get("callback")
        self.start_error = start_error
        self.active = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.active = True

    def stop(self) -> None:
        self.active = False
        self.stopped = True

    def close(self) -> None:
        self.closed = True

    def inject(self, data) -> None:
        data = np.asarray(data, dtype=np.float32)
        frames = data.shape[0] if data.ndim > 0 else 0
        assert self.callback is not None
        self.callback(data, frames, None, None)


class FakeSD:
    def __init__(self, devices, hostapis=None) -> None:
        self.devices = devices
        self.hostapis = hostapis or [{"name": "WDM-KS"}, {"name": "MME"}]
        self.streams: list[FakeStream] = []
        self.open_calls: list[dict] = []
        self.fail_rules = []
        self.start_fail_rules = []

    def query_devices(self, device=None, kind=None):
        if device is None:
            return self.devices
        if isinstance(device, int):
            if device < 0 or device >= len(self.devices):
                raise RuntimeError("Invalid device")
            return self.devices[device]
        raise RuntimeError(f"Invalid device {device!r}")

    def query_hostapis(self, index=None):
        if index is None:
            return self.hostapis
        return self.hostapis[index]

    def InputStream(self, **kwargs):
        self.open_calls.append(kwargs)
        for rule in self.fail_rules:
            exc = rule(kwargs)
            if exc is not None:
                raise exc
        start_error = None
        for rule in self.start_fail_rules:
            exc = rule(kwargs)
            if exc is not None:
                start_error = exc
                break
        stream = FakeStream(kwargs, start_error)
        self.streams.append(stream)
        return stream

    def patch(self, monkeypatch) -> None:
        monkeypatch.setattr(capture.sd, "query_devices", self.query_devices)
        monkeypatch.setattr(capture.sd, "query_hostapis", self.query_hostapis)
        monkeypatch.setattr(capture.sd, "InputStream", self.InputStream)


def _dev(name, max_input=1, default_samplerate=48000.0, hostapi=0):
    return {
        "name": name,
        "max_input_channels": max_input,
        "default_samplerate": default_samplerate,
        "hostapi": hostapi,
    }


def _base_devices():
    """Devices where index 3 is the 44.1 kHz stereo loopback device."""
    return [
        _dev("Microphone (Realtek)", 1, 48000.0, 0),  # 0
        _dev("Microphone 2", 1, 48000.0, 0),  # 1
        _dev("Microphone 3", 1, 48000.0, 0),  # 2
        _dev("Stereomix (Realtek HD Audio Stereo input)", 2, 44100.0, 0),  # 3
        _dev("Speakers", 0, 48000.0, 1),  # 4 (output only)
        _dev("CABLE Output (VB-Audio Virtual Cable)", 2, 44100.0, 1),  # 5
    ]


@pytest.fixture(autouse=True)
def _forbid_real_devices(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("test attempted to access a real sounddevice API")

    monkeypatch.setattr(capture.sd, "InputStream", _fail)
    monkeypatch.setattr(capture.sd, "query_devices", _fail)
    monkeypatch.setattr(capture.sd, "query_hostapis", _fail)


def test_public_constants():
    assert SOURCE_MIC == "mic"
    assert SOURCE_SYSTEM == "system"
    assert SOURCE_MIC_SYSTEM == "mic+system"
    assert INPUT_SOURCES == ("mic", "system", "mic+system")


def test_list_system_audio_devices_matching_labels_and_no_dedupe(monkeypatch):
    hostapis = [{"name": "WDM-KS"}, {"name": "MME"}]
    devices = [
        _dev("Stereomix (Realtek HD Audio Stereo input)", 2, 44100, 0),  # 0
        _dev("Stereo Mix (Realtek HD Audio Stereo input)", 2, 44100, 1),  # 1
        _dev("Stereo Mix (Realtek HD Audio Stereo input)", 2, 44100, 0),  # 2 dup name
        _dev("CABLE Output (VB-Audio Virtual Cable)", 2, 44100, 0),  # 3
        _dev("What U Hear (Sound Blaster)", 2, 44100, 1),  # 4
        _dev("Steam Streaming Microphone", 1, 48000, 0),  # 5 excluded
        _dev("Microphone (USB)", 1, 48000, 0),  # 6 not loopback
        _dev("Speakers (Stereo Mix)", 0, 48000, 0),  # 7 output only
        _dev("Monitor of Speakers", 2, 48000, 1),  # 8
        _dev("Voicemeeter Out B1", 2, 48000, 0),  # 9
        _dev("Line In", 2, 48000, 0),  # 10 no match
        _dev("Stereo Input (Focusrite)", 2, 48000, 0),  # 11
        _dev("Loopback Device", 2, 48000, 0),  # 12
        _dev("Virtual Cable Output", 2, 48000, 0),  # 13
    ]
    fake = FakeSD(devices, hostapis)
    fake.patch(monkeypatch)

    result = list_system_audio_devices()
    assert [i for i, _ in result] == [0, 1, 2, 3, 4, 8, 9, 11, 12, 13]
    labels = dict(result)
    assert labels[0] == "Stereomix (Realtek HD Audio Stereo input) [WDM-KS]"
    assert labels[1] == "Stereo Mix (Realtek HD Audio Stereo input) [MME]"
    assert labels[2] == "Stereo Mix (Realtek HD Audio Stereo input) [WDM-KS]"
    assert labels[3] == "CABLE Output (VB-Audio Virtual Cable) [WDM-KS]"
    # Duplicate names across host APIs stay distinguishable and are not deduped.
    assert len(result) == 10
    assert all("steam" not in label.lower() for _, label in result)


def test_system_only_resamples_native_44k_stereo_to_16k_blocks(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Error opening InputStream: Invalid device")
            if kw.get("samplerate") == 16000
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(
        sample_rate=16000, source_mode=SOURCE_SYSTEM, system_device_id=3
    )
    cap.start()
    assert cap.is_recording
    # First attempt 16 kHz mono failed; second opened native 44.1 kHz stereo.
    assert fake.open_calls[0]["samplerate"] == 16000
    assert fake.open_calls[0]["channels"] == 1
    assert fake.open_calls[0]["device"] == 3
    assert len(fake.streams) == 1
    stream = fake.streams[0]
    # Primary stream must point at system stream in system-only mode.
    assert cap._stream is stream
    assert cap._system_stream is None
    assert stream.kwargs["samplerate"] == 44100
    assert stream.kwargs["channels"] == 2
    assert stream.kwargs["device"] == 3

    # 1 second of 44.1 kHz stereo (left=1.0, right=0.0 => mono mean 0.5).
    stereo = np.column_stack(
        [np.ones(4410, dtype=np.float32), np.zeros(4410, dtype=np.float32)]
    )
    for _ in range(10):
        stream.inject(stereo)

    frames_before_stop = cap.get_frames()
    assert frames_before_stop
    assert all(len(f) == 1024 for f in frames_before_stop)
    assert sum(len(f) for f in frames_before_stop) == 15360
    # Middle block should carry the downmixed 0.5 amplitude.
    np.testing.assert_allclose(frames_before_stop[7], 0.5, atol=0.05)

    cap.stop()
    assert stream.stopped is True
    assert stream.closed is True
    frames = cap.get_frames()
    total = sum(len(f) for f in frames)
    assert total == 16000
    assert all(len(f) == 1024 for f in frames[:-1])
    assert 0 < len(frames[-1]) < 1024
    assert len(frames[-1]) == 16000 - 1024 * (len(frames) - 1)


def test_mic_system_level_preserving_mix(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    assert len(fake.streams) == 2
    mic_stream, sys_stream = fake.streams
    assert cap._stream is mic_stream
    assert cap._system_stream is sys_stream
    assert mic_stream.kwargs["device"] == 0
    assert mic_stream.kwargs["samplerate"] == 16000
    assert mic_stream.kwargs["channels"] == 1
    assert sys_stream.kwargs["device"] == 3

    mic_block = np.full(1024, 0.5, dtype=np.float32)
    # System silent (queue underrun zero-padded): mic must not be attenuated.
    mic_stream.inject(mic_block)
    frames = cap.get_frames()
    np.testing.assert_allclose(frames[0], 0.5)

    # Both active, sum <= 1.0: plain level-preserving sum.
    sys_stream.inject(np.full((1024, 1), 0.3, dtype=np.float32))
    mic_stream.inject(mic_block)
    np.testing.assert_allclose(cap.get_frames()[1], 0.8, atol=1e-6)

    # Both active, sum > 1.0: limiter scales the block down by its peak.
    sys_stream.inject(np.full((1024, 1), 0.8, dtype=np.float32))
    mic_stream.inject(mic_block)
    np.testing.assert_allclose(cap.get_frames()[2], 1.0, atol=1e-6)
    assert cap.current_level == pytest.approx(1.0)
    cap.stop()


def test_system_queue_underrun_zero_pad_and_overflow_drop_oldest(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    mic_stream, sys_stream = fake.streams

    # Underrun: only 100 system samples available for a 1024-sample mic block.
    sys_stream.inject(np.full((100, 1), 0.2, dtype=np.float32))
    mic_stream.inject(np.full(1024, 0.1, dtype=np.float32))
    frame = cap.get_frames()[0]
    np.testing.assert_allclose(frame[:100], 0.3, atol=1e-6)
    np.testing.assert_allclose(frame[100:], 0.1, atol=1e-6)

    # Overflow: push 9000 samples; oldest 1000 must be dropped (max 8000).
    ramp = (np.arange(9000, dtype=np.float32) * 1e-4).reshape(-1, 1)
    sys_stream.inject(ramp)
    mic_stream.inject(np.zeros(1024, dtype=np.float32))
    frame = cap.get_frames()[1]
    expected = np.arange(1000, 2024, dtype=np.float32) * 1e-4
    np.testing.assert_allclose(frame, expected, atol=1e-7)
    cap.stop()


def test_start_stop_start_resets_state(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    mic_stream, sys_stream = fake.streams
    # Queue samples that are never consumed, capture a frame to set level.
    sys_stream.inject(np.full((500, 1), 0.4, dtype=np.float32))
    mic_stream.inject(np.full(1024, 0.2, dtype=np.float32))
    assert len(cap.get_frames()) == 1
    assert cap.current_level > 0.0
    cap.stop()
    assert cap.is_recording is False
    assert cap.current_level == 0.0

    cap.start()
    assert cap.get_frames() == []
    assert cap.current_level == 0.0
    assert cap._system_pending.size == 0
    new_mic, new_sys = fake.streams[2:]
    new_mic.inject(np.full(1024, 0.25, dtype=np.float32))
    frame = cap.get_frames()[0]
    # No stale queued system samples from the previous take.
    np.testing.assert_allclose(frame, 0.25, atol=1e-6)
    cap.stop()

    # System-only take also resets resampler and partial block state.
    fake2 = FakeSD(_base_devices())
    fake2.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid device")
            if kw.get("samplerate") == 16000
            else None
        )
    )
    fake2.patch(monkeypatch)
    cap2 = AudioCapture(
        sample_rate=16000, source_mode=SOURCE_SYSTEM, system_device_id=3
    )
    cap2.start()
    stereo = np.column_stack(
        [np.ones(4410, dtype=np.float32), np.zeros(4410, dtype=np.float32)]
    )
    fake2.streams[0].inject(stereo)
    assert len(cap2.get_frames()) == 1
    cap2.stop()
    cap2.start()
    assert cap2.get_frames() == []
    assert cap2._system_pending.size == 0
    assert cap2._system_resampler is not None
    cap2.stop()


def test_system_only_open_failure_raises_and_cleans_up(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid device")
            if kw.get("samplerate") == 16000
            else None
        )
    )
    fake.start_fail_rules.append(
        lambda kw: RuntimeError("start boom")
        if kw.get("samplerate") == 44100
        else None
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(source_mode=SOURCE_SYSTEM, system_device_id=3)
    with pytest.raises(RuntimeError, match="start boom"):
        cap.start()

    assert cap.is_recording is False
    assert cap._stream is None
    assert cap._system_stream is None
    assert len(fake.streams) == 1
    assert fake.streams[0].closed is True


def test_mic_system_falls_back_to_mic_only_on_system_open_failure(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("system unavailable")
            if kw.get("device") == 3
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    assert cap.is_recording
    assert cap._stream is not None
    assert cap._stream.kwargs["device"] == 0
    assert cap._system_stream is None
    live = [s for s in fake.streams if not s.closed]
    assert len(live) == 1 and live[0].kwargs["device"] == 0

    live[0].inject(np.full(1024, 0.3, dtype=np.float32))
    assert len(cap.get_frames()) == 1
    np.testing.assert_allclose(cap.get_frames()[0], 0.3)
    cap.stop()


def test_system_only_missing_soxr_raises_clear_error(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid device")
            if kw.get("samplerate") == 16000
            else None
        )
    )
    fake.patch(monkeypatch)
    monkeypatch.setitem(sys.modules, "soxr", None)

    cap = AudioCapture(source_mode=SOURCE_SYSTEM, system_device_id=3)
    with pytest.raises(RuntimeError, match="soxr"):
        cap.start()
    assert cap.is_recording is False
    assert cap._stream is None
    assert cap._system_stream is None
    assert len(fake.streams) == 0


def test_mic_system_missing_soxr_falls_back_to_mic_only(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid device")
            if kw.get("device") == 3 and kw.get("samplerate") == 16000
            else None
        )
    )
    fake.patch(monkeypatch)
    monkeypatch.setitem(sys.modules, "soxr", None)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    assert cap.is_recording
    assert cap._system_stream is None
    assert cap._stream is not None and cap._stream.kwargs["device"] == 0
    cap._stream.inject(np.full(1024, 0.4, dtype=np.float32))
    np.testing.assert_allclose(cap.get_frames()[0], 0.4)
    cap.stop()


def test_stale_explicit_system_device_id_auto_selects_candidate(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    # Out-of-range explicit ID falls back to the first loopback candidate (3).
    cap = AudioCapture(source_mode=SOURCE_SYSTEM, system_device_id=999)
    cap.start()
    assert cap.is_recording
    assert fake.open_calls[0]["device"] == 3
    assert all(call["device"] is not None for call in fake.open_calls)
    cap.stop()

    # Explicit ID that exists but is an output-only device also auto-selects.
    calls_before = len(fake.open_calls)
    cap2 = AudioCapture(source_mode=SOURCE_SYSTEM, system_device_id=4)
    cap2.start()
    assert fake.open_calls[calls_before]["device"] == 3
    assert all(call["device"] is not None for call in fake.open_calls[calls_before:])
    cap2.stop()

    # Explicit ID that is a valid input is honored even if not loopback-named.
    calls_before = len(fake.open_calls)
    cap3 = AudioCapture(source_mode=SOURCE_SYSTEM, system_device_id=1)
    cap3.start()
    assert fake.open_calls[calls_before]["device"] == 1
    assert all(call["device"] is not None for call in fake.open_calls[calls_before:])
    cap3.stop()


def test_system_only_no_candidates_raises_clear_runtime_error(monkeypatch):
    devices = [
        _dev("Microphone (Realtek)", 1, 48000.0, 0),
        _dev("Speakers", 0, 48000.0, 0),
    ]
    fake = FakeSD(devices)
    fake.patch(monkeypatch)

    cap = AudioCapture(source_mode=SOURCE_SYSTEM)
    with pytest.raises(RuntimeError, match="loopback"):
        cap.start()
    assert cap.is_recording is False
    assert cap._stream is None and cap._system_stream is None
    assert fake.streams == []
    assert fake.open_calls == []


def test_configure_sources_snapshots_config_at_start(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(device_id=0, source_mode=SOURCE_MIC)
    cap.start()
    assert len(fake.streams) == 1
    mic_stream = fake.streams[0]
    assert mic_stream.kwargs["device"] == 0

    # Change desired config during the take: active callbacks stay mic-only.
    cap.configure_sources(SOURCE_SYSTEM, 3)
    assert cap.source_mode == SOURCE_SYSTEM
    assert cap.system_device_id == 3
    assert len(fake.streams) == 1  # no stream opened mid-take
    mic_stream.inject(np.full(1024, 0.4, dtype=np.float32))
    assert len(cap.get_frames()) == 1
    np.testing.assert_allclose(cap.get_frames()[0], 0.4)
    cap.stop()

    # New config applies on next start().
    cap.start()
    assert cap.is_recording
    assert len(fake.streams) == 2
    assert cap._stream is fake.streams[1]
    assert cap._stream.kwargs["device"] == 3
    cap.stop()


def test_switch_device_system_only_updates_preference_only(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_SYSTEM, system_device_id=3
    )
    cap.start()
    stream = cap._stream
    stream.inject(np.full((1024, 1), 0.4, dtype=np.float32))
    frames_before = cap.get_frames()
    calls_before = len(fake.open_calls)

    cap.switch_device(2)
    assert cap.device_id == 2
    assert cap.is_recording
    assert cap._stream is stream
    assert stream.closed is False
    assert stream.stopped is False
    assert len(fake.open_calls) == calls_before
    assert len(cap.get_frames()) == len(frames_before)
    cap.stop()


def test_switch_device_mic_system_reopens_both_and_keeps_frames(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    old_mic, old_sys = fake.streams
    old_mic.inject(np.full(1024, 0.2, dtype=np.float32))
    level = cap.current_level
    assert len(cap.get_frames()) == 1

    cap.switch_device(1)
    assert cap.device_id == 1
    assert cap.is_recording
    assert old_mic.closed is True
    assert old_sys.closed is True
    assert len(fake.streams) == 4
    new_mic, new_sys = fake.streams[2], fake.streams[3]
    assert new_mic.kwargs["device"] == 1
    assert new_sys.kwargs["device"] == 3
    assert cap._stream is new_mic
    assert cap._system_stream is new_sys
    assert len(cap.get_frames()) == 1
    assert cap.current_level == pytest.approx(level)

    new_sys.inject(np.full((1024, 1), 0.3, dtype=np.float32))
    new_mic.inject(np.full(1024, 0.2, dtype=np.float32))
    np.testing.assert_allclose(cap.get_frames()[1], 0.5, atol=1e-6)
    cap.stop()


def test_switch_device_mic_system_restores_previous_on_failure(monkeypatch):
    fake = FakeSD(_base_devices())
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("mic 2 unavailable")
            if kw.get("device") == 2 and kw.get("samplerate") == 16000 and kw.get("channels") == 1
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    old_mic, old_sys = fake.streams
    old_mic.inject(np.full(1024, 0.2, dtype=np.float32))
    assert len(cap.get_frames()) == 1

    cap.switch_device(2)

    assert cap.device_id == 0  # restored previous device
    assert cap.is_recording
    assert old_mic.closed is True and old_sys.closed is True
    assert len(cap.get_frames()) == 1
    live = [s for s in fake.streams if not s.closed]
    assert len(live) == 2
    assert cap._stream.kwargs["device"] == 0
    assert cap._system_stream.kwargs["device"] == 3
    assert {s.kwargs["device"] for s in live} == {0, 3}
    cap.stop()


def test_switch_device_mic_system_stops_recording_if_restore_fails(monkeypatch):
    fake = FakeSD(_base_devices())
    mic_opens = {"count": 0}

    def _rule(kw):
        if (
            kw.get("device") in (0, 2)
            and kw.get("samplerate") == 16000
            and kw.get("channels") == 1
        ):
            mic_opens["count"] += 1
            if mic_opens["count"] == 1:
                return None  # initial mic open succeeds
            return RuntimeError("mic unavailable")
        return None

    fake.fail_rules.append(_rule)
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=3
    )
    cap.start()
    fake.streams[0].inject(np.full(1024, 0.2, dtype=np.float32))
    assert len(cap.get_frames()) == 1

    with pytest.raises(RuntimeError, match="mic unavailable"):
        cap.switch_device(2)

    assert cap.is_recording is False
    assert len(cap.get_frames()) == 1
    assert cap._stream is None
    assert cap._system_stream is None
    assert all(s.closed for s in fake.streams)
