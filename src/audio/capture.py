"""Audio capture from microphone and/or system loopback using sounddevice."""

import logging
import sys
import threading
from typing import Callable, List, Optional, Tuple

import numpy as np
import sounddevice as sd

logger = logging.getLogger(__name__)

# Public input source modes.
SOURCE_MIC = "mic"
SOURCE_SYSTEM = "system"
SOURCE_MIC_SYSTEM = "mic+system"
INPUT_SOURCES = (SOURCE_MIC, SOURCE_SYSTEM, SOURCE_MIC_SYSTEM)

# PortAudio error code for "device unavailable" (typically DirectSound
# contention).  sounddevice wraps this as a plain Exception, so we
# search the string representation.
_PA_DEVICE_UNAVAILABLE = -2005401480

# System-audio (loopback) capture parameters.
_SYSTEM_AUDIO_KEYWORDS = (
    "stereomix",
    "stereo mix",
    "stereo input",
    "what u hear",
    "loopback",
    "cable output",
    "voicemeeter",
    "virtual cable",
    "monitor",
    # macOS virtual loopback devices (BlackHole, Soundflower, Aggregate /
    # Multi-Output devices created in Audio MIDI Setup).
    "blackhole",
    "soundflower",
    "aggregate",
    "multi-output",
)
_SYSTEM_BLOCK_SIZE = 1024
# Mic + system mode: at most 0.5 s (8000 samples at 16 kHz) of system audio
# is queued. Overflow drops oldest samples; underrun is zero-padded.
_SYSTEM_QUEUE_MAX_SAMPLES = 8000
# Number of system samples converted into 16 kHz mono before resampling.
_SYSTEM_FRAME_BLOCK = 1024


def _is_out_of_range_error(exc: Exception) -> bool:
    """True if PortAudio reports device ID out of range / invalid device."""
    msg = str(exc).lower()
    return "out of range" in msg or "invalid device" in msg or "mme error 2" in msg


def _extract_portaudio_error(exc: Exception) -> int | None:
    """Return the PortAudio error code from a sounddevice exception, or None."""
    msg = str(exc)
    import re
    m = re.search(r"\[PaErrorCode\s+(?P<code>-?\d+)\]", msg)
    if m:
        return int(m.group("code"))
    # Fallback: some versions embed "Error -2005401480" directly.
    m = re.search(r"Error\s+(?P<code>-?2005401480)", msg)
    if m:
        return int(m.group("code"))
    return None


def _is_permission_denied_error(exc: Exception) -> bool:
    """True if a PortAudio error looks like a microphone permission denial.

    Conservative check: only matches explicit "permission" text or the
    PortAudio code (-9986) macOS can surface when TCC blocks microphone
    access.
    """
    text = str(exc)
    return "permission" in text.lower() or "-9986" in text


def format_capture_error(
    exc: Exception, platform: Optional[str] = None
) -> str:
    """Return the user-facing message for an audio capture exception.

    Pure helper (no I/O): on macOS, microphone permission denials are mapped
    to instructions for enabling the app in System Settings. All other
    platforms and errors return the original message unchanged.
    """
    if platform is None:
        platform = sys.platform
    text = str(exc)
    if platform == "darwin" and _is_permission_denied_error(exc):
        return (
            "Microphone access was denied. Enable VoxNote (or Terminal when "
            "running from source) in System Settings > Privacy & Security > "
            "Microphone, then try again. "
            f"(PortAudio error: {text})"
        )
    return text


def system_audio_missing_message(platform: Optional[str] = None) -> str:
    """Return the OS-appropriate error when no loopback device is found."""
    if platform is None:
        platform = sys.platform
    if platform == "darwin":
        return (
            "No system audio loopback input device found. Install a virtual "
            "loopback audio device such as BlackHole or Loopback, or create "
            "an Aggregate / Multi-Output loopback device in Audio MIDI Setup, "
            "then configure a system audio device."
        )
    return (
        "No system audio loopback input device found (e.g. Stereo Mix, "
        "VB-Audio Virtual Cable). Enable a loopback input or configure "
        "a system audio device."
    )


