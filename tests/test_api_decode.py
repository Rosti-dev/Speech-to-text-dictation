"""Tests for server-side audio decode robustness (/asr upload path).

Covers the 2026-09-12 Android incident: phone Opus chunks failed with
HTTP 400 from two independent causes --
  1. libsndfile rejecting malformed/truncated containers, and
  2. a broken librosa install (Numba vs NumPy) turning EVERY non-16kHz
     upload into a 400, since resampling had no fallback.
"""

from __future__ import annotations

import shutil
import subprocess
import sys

import numpy as np
import pytest

from src import api_server


def _sine_wav_bytes(rate=16000, seconds=1.0) -> bytes:
    import io

    import soundfile as sf

    t = np.arange(int(rate * seconds), dtype=np.float32) / rate
    buf = io.BytesIO()
    sf.write(buf, (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), rate, format="WAV")
    return buf.getvalue()


def _opus_bytes_or_skip(tmp_path, seconds=1.0):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not available")
    out = tmp_path / "t.opus"
    proc = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}",
         "-c:a", "libopus", "-b:a", "32k", str(out)],
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0 or not out.exists():
        pytest.skip("could not synthesize opus fixture")
    return out.read_bytes()


def test_ffmpeg_fallback_hides_console_window():
    """The host runs under pythonw (no console); without
    CREATE_NO_WINDOW every ffmpeg fallback flashes a terminal window on
    the user's desktop (reported 2026-09-13: "a terminal pops up
    constantly while streaming"). The fallback must request a hidden
    child on Windows and stay portable elsewhere.
    """
    import os
    from types import SimpleNamespace
    from unittest.mock import patch

    fake = SimpleNamespace(
        returncode=0,
        stdout=np.zeros(8, dtype=np.float32).tobytes(),
        stderr=b"",
    )
    with patch("shutil.which", return_value="ffmpeg"), patch(
        "subprocess.run", return_value=fake
    ) as run:
        out, sr = api_server._decode_with_ffmpeg(b"not-really-audio")

    assert sr == api_server.TARGET_SAMPLE_RATE
    assert out.size == 8
    kwargs = run.call_args.kwargs
    assert "creationflags" in kwargs
    if os.name == "nt":
        assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["creationflags"] == 0


def test_resample_mono_without_librosa(monkeypatch):
    """48kHz -> 16kHz must work even when librosa is unimportable."""
    monkeypatch.setitem(sys.modules, "librosa", None)
    # Force re-import attempt to hit the None entry.
    for mod in [m for m in list(sys.modules) if m == "librosa"]:
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setitem(sys.modules, "librosa", None)
    sr_in, sr_out = 48000, 16000
    t = np.arange(sr_in, dtype=np.float32) / sr_in
    audio = np.sin(2 * np.pi * 440 * t).astype(np.float32)
    out = api_server._resample_mono(audio, sr_in, sr_out)
    assert out.dtype == np.float32
    assert len(out) == sr_out  # 1 second


def test_audio_bytes_to_numpy_resamples_opus_without_librosa(monkeypatch, tmp_path):
    """End-to-end for the incident shape: valid Opus @48kHz, no librosa."""
    opus = _opus_bytes_or_skip(tmp_path)
    monkeypatch.setitem(sys.modules, "librosa", None)
    for mod in [m for m in list(sys.modules) if m == "librosa"]:
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setitem(sys.modules, "librosa", None)
    out = api_server._audio_bytes_to_numpy(opus, "chunk_0001.ogg")
    assert out.dtype == np.float32
    # ~1s at 16kHz (Opus encoder delay trims a few ms -- allow margin).
    assert 15000 <= len(out) <= 17000


def test_decode_with_ffmpeg_rejects_garbage():
    with pytest.raises(RuntimeError):
        api_server._decode_with_ffmpeg(b"\x00\x01\x02not-audio")


def test_audio_bytes_garbage_raises():
    with pytest.raises(RuntimeError):
        api_server._audio_bytes_to_numpy(b"\x00\x01\x02not-audio", "chunk_0001.ogg")


