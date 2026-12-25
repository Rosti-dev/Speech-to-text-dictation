"""Decode audio/video media files to 16 kHz mono float32 for transcription.

Why this module exists
----------------------
The desktop client can transcribe a media file that is dropped onto the
floating window (or picked from the tray).  libsndfile -- behind
``soundfile`` -- only understands *audio* containers (WAV, FLAC, OGG, MP3,
AIFF, ...).  Everything a screen recorder produces -- MP4, MKV (OBS's
default recording container), MOV, WEBM, AVI, TS -- is a *video*
container that libsndfile rejects.

``ffmpeg`` reads all of those, so it is the fallback decoder.  The host's
upload path already uses the same idea for uploaded bytes
(``src/api_server.py``); this module is the client-side twin of it.

Design rules
------------
* Fixed argv, no shell, stdin/stdout pipes only.
* ``CREATE_NO_WINDOW`` on Windows: the app usually runs under ``pythonw``
  (no console), so without the flag every fallback decode flashes a
  console window on the user's desktop.
* ffmpeg resamples and downmixes while decoding, so the client never
  holds a 48 kHz stereo copy of a long recording.
* A duration ceiling keeps a multi-hour recording from exhausting the
  client's memory (16 kHz mono float32 is ~230 MB per hour).
* No network, no model, no GPU work: decoding only.
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Iterator, Optional

import numpy as np

from src import platform_support

logger = logging.getLogger(__name__)

# Every model in this project consumes 16 kHz mono audio.
TARGET_SAMPLE_RATE = 16000

# Ceiling for one file.  This matches the host's own limit
# (``api_server.MAX_AUDIO_SECONDS``), so a recording the host would
# accept is not rejected on the client.  Six hours of 16 kHz mono
# float32 is ~1.4 GB, which is why the decoder below is careful about
# how much it materializes at once.
MAX_DECODE_SECONDS = 6 * 3600

# Memory budget for one decode.  libsndfile reads a file at its native
# rate and channel count, so a 6 h stereo 44.1 kHz FLAC would be ~7.6
# GB.  When the file is that big, ffmpeg is used instead: it converts
# to 16 kHz mono while decoding, so only the final array exists.
MAX_DECODE_BYTES = 1_500_000_000

# ffmpeg is fast, but a huge file on a slow disk can still take minutes.
FFMPEG_TIMEOUT_SECONDS = 1800

# Read ffmpeg's output in chunks instead of one buffer.
FFMPEG_CHUNK_BYTES = 4 * 1024 * 1024


class MediaDecodeError(RuntimeError):
    """Raised when a media file cannot be turned into 16 kHz mono audio.

    The message is user-facing: the client shows it next to the
    transcript instead of a generic "could not decode" notice.
    """


class MediaTooLongError(MediaDecodeError):
    """The file is longer than the client is willing to decode.

    Kept separate so the fallback decoder is not tried for a file that
    is simply too long -- that would decode megabytes only to fail the
    same way afterwards.
    """


def ffmpeg_path() -> Optional[str]:
    """Absolute path of the ``ffmpeg`` executable, or ``None``."""
    return platform_support.ffmpeg_path()


def ffprobe_path() -> Optional[str]:
    """Absolute path of the ``ffprobe`` executable, or ``None``."""
    return platform_support.ffprobe_path()


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def probe_duration_seconds(path: str) -> Optional[float]:
    """Duration of ``path`` in seconds, or ``None`` when unknown.

    Uses ``ffprobe``; a missing ffprobe only means the duration check
    is skipped, never a decode failure.
    """
    probe = ffprobe_path()
    if probe is None:
        return None
    try:
        proc = subprocess.run(
            [
                probe, "-hide_banner", "-loglevel", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            timeout=60,
            creationflags=_creation_flags(),
        )
        if proc.returncode != 0:
            return None
        return float((proc.stdout or b"").decode("utf-8", errors="replace").strip())
    except Exception:
        logger.debug("ffprobe duration lookup failed for %s", path, exc_info=True)
        return None


def resample_mono(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    """Resample mono audio to ``target_sr``.

    ``scipy.signal.resample_poly`` is preferred: it is exact for an
    integer ratio (44.1 kHz -> 16 kHz is 147/160) and imports in
    milliseconds.  ``librosa`` is the fallback because its import can
    be broken by Numba/NumPy version conflicts in this project's venv
    -- and when it does import, the first call pays a ~30 s Numba JIT
    warm-up that would stall the file-transcription worker.
    """
    audio = np.asarray(audio, dtype=np.float32)
    if int(orig_sr) == int(target_sr):
        return audio
    try:
        from math import gcd

        from scipy import signal

        divisor = gcd(int(orig_sr), int(target_sr))
        out = signal.resample_poly(
            audio,
            int(target_sr) // divisor,
            int(orig_sr) // divisor,
        )
        return np.asarray(out, dtype=np.float32)
    except Exception:
        logger.debug("scipy unavailable, resampling with librosa", exc_info=True)
    import librosa

    return np.asarray(
        librosa.resample(audio, orig_sr=int(orig_sr), target_sr=int(target_sr)),
        dtype=np.float32,
    )


def _to_mono(data: np.ndarray) -> np.ndarray:
    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim > 1:
        # (channels, samples) or (samples, channels) -> average to mono.
        arr = arr.mean(axis=0) if arr.shape[0] < arr.shape[-1] else arr.mean(axis=1)
    return arr


def _decoded_length_matches(path: str, audio: np.ndarray, duration: Optional[float]) -> bool:
    """True when ``audio`` plausibly covers the whole file.

    libsndfile 1.2.x has a known defect with VBR MP3 files that carry a
    Xing/Info header: it does not fail, it returns the *first frame
    only* (0.86 s of a 4.7 s recording on this machine).  A decode that
    is much shorter than the container says is therefore not a decode at
    all, and the caller should re-decode with ffmpeg.
    """
    if not duration or duration <= 0:
        return True
    decoded = audio.size / float(TARGET_SAMPLE_RATE)
    if decoded >= duration * 0.9:
        return True
    logger.info(
        "libsndfile decoded only %.2fs of a %.2fs file (%s); re-decoding with ffmpeg",
        decoded,
        duration,
        os.path.basename(path),
    )
    return False


def decode_with_soundfile(path: str) -> np.ndarray:
    """Decode with libsndfile. Raises ``MediaDecodeError`` when it cannot."""
    import soundfile as sf

    try:
        info = sf.info(path)
    except Exception:
        info = None
    if info is not None and getattr(info, "duration", None):
        duration = float(info.duration)
        if duration > MAX_DECODE_SECONDS:
            raise MediaTooLongError(
                f"the recording is {duration / 3600:.1f} h long; "
                f"split it into shorter parts (under {MAX_DECODE_SECONDS // 3600} h) first"
            )
        # libsndfile decodes at the file's own rate and channel count, so
        # a long stereo file needs far more memory than the result.  In
        # that case ffmpeg is the right decoder: it converts while it
        # decodes and only the 16 kHz mono array is materialized.
        frames = int(getattr(info, "frames", 0) or 0)
        channels = int(getattr(info, "channels", 1) or 1)
        if frames and frames * channels * 4 > MAX_DECODE_BYTES:
            raise MediaDecodeError(
                "soundfile would need too much memory for this file"
            )
    try:
        data, sample_rate = sf.read(path, dtype="float32", always_2d=False)
    except Exception as exc:
        raise MediaDecodeError(f"soundfile could not read the file ({exc})") from exc
    if data is None or sample_rate is None:
        raise MediaDecodeError("soundfile returned no audio")
    arr = _to_mono(data)
    return resample_mono(arr, int(sample_rate), TARGET_SAMPLE_RATE)


def _ffmpeg_command(path: str) -> list[str]:
    """The ffmpeg argv used for every decode of a media file."""
    return [
        ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", path,
        "-vn",                                   # ignore video streams
        "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE),
        "-f", "f32le", "pipe:1",
    ]


def probe_media_seconds(path: str) -> Optional[float]:
    """Duration of a media file in seconds, or ``None`` when unknown.

    ffprobe understands every container; libsndfile is the fallback for
    the plain audio formats.  ``None`` means "unknown", not "zero".
    """
    duration = probe_duration_seconds(path)
    if duration:
        return duration
    try:
        import soundfile as sf

        value = float(sf.info(path).duration)
        return value if value > 0 else None
    except Exception:
        return None


def iter_media_blocks(
    path: str, block_seconds: float = 600.0
) -> "Iterator[np.ndarray]":
    """Stream a media file as 16 kHz mono blocks of ``block_seconds``.

    Only one block is in memory at a time, so a recording of *any*
    length can be transcribed: the caller sends one block per request
    instead of uploading the whole file.  That is what removes the
    file-length ceiling -- the limit becomes the caller's patience, not
    the client's RAM.

    ffmpeg converts to 16 kHz mono while it decodes, so the blocks are
    ready to use.  Formats ffmpeg cannot read raise
    ``MediaDecodeError``; the caller then falls back to the in-memory
    decoder.
    """
    if ffmpeg_path() is None:
        raise MediaDecodeError(
            "ffmpeg is not installed, so long files cannot be streamed"
        )
    block_samples = max(1, int(float(block_seconds) * TARGET_SAMPLE_RATE))
    proc = subprocess.Popen(
        _ffmpeg_command(path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=_creation_flags(),
    )
    pending = np.empty(0, dtype=np.float32)
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(FFMPEG_CHUNK_BYTES)
            if not raw:
                break
            usable = len(raw) - (len(raw) % 4)
            if not usable:
                continue
            pending = np.concatenate(
                (pending, np.frombuffer(raw[:usable], dtype=np.float32))
            )
            while pending.size >= block_samples:
                yield pending[:block_samples]
                pending = pending[block_samples:]
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
    if proc.returncode not in (0, None):
        detail = ""
        try:
            if proc.stderr is not None:
                detail = proc.stderr.read().decode("utf-8", errors="replace").strip()
        except Exception:
            detail = ""
        detail = detail.splitlines()[-1] if detail else f"exit code {proc.returncode}"
        raise MediaDecodeError(f"ffmpeg could not decode the file ({detail})")
    if pending.size:
        yield pending


def decode_with_ffmpeg(path: str) -> np.ndarray:
    """Decode any container ffmpeg understands into 16 kHz mono float32.

    Video is dropped, audio is downmixed and resampled in one pass, so
    the client never materialises a full-rate copy of the file.
    """
    ffmpeg = ffmpeg_path()
    if ffmpeg is None:
        raise MediaDecodeError(
            "ffmpeg is not installed, so video files (MP4/MKV/AVI/MOV/WEBM) "
            "cannot be decoded"
        )
    duration = probe_duration_seconds(path)
    if duration is not None and duration > MAX_DECODE_SECONDS:
        hours = MAX_DECODE_SECONDS / 3600
        raise MediaTooLongError(
            f"the recording is {duration / 3600:.1f} h long; "
            f"split it into shorter parts (under {hours:.0f} h) first"
        )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", path,
        "-vn",                                   # ignore video streams
        "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE),
        "-f", "f32le", "pipe:1",
    ]
    # Stream the output in chunks: a six-hour recording is 1.4 GB of
    # float32, and buffering the raw pipe as well would double that.
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=_creation_flags(),
    )
    chunks: list[np.ndarray] = []
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(FFMPEG_CHUNK_BYTES)
            if not raw:
                break
            usable = len(raw) - (len(raw) % 4)
            if usable:
                chunks.append(
                    np.frombuffer(raw[:usable], dtype=np.float32).copy()
                )
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
    try:
        proc.wait(timeout=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        raise MediaDecodeError("ffmpeg timed out while decoding the file") from exc
    except FileNotFoundError as exc:
        raise MediaDecodeError("ffmpeg could not be started") from exc
    if proc.returncode != 0:
        detail = (proc.stderr.read() if proc.stderr else b"")
        detail = detail.decode("utf-8", errors="replace").strip()
        detail = detail.splitlines()[-1] if detail else f"exit code {proc.returncode}"
        raise MediaDecodeError(f"ffmpeg could not decode the file ({detail})")
    if not chunks:
        raise MediaDecodeError("the file contains no audio track")
    data = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
    if data.size == 0:
        raise MediaDecodeError("the file contains no audio track")
    return data


def decode_media_file(path: str) -> np.ndarray:
    """Decode ``path`` to 16 kHz mono float32.

    libsndfile first (fast, dependency-free), ffmpeg second (video
    containers, exotic codecs).  Raises ``MediaDecodeError`` with a
    user-facing reason when neither can read the file.
    """
    if not path or not os.path.isfile(path):
        raise MediaDecodeError("the file no longer exists")
    try:
        audio = decode_with_soundfile(path)
    except MediaTooLongError:
        raise
    except MediaDecodeError as soundfile_error:
        logger.info(
            "soundfile cannot read %s (%s); trying ffmpeg",
            path,
            soundfile_error,
        )
        try:
            audio = decode_with_ffmpeg(path)
        except MediaTooLongError:
            raise
        except MediaDecodeError as ffmpeg_error:
            hint = str(soundfile_error).split("(")[-1].rstrip(")")[:80]
            raise MediaDecodeError(
                f"{ffmpeg_error} [libsndfile: {hint}]"
            ) from ffmpeg_error
    else:
        # libsndfile can also "succeed" on a VBR MP3 and hand back only
        # the first frame.  Compare against the real container duration
        # and re-decode with ffmpeg when the two disagree.
        if ffmpeg_path() is not None and not _decoded_length_matches(
            path, audio, probe_duration_seconds(path)
        ):
            try:
                audio = decode_with_ffmpeg(path)
            except MediaDecodeError:
                logger.warning(
                    "Could not re-decode %s with ffmpeg; keeping the "
                    "libsndfile result",
                    path,
                )
    if audio.size == 0:
        raise MediaDecodeError("the file contains no audio")
    if audio.size > MAX_DECODE_SECONDS * TARGET_SAMPLE_RATE:
        raise MediaDecodeError(
            f"the recording is longer than {MAX_DECODE_SECONDS // 3600} h"
        )
    return audio


__all__ = [
    "MAX_DECODE_SECONDS",
    "TARGET_SAMPLE_RATE",
    "MediaDecodeError",
    "MediaTooLongError",
    "decode_media_file",
    "decode_with_ffmpeg",
    "decode_with_soundfile",
    "ffmpeg_path",
    "ffprobe_path",
    "probe_duration_seconds",
    "resample_mono",
]