def _downmix_to_mono(indata: np.ndarray) -> np.ndarray:
    """Convert arbitrary channel layout to a flat float32 mono array."""
    data = np.asarray(indata, dtype=np.float32)
    if data.ndim == 2:
        if data.shape[1] == 1:
            mono = data[:, 0]
        else:
            mono = data.mean(axis=1, dtype=np.float32)
    elif data.ndim == 1:
        mono = data
    else:
        mono = data.reshape(-1)
    return np.asarray(mono, dtype=np.float32).reshape(-1)


def _device_native_format(device_id, fallback_rate: int) -> Tuple[float, int]:
    """Return (default_samplerate, max_input_channels) for a device."""
    info = None
    try:
        if device_id is None:
            # sounddevice needs kind="input" to return the default input
            # device info when device is unnamed.
            try:
                info = sd.query_devices(kind="input")
            except TypeError:
                info = sd.query_devices(device_id)
        else:
            info = sd.query_devices(device_id)
    except Exception:
        info = None
    # Simple test fakes may return the full device list for device=None.
    if not hasattr(info, "get"):
        info = {}
    try:
        in_rate = float(info.get("default_samplerate") or fallback_rate)
    except Exception:
        in_rate = float(fallback_rate)
    try:
        max_channels = int(info.get("max_input_channels") or 1)
    except Exception:
        max_channels = 1
    return in_rate, max_channels


def _make_stream_resampler(in_rate: float, out_rate: int):
    """Return a soxr resample stream if rates differ, else None."""
    if int(round(in_rate)) == out_rate:
        return None
    soxr_mod = _load_soxr()
    return soxr_mod.ResampleStream(
        in_rate, out_rate, 1, dtype="float32"
    )


def list_input_devices() -> List[Tuple[int, str]]:
    """Return deduplicated list of (device_index, name) tuples.
    Filters out duplicate device entries and keeps the first occurrence.
    """
    seen_names = set()
    devices = []
    try:
        for i, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"] <= 0:
                continue
            name = dev["name"].strip()
            # Skip Steam virtual devices
            if "steam" in name.lower():
                continue
            # Deduplicate by name
            if name in seen_names:
                continue
            seen_names.add(name)
            devices.append((i, name))
    except Exception:
        logger.exception("Error listing audio devices")
    return devices


def _is_system_audio_name(name: str) -> bool:
    lowered = name.strip().lower()
    if "steam" in lowered:
        return False
    return any(keyword in lowered for keyword in _SYSTEM_AUDIO_KEYWORDS)


def _match_system_audio_devices(
    devices, hostapis
) -> List[Tuple[int, str]]:
    """Return loopback-ish input devices without deduplicating by name.

    Each label is suffixed with its host API name so duplicate device names
    exposed by different host APIs remain distinguishable.
    """
    result: List[Tuple[int, str]] = []
    for i, dev in enumerate(devices):
        try:
            if int(dev.get("max_input_channels", 0)) <= 0:
                continue
            name = str(dev.get("name", "")).strip()
            if not _is_system_audio_name(name):
                continue
            label = name
            hostapi_idx = dev.get("hostapi")
            if hostapi_idx is not None:
                idx = int(hostapi_idx)
                if 0 <= idx < len(hostapis):
                    hostapi_name = str(hostapis[idx].get("name", "")).strip()
                    if hostapi_name:
                        label = f"{name} [{hostapi_name}]"
            result.append((i, label))
        except Exception:
            continue
    return result


