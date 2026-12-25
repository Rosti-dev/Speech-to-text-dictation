"""macOS audio-capture behaviour tests (fake sounddevice, no real devices).

Covers:
- Microphone native-rate/channels fallback when 16 kHz mono is rejected.
- macOS loopback device keywords (BlackHole, Soundflower, Aggregate,
  Multi-Output).
- OS-aware "no system audio device" error message.
- Microphone permission-denial formatting.
"""

from __future__ import annotations

import logging

import numpy as np
import pytest

from src.audio import capture
from src.audio.capture import (
    SOURCE_MIC,
    SOURCE_MIC_SYSTEM,
    SOURCE_SYSTEM,
    AudioCapture,
    format_capture_error,
    list_system_audio_devices,
    system_audio_missing_message,
)


class FakeStream:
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
        self.hostapis = hostapis or [{"name": "Core Audio"}]
        self.streams: list[FakeStream] = []
        self.open_calls: list[dict] = []
        self.fail_rules = []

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
        stream = FakeStream(kwargs)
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


@pytest.fixture(autouse=True)
def _forbid_real_devices(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("test attempted to access a real sounddevice API")

    monkeypatch.setattr(capture.sd, "InputStream", _fail)
    monkeypatch.setattr(capture.sd, "query_devices", _fail)
    monkeypatch.setattr(capture.sd, "query_hostapis", _fail)


def test_mic_16k_failure_falls_back_to_native_rate_and_resamples(monkeypatch):
    devices = [
        _dev("MacBook Pro Microphone", 1, 48000.0, 0),
    ]
    fake = FakeSD(devices)
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError(
                "Error opening InputStream: Invalid sample rate [PaErrorCode -9997]"
            )
            if kw.get("samplerate") == 16000 and kw.get("channels") == 1
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(sample_rate=16000, device_id=0, source_mode=SOURCE_MIC)
    cap.start()
    assert cap.is_recording
    assert fake.open_calls[0]["samplerate"] == 16000
    assert fake.open_calls[0]["channels"] == 1
    assert fake.open_calls[0]["device"] == 0
    assert len(fake.open_calls) == 2
    assert fake.open_calls[1]["samplerate"] == 48000
    assert fake.open_calls[1]["channels"] == 1
    assert fake.open_calls[1]["device"] == 0
    assert len(fake.streams) == 1
    stream = fake.streams[0]
    assert stream.kwargs["samplerate"] == 48000
    assert cap._stream is stream
    assert cap._mic_resampler is not None

    # 1 second of 48 kHz mono at 0.5 amplitude -> ~16000 samples at 16 kHz.
    block = np.full(3072, 0.5, dtype=np.float32)
    for _ in range(16):  # 16 * 3072 = 49152 samples ~= 1.024 s at 48 kHz
        stream.inject(block)

    frames = cap.get_frames()
    total = sum(len(f) for f in frames)
    assert frames
    assert all(f.dtype == np.float32 for f in frames)
    assert 15000 <= total <= 17000
    # After the resampler settles the constant 0.5 signal is preserved.
    np.testing.assert_allclose(frames[-1], 0.5, atol=0.05)

    cap.stop()
    assert stream.stopped is True
    assert stream.closed is True
    assert cap._mic_resampler is None


def test_mic_native_mono_failure_falls_back_to_stereo_and_downmixes(monkeypatch):
    devices = [
        _dev("USB Interface", 2, 44100.0, 0),
    ]
    fake = FakeSD(devices)
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid number of channels [PaErrorCode -9998]")
            if kw.get("channels") == 1
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(sample_rate=16000, device_id=0, source_mode=SOURCE_MIC)
    cap.start()
    assert cap.is_recording
    assert [(c["samplerate"], c["channels"]) for c in fake.open_calls] == [
        (16000, 1),
        (44100, 1),
        (44100, 2),
    ]
    stream = fake.streams[0]
    assert stream.kwargs["channels"] == 2
    assert cap._mic_resampler is not None

    # Left=1.0, right=0.0 -> mono mean 0.5, resampled to 16 kHz.
    stereo = np.column_stack(
        [np.ones(4410, dtype=np.float32), np.zeros(4410, dtype=np.float32)]
    )
    for _ in range(10):
        stream.inject(stereo)

    frames = cap.get_frames()
    total = sum(len(f) for f in frames)
    assert 14000 <= total <= 17000
    np.testing.assert_allclose(frames[-1], 0.5, atol=0.05)
    cap.stop()


def test_mic_system_uses_native_mic_fallback_in_mix(monkeypatch):
    devices = [
        _dev("MacBook Pro Microphone", 1, 48000.0, 0),
        _dev("BlackHole 2ch", 2, 48000.0, 0),
    ]
    fake = FakeSD(devices)
    fake.fail_rules.append(
        lambda kw: (
            RuntimeError("Invalid sample rate [PaErrorCode -9997]")
            if kw.get("device") == 0 and kw.get("samplerate") == 16000
            else None
        )
    )
    fake.patch(monkeypatch)

    cap = AudioCapture(
        device_id=0, source_mode=SOURCE_MIC_SYSTEM, system_device_id=1
    )
    cap.start()
    assert cap.is_recording
    mic_stream = cap._stream
    sys_stream = cap._system_stream
    assert mic_stream is not None and sys_stream is not None
    assert mic_stream.kwargs["samplerate"] == 48000
    assert sys_stream.kwargs["device"] == 1

    # Prime the system queue with 16 kHz mono blocks.
    sys_stream.inject(np.full((1024, 1), 0.3, dtype=np.float32))
    # Feed 48 kHz mono 0.2 mic audio; resampled output mixes with the queue.
    mic_stream.inject(np.full(3072, 0.2, dtype=np.float32))

    frames = cap.get_frames()
    assert frames
    mixed = frames[-1]
    assert mixed.size > 0
    # Mixed amplitude is around 0.5 (mic 0.2 + system 0.3).
    assert 0.35 <= float(np.mean(mixed)) <= 0.6
    cap.stop()


def test_system_keywords_include_macos_loopback_names(monkeypatch):
    for keyword in (
        "blackhole",
        "soundflower",
        "aggregate",
        "multi-output",
        "loopback",
        "monitor",
    ):
        assert keyword in capture._SYSTEM_AUDIO_KEYWORDS

    hostapis = [{"name": "Core Audio"}]
    devices = [
        _dev("BlackHole 2ch", 2, 48000.0, 0),  # 0
        _dev("Soundflower (2ch)", 2, 44100.0, 0),  # 1
        _dev("Aggregate Device", 2, 48000.0, 0),  # 2
        _dev("Multi-Output Device", 2, 48000.0, 0),  # 3
        _dev("Loopback Audio", 2, 48000.0, 0),  # 4
        _dev("Monitor of Built-in Output", 2, 48000.0, 0),  # 5
        _dev("MacBook Pro Microphone", 1, 48000.0, 0),  # 6 not loopback
        _dev("BlackHole 2ch", 0, 48000.0, 0),  # 7 output-only
        _dev("Steam Streaming Microphone", 1, 48000.0, 0),  # 8 excluded
    ]
    fake = FakeSD(devices, hostapis)
    fake.patch(monkeypatch)

    result = list_system_audio_devices()
    assert [i for i, _ in result] == [0, 1, 2, 3, 4, 5]
    labels = dict(result)
    assert labels[0] == "BlackHole 2ch [Core Audio]"
    assert labels[1] == "Soundflower (2ch) [Core Audio]"
    assert labels[2] == "Aggregate Device [Core Audio]"
    assert labels[3] == "Multi-Output Device [Core Audio]"
    assert all("steam" not in label.lower() for _, label in result)


def test_system_only_error_mentions_blackhole_on_darwin(monkeypatch):
    devices = [
        _dev("MacBook Pro Microphone", 1, 48000.0, 0),
        _dev("MacBook Pro Speakers", 0, 48000.0, 0),
    ]
    fake = FakeSD(devices)
    fake.patch(monkeypatch)
    monkeypatch.setattr(capture.sys, "platform", "darwin")

    cap = AudioCapture(source_mode=SOURCE_SYSTEM)
    with pytest.raises(RuntimeError) as exc_info:
        cap.start()
    msg = str(exc_info.value)
    assert "BlackHole" in msg
    assert "Loopback" in msg
    assert "Aggregate" in msg
    assert "loopback" in msg.lower()
    assert cap.is_recording is False
    assert fake.open_calls == []


def test_system_only_error_keeps_windows_text():
    win_msg = system_audio_missing_message("win32")
    assert "Stereo Mix" in win_msg
    assert "VB-Audio Virtual Cable" in win_msg
    assert "BlackHole" not in win_msg

    mac_msg = system_audio_missing_message("darwin")
    assert "BlackHole" in mac_msg
    assert "Loopback" in mac_msg
    assert "Aggregate" in mac_msg


def test_permission_denied_formatting_on_darwin():
    for raw in (
        "Error opening InputStream: permission denied",
        "Error opening InputStream: PaMacCore [PaErrorCode -9986]",
        "PortAudio: Microphone PERMISSION missing",
    ):
        formatted = format_capture_error(
            RuntimeError(raw), platform="darwin"
        )
        assert "System Settings" in formatted
        assert "Privacy & Security" in formatted
        assert "Microphone" in formatted
        assert "VoxNote" in formatted
        assert "Terminal" in formatted

    # Non-permission errors keep their original message on macOS.
    other = "Error opening InputStream: Invalid sample rate [PaErrorCode -9997]"
    assert format_capture_error(RuntimeError(other), platform="darwin") == other

    # Windows/Linux are unchanged even for permission-looking text.
    raw_perm = "Error opening InputStream: permission denied [PaErrorCode -9986]"
    assert format_capture_error(RuntimeError(raw_perm), platform="win32") == raw_perm
    assert format_capture_error(RuntimeError(raw_perm), platform="linux") == raw_perm


def test_permission_denied_start_raises_actionable_error_and_logs(
    monkeypatch, caplog
):
    devices = [_dev("MacBook Pro Microphone", 1, 48000.0, 0)]
    fake = FakeSD(devices)
    fake.fail_rules.append(
        lambda kw: RuntimeError(
            "Error opening InputStream: permission denied [PaErrorCode -9986]"
        )
    )
    fake.patch(monkeypatch)
    monkeypatch.setattr(capture.sys, "platform", "darwin")

    cap = AudioCapture(device_id=0, source_mode=SOURCE_MIC)
    with caplog.at_level(logging.ERROR, logger="src.audio.capture"):
        with pytest.raises(RuntimeError) as exc_info:
            cap.start()

    msg = str(exc_info.value)
    assert "System Settings" in msg
    assert "Privacy & Security" in msg
    assert "Microphone" in msg
    assert any("permission denied" in rec.message.lower() for rec in caplog.records)
    assert cap.is_recording is False
    assert cap._stream is None
    assert fake.open_calls  # started with 16 kHz mono attempt
    assert all(s.closed for s in fake.streams) or not fake.streams


def test_permission_denied_not_remapped_on_windows(monkeypatch):
    devices = [_dev("Microphone (Realtek)", 1, 48000.0, 0)]
    fake = FakeSD(devices)
    raw = "Error opening InputStream: permission denied"
    fake.fail_rules.append(lambda kw: RuntimeError(raw))
    fake.patch(monkeypatch)
    monkeypatch.setattr(capture.sys, "platform", "win32")

    cap = AudioCapture(device_id=0, source_mode=SOURCE_MIC)
    with pytest.raises(RuntimeError) as exc_info:
        cap.start()
    assert "System Settings" not in str(exc_info.value)
    assert raw in str(exc_info.value)