def test_save_failed_upload_caps_file_count(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for _ in range(12):
        api_server._save_failed_upload(b"0123456789", "chunk_0001.ogg")
    saved = list(tmp_path.glob("transcripts/failed_upload_*"))
    assert 1 <= len(saved) <= 10
    assert all(p.stat().st_size <= 2 * 1024 * 1024 for p in saved)


def test_save_failed_upload_never_raises(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    # Unwritable location must not propagate.
    monkeypatch.setattr(
        api_server.Path, "mkdir", lambda *a, **k: (_ for _ in ()).throw(OSError("nope"))
    )
    api_server._save_failed_upload(b"xx", "a.ogg")  # must not raise


# ---------------------------------------------------------------------------
# MP3 uploads (2026-10-20)
# ---------------------------------------------------------------------------


def _mp3_bytes_or_skip(tmp_path, seconds=4.0, vbr=True):
    """A VBR MP3 with a Xing header -- the shape libsndfile mis-decodes."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not available")
    out = tmp_path / "clip.mp3"
    args = [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "libmp3lame"]
    if vbr:
        args += ["-q:a", "2"]
    else:
        args += ["-b:a", "128k"]
    proc = subprocess.run(
        [*args, str(out)], capture_output=True, timeout=60
    )
    if proc.returncode != 0 or not out.exists():
        pytest.skip("could not synthesize mp3 fixture")
    return out.read_bytes()


def test_mp3_upload_is_not_truncated_to_the_first_frame(tmp_path):
    """libsndfile 1.2.x returns only the first frame of a VBR MP3.

    The upload then transcribed only the first ~0.9 s of a ~4.7 s
    recording.  The host must decode the whole file.
    """
    mp3 = _mp3_bytes_or_skip(tmp_path)
    out = api_server._audio_bytes_to_numpy(mp3, "clip.mp3")
    seconds = len(out) / float(api_server.TARGET_SAMPLE_RATE)
    assert seconds > 3.5, f"mp3 upload decoded only {seconds:.2f}s"


def test_mp3_is_detected_by_magic_bytes_and_by_name():
    assert api_server._looks_like_mp3(b"ID3\x04\x00\x00\x00", "audio.bin")
    assert api_server._looks_like_mp3(b"\xff\xfb\x90\x64", "audio.bin")
    assert api_server._looks_like_mp3(b"RIFF....", "clip.mp3")
    assert not api_server._looks_like_mp3(b"RIFF....", "clip.wav")
    assert not api_server._looks_like_mp3(b"OggS....", "chunk.ogg")


def test_wav_upload_still_uses_libsndfile_only(monkeypatch):
    """Only MP3 uploads pay for the ffmpeg subprocess."""
    def explode(*_args, **_kwargs):
        raise AssertionError("ffmpeg must not be used for a WAV upload")

    monkeypatch.setattr(api_server, "_decode_with_ffmpeg", explode)
    out = api_server._audio_bytes_to_numpy(_sine_wav_bytes(), "clip.wav")
    assert len(out) == 16000


# ---------------------------------------------------------------------------
# Empty-transcript diagnostics (2026-10-26: the phone uploaded, the host
# answered 200, and the transcript was empty -- with no way to tell a
# silent microphone from a codec mismatch afterwards)
# ---------------------------------------------------------------------------


def test_audio_level_tells_silence_from_signal():
    assert api_server._audio_level([np.zeros(1600, dtype=np.float32)]) == (0.0, 0.0)
    peak, rms = api_server._audio_level(
        [np.full(1600, 0.5, dtype=np.float32)]
    )
    assert peak == pytest.approx(0.5)
    assert rms == pytest.approx(0.5)
    assert api_server._audio_level([]) == (0.0, 0.0)


def test_audio_level_handles_multiple_segments():
    quiet = np.full(800, 0.1, dtype=np.float32)
    loud = np.full(800, 0.8, dtype=np.float32)
    peak, rms = api_server._audio_level([quiet, loud])
    assert peak == pytest.approx(0.8)
    assert rms == pytest.approx(((0.1**2 + 0.8**2) / 2) ** 0.5)


def test_empty_transcript_upload_is_kept_and_bounded(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for index in range(7):
        api_server._save_empty_transcript_upload(
            b"audio-bytes", f"chunk_{index}.ogg", 4.0, 0.12
        )
    saved = sorted(tmp_path.glob("transcripts/empty_transcript_*"))
    assert len(saved) == 5
    assert all(p.stat().st_size <= 2 * 1024 * 1024 for p in saved)