def list_system_audio_devices() -> List[Tuple[int, str]]:
    """Return loopback-capable input devices as (device_index, label) tuples.

    Matches common virtual/loopback device names case-insensitively and
    excludes Steam virtual devices. Unlike ``list_input_devices`` this does
    not deduplicate by name (the same device often appears under several host
    APIs); each label includes the host API name for disambiguation.
    """
    try:
        devices = list(sd.query_devices())
        try:
            hostapis = list(sd.query_hostapis())
        except Exception:
            logger.warning("Error querying host APIs for device labels", exc_info=True)
            hostapis = []
        return _match_system_audio_devices(devices, hostapis)
    except Exception:
        logger.exception("Error listing system audio devices")
        return []


def _load_soxr():
    """Lazily import soxr, raising a clear error if it is unavailable."""
    try:
        import soxr  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "System audio capture at a different sample rate requires the "
            "'soxr' package (install with: pip install 'soxr>=0.3.2,<2.0')"
        ) from exc
    return soxr


class AudioCapture:
    def __init__(
        self,
        sample_rate: int = 16000,
        device_id: Optional[int] = None,
        source_mode: str = SOURCE_MIC,
        system_device_id: Optional[int] = None,
    ) -> None:
        if source_mode not in INPUT_SOURCES:
            raise ValueError(
                f"Unknown input source mode {source_mode!r}; expected one of {INPUT_SOURCES}"
            )
        self.sample_rate = sample_rate
        self.device_id = device_id
        # Desired configuration (applied on the next start()).
        self._source_mode = source_mode
        self._system_device_id = system_device_id
        # Snapshot of the configuration active for the current take.
        self._active_source_mode = source_mode
        self._active_system_device_id = system_device_id

        self._stream: Optional[sd.InputStream] = None
        self._system_stream: Optional[sd.InputStream] = None
        self._frames: List[np.ndarray] = []
        self._recording = False
        self._current_level: float = 0.0

        # System-audio state:
        # - system-only: pending partial block accumulator + resampler.
        # - mic+system: bounded FIFO of converted system samples (16 kHz mono).
        self._state_lock = threading.Lock()
        self._system_queue = np.zeros(0, dtype=np.float32)
        self._system_pending = np.zeros(0, dtype=np.float32)
        self._system_resampler = None
        # Microphone resampler when the mic opened at a native rate/channels.
        self._mic_resampler = None

    @property
    def source_mode(self) -> str:
        return self._source_mode

    @property
    def system_device_id(self) -> Optional[int]:
        return self._system_device_id

    def configure_sources(
        self, source_mode: str, system_device_id: Optional[int] = None
    ) -> None:
        """Update the desired source configuration.

        Safe to call at any time. The active take keeps the configuration
        snapshotted at start(); the new configuration applies on next start().
        """
        if source_mode not in INPUT_SOURCES:
            raise ValueError(
                f"Unknown input source mode {source_mode!r}; expected one of {INPUT_SOURCES}"
            )
        self._source_mode = source_mode
        self._system_device_id = system_device_id
        logger.info(
            "Audio source configuration set to mode=%s, system_device=%s",
            source_mode,
            system_device_id,
        )

    def _reset_system_state(self) -> None:
        with self._state_lock:
            self._system_queue = np.zeros(0, dtype=np.float32)
            self._system_pending = np.zeros(0, dtype=np.float32)
        self._system_resampler = None

    def _callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        if status:
            logger.warning("Audio capture status: %s", status)
        if not self._recording:
            return
        mic = np.asarray(indata).copy().flatten()
        self._handle_mic_block(mic)

    def _handle_mic_block(self, mic: np.ndarray) -> None:
        """Process one 16 kHz mono microphone block (shared by mic callbacks)."""
        if self._active_source_mode == SOURCE_MIC_SYSTEM:
            mic = np.asarray(mic, dtype=np.float32).flatten()
            sys_block = self._pop_system_samples(mic.size)
            mixed = mic + sys_block
            if mixed.size:
                peak = float(np.max(np.abs(mixed)))
                if peak > 1.0:
                    mixed = mixed / peak
                self._current_level = peak if peak <= 1.0 else 1.0
            else:
                self._current_level = 0.0
            self._frames.append(mixed.astype(np.float32, copy=False))
            return
        self._frames.append(mic)
        # Update level meter
        self._current_level = float(np.max(np.abs(mic))) if mic.size else 0.0

    def _native_mic_callback(
        self, indata: np.ndarray, frames: int, time_info, status
    ) -> None:
        """Callback for a mic opened at native rate/channels (resampled)."""
        if status:
            logger.warning("Audio capture status: %s", status)
        if not self._recording:
            return
        mono = self._convert_mic_indata(indata)
        if mono.size == 0:
            return
        self._handle_mic_block(mono)

    def _convert_mic_indata(self, indata: np.ndarray) -> np.ndarray:
        """Downmix mic input to mono and statefully resample to 16 kHz."""
        mono = _downmix_to_mono(indata)
        resampler = self._mic_resampler
        if resampler is not None and mono.size:
            out = resampler.resample_chunk(mono, last=False)
            mono = np.asarray(out, dtype=np.float32).reshape(-1)
        return mono

    def _convert_system_indata(self, indata: np.ndarray) -> np.ndarray:
        """Downmix to mono and statefully resample if needed (16 kHz output)."""
        mono = _downmix_to_mono(indata)
        resampler = self._system_resampler
        if resampler is not None and mono.size:
            out = resampler.resample_chunk(mono, last=False)
            mono = np.asarray(out, dtype=np.float32).reshape(-1)
        return mono

    def _append_system_only_samples(self, mono: np.ndarray) -> None:
        if mono.size == 0:
            return
        with self._state_lock:
            pending = self._system_pending
            if pending.size:
                mono = np.concatenate((pending, mono))
            n_blocks = mono.size // _SYSTEM_BLOCK_SIZE
            for i in range(n_blocks):
                start = i * _SYSTEM_BLOCK_SIZE
                self._frames.append(
                    mono[start:start + _SYSTEM_BLOCK_SIZE].astype(np.float32, copy=True)
                )
            remainder = mono[n_blocks * _SYSTEM_BLOCK_SIZE:]
            self._system_pending = (
                remainder.astype(np.float32, copy=True)
                if remainder.size
                else np.zeros(0, dtype=np.float32)
            )

    def _system_only_callback(
        self, indata: np.ndarray, frames: int, time_info, status
    ) -> None:
        if status:
            logger.warning("System audio capture status: %s", status)
        if not self._recording:
            return
        mono = self._convert_system_indata(indata)
        if mono.size == 0:
            return
        self._current_level = float(np.max(np.abs(mono)))
        self._append_system_only_samples(mono)

    def _push_system_samples(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        with self._state_lock:
            queue = self._system_queue
            if queue.size:
                queue = np.concatenate((queue, samples))
            else:
                queue = np.asarray(samples, dtype=np.float32).copy()
            if queue.size > _SYSTEM_QUEUE_MAX_SAMPLES:
                queue = queue[-_SYSTEM_QUEUE_MAX_SAMPLES:]
            self._system_queue = np.asarray(queue, dtype=np.float32)

    def _pop_system_samples(self, n: int) -> np.ndarray:
        with self._state_lock:
            queue = self._system_queue
            if queue.size >= n:
                out = queue[:n].astype(np.float32, copy=True)
                if queue.size > n:
                    self._system_queue = queue[n:].astype(np.float32, copy=True)
                else:
                    self._system_queue = np.zeros(0, dtype=np.float32)
                return out
            out = np.zeros(n, dtype=np.float32)
            if queue.size:
                out[:queue.size] = queue
            self._system_queue = np.zeros(0, dtype=np.float32)
            return out

    def _system_queue_callback(
        self, indata: np.ndarray, frames: int, time_info, status
    ) -> None:
        if status:
            logger.warning("System audio capture status: %s", status)
        if not self._recording:
            return
        mono = self._convert_system_indata(indata)
        self._push_system_samples(mono)

    def _flush_system_only_tail(self) -> None:
        resampler = self._system_resampler
        tail = np.zeros(0, dtype=np.float32)
        if resampler is not None:
            try:
                flushed = resampler.resample_chunk(
                    np.zeros(0, dtype=np.float32), last=True
                )
                tail = np.asarray(flushed, dtype=np.float32).reshape(-1)
            except Exception:
                logger.exception("Error flushing system audio resampler")
        with self._state_lock:
            pending = self._system_pending
            if tail.size:
                pending = (
                    np.concatenate((pending, tail))
                    if pending.size
                    else tail
                )
            if pending.size:
                self._frames.append(
                    pending.astype(np.float32, copy=True)
                )
            self._system_pending = np.zeros(0, dtype=np.float32)

    def set_device(self, device_id: int) -> None:
        self.device_id = device_id
        logger.info("Audio device set to index: %d", device_id)

    def _open_stream_with_fallback(self, try_fallback: bool = True) -> None:
        """Try opening the current device, falling back to default on stale ID.

        If the configured device_id is out of range / invalid (e.g. USB
        headset unplugged and indices shifted), re-enumerate and retry
        once on the OS default device (device=None).
        """
        try:
            self._open_stream_inner()
            return
        except Exception as exc:
            if not try_fallback or not _is_out_of_range_error(exc):
                raise
            logger.warning(
                "Audio device %s out of range/invalid (%s); falling back to default device",
                self.device_id,
                exc,
            )
            # Re-enumerate to confirm and switch to default
            self.device_id = None
            self._open_stream_inner()

    def _open_stream(self) -> None:
        """Backward-compat alias for _open_stream_inner."""
        return self._open_stream_inner()

    @staticmethod
    def _stop_and_close(stream, label: str) -> None:
        try:
            if stream.active:
                stream.stop()
        except Exception:
            logger.exception("Error stopping %s", label)
        try:
            stream.close()
        except Exception:
            logger.exception("Error closing %s", label)

    def _close_stream(self) -> None:
        """Stop and close the primary stream, if any."""
        if self._stream is not None:
            stream = self._stream
            self._stream = None
            self._stop_and_close(stream, "stream")
        self._mic_resampler = None

    def _close_system_stream(self) -> None:
        """Stop and close the secondary system stream, if any."""
        if self._system_stream is not None:
            stream = self._system_stream
            self._system_stream = None
            self._stop_and_close(stream, "system audio stream")

    @staticmethod
    def _should_try_mic_native_fallback(exc: Exception) -> bool:
        """True when a failed 16 kHz mono mic open may succeed natively.

        Device busy/unavailable, permission denials and invalid-device errors
        keep their existing handling (retry exhausted, mapped message, or
        stale-device fallback in the caller).
        """
        if _extract_portaudio_error(exc) == -2005401480:
            return False
        if _is_permission_denied_error(exc):
            return False
        msg = str(exc).lower()
        if "unavailable" in msg or "busy" in msg or "in use" in msg:
            return False
        return True

    def _open_stream_inner(self) -> None:
        """Inner open with busy retry and native-rate/channels fallback."""
        import time

        last_exc: Exception | None = None
        delays = [0.0, 0.5, 1.0, 2.0, 4.0]
        for attempt, delay in enumerate(delays):
            if delay > 0:
                time.sleep(delay)
            stream = None
            try:
                stream = sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="float32",
                    device=self.device_id,
                    blocksize=1024,
                    callback=self._callback,
                )
            except Exception as exc:
                last_exc = exc
                err_code = _extract_portaudio_error(exc)
                if err_code != -2005401480:
                    # Non-retriable error — may be unsupported rate/channels.
                    break
                logger.warning(
                    "Audio device busy (error %s, attempt %d/%d, will retry in %.1fs)",
                    err_code,
                    attempt + 1,
                    len(delays),
                    delays[attempt + 1] if attempt + 1 < len(delays) else 0,
                )
                continue
            try:
                stream.start()
            except Exception as exc:
                last_exc = exc
                self._stop_and_close(stream, "stream")
                self._stream = None
                raise
            self._stream = stream
            self._mic_resampler = None
            logger.info(
                "Audio capture started (rate=%d, device=%s, attempt=%d)",
                self.sample_rate,
                self.device_id if self.device_id is not None else "default",
                attempt + 1,
            )
            return

        assert last_exc is not None
        self._stream = None
        if self._should_try_mic_native_fallback(last_exc):
            self._open_mic_native_fallback(last_exc)
            return
        raise last_exc

    def _open_mic_native_fallback(self, original_exc: Exception) -> None:
        """Retry the mic at its native rate/channels and resample to 16 kHz."""
        in_rate, max_channels = _device_native_format(
            self.device_id, self.sample_rate
        )
        channel_plans: List[int] = [1]
        if max_channels > 1:
            channel_plans.append(min(max_channels, 2))
        plans: List[Tuple[float, int]] = []
        for channels in channel_plans:
            if int(round(in_rate)) == self.sample_rate and channels == 1:
                # Same format that just failed; nothing new to try.
                continue
            plans.append((in_rate, channels))

        if not plans:
            self._mic_resampler = None
            raise original_exc

        last_exc = original_exc
        for in_rate, channels in plans:
            resampler = _make_stream_resampler(in_rate, self.sample_rate)
            callback: Callable = (
                self._native_mic_callback
                if resampler is not None or channels != 1
                else self._callback
            )
            blocksize = 1024
            if int(round(in_rate)) != self.sample_rate:
                blocksize = max(
                    1, int(round(1024 * in_rate / self.sample_rate))
                )
            stream = None
            try:
                stream = sd.InputStream(
                    samplerate=in_rate,
                    channels=channels,
                    dtype="float32",
                    device=self.device_id,
                    blocksize=blocksize,
                    callback=callback,
                )
                stream.start()
            except Exception as exc:
                last_exc = exc
                if stream is not None:
                    self._stop_and_close(stream, "stream")
                self._mic_resampler = None
                logger.info(
                    "Mic fallback format (rate=%s, channels=%d) failed for "
                    "device %s (%s)",
                    in_rate,
                    channels,
                    self.device_id if self.device_id is not None else "default",
                    exc,
                )
                continue
            self._stream = stream
            self._mic_resampler = resampler
            logger.info(
                "Audio capture started (native rate=%s, channels=%d, "
                "device=%s, resampled=%s)",
                in_rate,
                channels,
                self.device_id if self.device_id is not None else "default",
                resampler is not None,
            )
            return

        self._stream = None
        self._mic_resampler = None
        raise last_exc

    def _resolve_system_device(self) -> int:
        """Resolve the loopback input device (explicit if valid, else auto)."""
        devices = list(sd.query_devices())
        explicit = self._active_system_device_id
        if explicit is not None:
            try:
                idx = int(explicit)
            except (TypeError, ValueError):
                idx = -1
            if 0 <= idx < len(devices):
                try:
                    if int(devices[idx].get("max_input_channels", 0)) > 0:
                        return idx
                except Exception:
                    pass
            logger.warning(
                "Configured system audio device %s is invalid or not an input; "
                "auto-selecting a loopback device",
                explicit,
            )
        try:
            hostapis = list(sd.query_hostapis())
        except Exception:
            logger.warning("Error querying host APIs for system device match", exc_info=True)
            hostapis = []
        candidates = _match_system_audio_devices(devices, hostapis)
        if not candidates:
            raise RuntimeError(system_audio_missing_message())
        selected = int(candidates[0][0])
        logger.info(
            "Auto-selected system audio device %d: %s", selected, candidates[0][1]
        )
        return selected

    def _attach_system_stream(self, stream, mode: str) -> None:
        if mode == SOURCE_SYSTEM:
            self._stream = stream
        else:
            self._system_stream = stream

    def _open_system_stream(self, mode: str) -> None:
        """Open a system loopback stream in system-only or queue mode."""
        system_id = self._resolve_system_device()
        callback: Callable = (
            self._system_only_callback
            if mode == SOURCE_SYSTEM
            else self._system_queue_callback
        )

        # Attempt 1: open directly at the target rate, mono.
        self._system_resampler = None
        stream = None
        try:
            stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="float32",
                device=system_id,
                blocksize=_SYSTEM_FRAME_BLOCK,
                callback=callback,
            )
            stream.start()
            self._attach_system_stream(stream, mode)
            logger.info(
                "System audio capture started (rate=%d, channels=1, device=%d)",
                self.sample_rate,
                system_id,
            )
            return
        except Exception as exc:
            logger.info(
                "System audio device %d does not support %d Hz mono (%s); "
                "opening at native format",
                system_id,
                self.sample_rate,
                exc,
            )
            if stream is not None:
                self._stop_and_close(stream, "system audio stream")

        # Attempt 2: device native samplerate and up to 2 channels; resample.
        in_rate, max_channels = _device_native_format(
            system_id, self.sample_rate
        )
        channels = max(1, min(max_channels, 2))
        resampler = _make_stream_resampler(in_rate, self.sample_rate)

        stream = None
        try:
            stream = sd.InputStream(
                samplerate=in_rate,
                channels=channels,
                dtype="float32",
                device=system_id,
                blocksize=_SYSTEM_FRAME_BLOCK,
                callback=callback,
            )
            self._system_resampler = resampler
            stream.start()
            self._attach_system_stream(stream, mode)
            logger.info(
                "System audio capture started (native rate=%s, channels=%d, "
                "device=%d, resampled=%s)",
                in_rate,
                channels,
                system_id,
                resampler is not None,
            )
        except Exception:
            if stream is not None:
                self._stop_and_close(stream, "system audio stream")
            self._system_resampler = None
            raise

    def _open_mic_plus_system(self, open_mic: Callable[[], None]) -> None:
        open_mic()
        try:
            self._open_system_stream(SOURCE_MIC_SYSTEM)
        except Exception:
            logger.warning(
                "System audio capture unavailable; falling back to mic-only for this take",
                exc_info=True,
            )
            self._close_system_stream()
            self._reset_system_state()
            self._active_source_mode = SOURCE_MIC

    def start(self) -> None:
        if self._recording:
            logger.warning("Already recording")
            return

        self._close_stream()
        self._close_system_stream()
        self._frames = []
        self._current_level = 0.0
        self._reset_system_state()
        # Snapshot desired configuration for this take.
        self._active_source_mode = self._source_mode
        self._active_system_device_id = self._system_device_id
        self._recording = True

        mode = self._active_source_mode
        try:
            if mode == SOURCE_SYSTEM:
                self._open_system_stream(SOURCE_SYSTEM)
            elif mode == SOURCE_MIC_SYSTEM:
                self._open_mic_plus_system(self._open_stream_with_fallback)
            else:
                self._open_stream_with_fallback()
        except Exception as exc:
            self._recording = False
            self._close_system_stream()
            self._close_stream()
            self._reset_system_state()
            logger.exception("Failed to start audio capture after retries")
            formatted = format_capture_error(exc)
            if formatted != str(exc):
                logger.error("Audio capture permission denied: %s", exc)
                raise RuntimeError(formatted) from exc
            raise

    def switch_device(self, device_id: Optional[int]) -> None:
        """Hot-swap the input device while recording, keeping captured frames.

        Safe to call while a recording is active (batch or streaming):
        the old stream is stopped and a new one is opened on
        ``device_id`` without clearing ``_frames``, so the streaming
        worker's absolute sample cursor stays valid and no audio is lost.
        If opening the new device fails, falls back to the previous device
        so the recording is not interrupted. When not recording, behaves
        exactly like ``set_device``.

        When the active source does not include the microphone (system-only),
        this only updates ``device_id`` as a preference for later mic use.
        When mic+system is active, both streams are reopened on the new mic
        while preserving captured frames and level state.
        """
        if self.device_id == device_id:
            return

        if self._recording and self._active_source_mode == SOURCE_SYSTEM:
            self.device_id = device_id
            logger.info("Audio device preference set to index: %s", device_id)
            return

        previous_id = self.device_id
        was_recording = self._recording

        self.device_id = device_id
        logger.info("Audio device set to index: %d", device_id)

        if not was_recording:
            return

        mode = self._active_source_mode

        def _open_active() -> None:
            if mode == SOURCE_MIC_SYSTEM:
                self._active_source_mode = SOURCE_MIC_SYSTEM
                self._open_mic_plus_system(self._open_stream)
            else:
                self._open_stream()

        # Keep _frames and _current_level: only swap the stream(s).
        try:
            self._close_stream()
            self._close_system_stream()
            self._reset_system_state()
            _open_active()
        except Exception:
            logger.exception(
                "Failed to open device %d while recording; restoring device %d",
                device_id,
                previous_id,
            )
            self.device_id = previous_id
            try:
                self._close_stream()
                self._close_system_stream()
                _open_active()
            except Exception as exc:
                self._recording = False
                self._close_system_stream()
                self._close_stream()
                logger.exception(
                    "Failed to restore device %d after mic switch; recording stopped",
                    previous_id,
                )
                formatted = format_capture_error(exc)
                if formatted != str(exc):
                    logger.error("Audio capture permission denied: %s", exc)
                    raise RuntimeError(formatted) from exc
                raise

    def snapshot_range(self, start: int, max_samples: int) -> np.ndarray:
        """Copy only a bounded recording slice, not an entire long dictation.

        Frames are immutable after append. Snapshot their references so an
        audio callback/start cannot change the list while this reader walks it.
        """
        frames = self._frames[:]
        pieces = []
        cursor = 0
        end = start + max_samples
        for frame in frames:
            frame_end = cursor + len(frame)
            if frame_end > start and cursor < end:
                pieces.append(frame[max(0, start - cursor):min(len(frame), end - cursor)])
            cursor = frame_end
            if cursor >= end:
                break
        return np.concatenate(pieces) if pieces else np.array([], dtype=np.float32)

    def stop(self) -> np.ndarray:
        if not self._recording:
            logger.warning("Not recording")
            return np.array([], dtype=np.float32)

        self._recording = False
        self._current_level = 0.0

        mode = self._active_source_mode
        if mode == SOURCE_SYSTEM:
            if self._stream is not None:
                self._close_stream()
                logger.info("Audio stream closed")
            # Flush resampler delay + partial block into frames.
            self._flush_system_only_tail()
            self._close_system_stream()
        else:
            if self._stream is not None:
                self._close_stream()
                logger.info("Audio stream closed")
            if self._system_stream is not None:
                self._close_system_stream()
        self._reset_system_state()

        if not self._frames:
            logger.info("No audio frames captured")
            return np.array([], dtype=np.float32)

        audio = np.concatenate(self._frames)
        duration = len(audio) / self.sample_rate

        peak = float(np.max(np.abs(audio))) if len(audio) > 0 else 0
        rms = float(np.sqrt(np.mean(audio**2))) if len(audio) > 0 else 0
        logger.info(
            "Audio captured: %.2fs, %d samples, peak=%.4f, rms=%.4f",
            duration,
            len(audio),
            peak,
            rms,
        )

        if peak > 0.001:
            audio = audio / peak * 0.95

        return audio

    @property
    def current_level(self) -> float:
        return self._current_level if self._recording else 0.0

    @property
    def is_recording(self) -> bool:
        return self._recording

    def get_frames(self) -> List[np.ndarray]:
        return list(self._frames)


def print_level_meter(level: float) -> None:
    """Print a simple audio level meter to stdout."""
    bars = int(level * 40)
    meter = "#" * bars + "-" * (40 - bars)
    sys.stdout.write(f"\r  Mic: [{meter}] {level:.2f}  ")
    sys.stdout.flush()
