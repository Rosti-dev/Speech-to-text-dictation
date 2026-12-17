"""Client-side media file transcription: containers, decoding and drops.

Real media files are generated with ffmpeg when it is installed; the
ffmpeg cases skip otherwise.  No model, GPU, clipboard or keyboard
input is involved -- decoding is the only thing under test.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.audio import decode as decode_module
from src.audio.decode import (
    MAX_DECODE_SECONDS,
    TARGET_SAMPLE_RATE,
    MediaDecodeError,
    decode_media_file,
)
from src.floating_window import SUPPORTED_DROP_EXTENSIONS, FloatingWindow
from src.main import Application

FFMPEG = shutil.which("ffmpeg")

needs_ffmpeg = pytest.mark.skipif(
    FFMPEG is None, reason="ffmpeg is not installed on this machine"
)


def _write_wav(path) -> str:
    import soundfile as sf

    samples = (0.2 * np.sin(
        2 * np.pi * 440 * np.arange(TARGET_SAMPLE_RATE * 2) / TARGET_SAMPLE_RATE
    )).astype(np.float32)
    sf.write(str(path), samples, TARGET_SAMPLE_RATE)
    return str(path)


def _write_ffmpeg_media(path, extra_args=(), seconds=2) -> str:
    subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            *extra_args,
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return str(path)


# ---------------------------------------------------------------------------
# Container coverage
# ---------------------------------------------------------------------------


def test_supported_containers_cover_obs_and_common_video_formats():
    # OBS records to MKV by default; the other video containers are the
    # ones people actually drop on the island.
    for ext in (".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".wmv", ".ts", ".flv"):
        assert ext in SUPPORTED_DROP_EXTENSIONS
    for ext in (".wav", ".mp3", ".ogg", ".opus", ".flac", ".m4a", ".aac"):
        assert ext in SUPPORTED_DROP_EXTENSIONS
    # Documents are not media: they must be rejected, not decoded.
    for ext in (".txt", ".pdf", ".docx", ".zip", ".exe"):
        assert ext not in SUPPORTED_DROP_EXTENSIONS


def test_dropped_video_container_reaches_the_transcribe_handler(monkeypatch):
    paths = ["C:/recordings/session.mkv"]
    finished = {}

    class FakeShell32:
        def DragQueryFileW(self, _hdrop, index, buf, _length):
            if index == 0xFFFFFFFF:
                return len(paths)
            value = paths[index]
            if buf is None:
                return len(value) + 1
            buf.value = value
            return len(value) + 1

        def DragFinish(self, _hdrop):
            finished["done"] = True

    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(shell32=FakeShell32())
    )

    received = []
    window = FloatingWindow(
        on_toggle=lambda: None, on_transcribe_file=received.append
    )
    window._on_drop_files(1234)

    assert received == ["C:/recordings/session.mkv"]
    assert finished.get("done") is True


def test_drop_reports_an_unsupported_file_instead_of_failing_silently(monkeypatch):
    """A rejected drop must be visible: silence looks like a broken drop."""
    paths = ["C:/notes/todo.txt"]

    class FakeShell32:
        def DragQueryFileW(self, _hdrop, index, buf, _length):
            if index == 0xFFFFFFFF:
                return len(paths)
            value = paths[index]
            if buf is None:
                return len(value) + 1
            buf.value = value
            return len(value) + 1

        def DragFinish(self, _hdrop):
            return None

    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(shell32=FakeShell32())
    )

    received = []
    window = FloatingWindow(
        on_toggle=lambda: None, on_transcribe_file=received.append
    )
    notices = []
    monkeypatch.setattr(window, "show_notice", lambda text, **kw: notices.append(text))
    window._on_drop_files(1234)

    assert received == []
    assert notices and "todo.txt" in notices[0]


def test_drop_keeps_long_paths_intact(monkeypatch):
    """A fixed 260-byte buffer truncated deep paths into "no extension"."""
    deep = "C:/" + ("a-folder-name/" * 30) + "recording.mp3"
    paths = [deep]

    class FakeShell32:
        def DragQueryFileW(self, _hdrop, index, buf, _length):
            if index == 0xFFFFFFFF:
                return len(paths)
            value = paths[index]
            if buf is None:
                return len(value) + 1
            buf.value = value
            return len(value) + 1

        def DragFinish(self, _hdrop):
            return None

    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(shell32=FakeShell32())
    )

    received = []
    window = FloatingWindow(
        on_toggle=lambda: None, on_transcribe_file=received.append
    )
    window._on_drop_files(1234)

    assert received == [deep]
    assert received[0].endswith(".mp3")


def test_unsupported_dropped_file_is_ignored(monkeypatch):
    paths = ["C:/notes/todo.txt"]

    class FakeShell32:
        def DragQueryFileW(self, _hdrop, index, buf, _length):
            if index == 0xFFFFFFFF:
                return len(paths)
            value = paths[index]
            if buf is None:
                return len(value) + 1
            buf.value = value
            return len(value) + 1

        def DragFinish(self, _hdrop):
            return None

    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(shell32=FakeShell32())
    )

    received = []
    window = FloatingWindow(
        on_toggle=lambda: None, on_transcribe_file=received.append
    )
    window._on_drop_files(1234)

    assert received == []


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------


def test_wave_file_decodes_to_16k_mono(tmp_path):
    path = _write_wav(tmp_path / "speech.wav")
    audio = decode_media_file(path)
    assert audio.dtype == np.float32
    assert audio.ndim == 1
    assert abs(audio.size - TARGET_SAMPLE_RATE * 2) < 100


@needs_ffmpeg
@pytest.mark.parametrize(
    "name,extra",
    [
        ("clip.mp4", ["-c:a", "aac", "-b:a", "64k"]),
        ("clip.mkv", ["-c:a", "aac", "-b:a", "64k"]),
        ("clip.m4v", ["-c:a", "aac", "-b:a", "64k"]),
        ("clip.ogg", ["-c:a", "libvorbis"]),
        ("clip.opus", ["-c:a", "libopus"]),
        ("clip.webm", ["-c:a", "libopus"]),
        ("clip.mov", ["-c:a", "aac", "-b:a", "64k"]),
    ],
)
def test_media_containers_decode_via_ffmpeg(tmp_path, name, extra):
    path = _write_ffmpeg_media(tmp_path / name, extra)
    audio = decode_media_file(path)
    assert audio.size > 0
    assert audio.dtype == np.float32
    # ~2 s of audio, whatever the container's native sample rate was.
    assert abs(audio.size / TARGET_SAMPLE_RATE - 2.0) < 0.5


@needs_ffmpeg
def test_video_container_with_picture_is_decoded_audio_only(tmp_path):
    path = _write_ffmpeg_media(
        tmp_path / "obs.mkv",
        [
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-b:a", "64k",
        ],
    )
    audio = decode_media_file(path)
    assert audio.size > 0
    assert np.isfinite(audio).all()


def test_missing_file_reports_a_readable_reason(tmp_path):
    with pytest.raises(MediaDecodeError) as excinfo:
        decode_media_file(str(tmp_path / "nope.mp4"))
    assert "exist" in str(excinfo.value)


def test_missing_ffmpeg_is_reported_instead_of_crashing(monkeypatch, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not really a video")
    monkeypatch.setattr(decode_module, "ffmpeg_path", lambda: None)
    monkeypatch.setattr(
        decode_module,
        "decode_with_soundfile",
        lambda _path: (_ for _ in ()).throw(MediaDecodeError("soundfile said no")),
    )
    with pytest.raises(MediaDecodeError) as excinfo:
        decode_media_file(str(path))
    assert "ffmpeg" in str(excinfo.value)


def test_over_long_audio_recording_is_refused_before_it_exhausts_memory(monkeypatch, tmp_path):
    import soundfile as sf

    monkeypatch.setattr(
        sf, "info",
        lambda _path: SimpleNamespace(duration=float(MAX_DECODE_SECONDS + 60)),
    )
    path = tmp_path / "long.wav"
    _write_wav(path)
    with pytest.raises(MediaDecodeError) as excinfo:
        decode_media_file(str(path))
    assert "h" in str(excinfo.value)


@needs_ffmpeg
def test_over_long_video_recording_is_refused_before_it_exhausts_memory(monkeypatch, tmp_path):
    monkeypatch.setattr(
        decode_module,
        "probe_duration_seconds",
        lambda _path: float(MAX_DECODE_SECONDS + 60),
    )
    path = _write_ffmpeg_media(tmp_path / "long.mkv", ["-c:a", "aac", "-b:a", "64k"])
    with pytest.raises(MediaDecodeError) as excinfo:
        decode_media_file(path)
    assert "h" in str(excinfo.value)


def test_client_ceiling_matches_the_host_ceiling():
    """A recording the host would accept must not be rejected on the client."""
    from src.api_server import MAX_AUDIO_SECONDS

    assert MAX_DECODE_SECONDS == MAX_AUDIO_SECONDS


@needs_ffmpeg
def test_a_long_file_streams_in_blocks_without_a_length_limit(tmp_path):
    """The stream keeps the memory flat, so the length stops mattering."""
    path = _write_ffmpeg_media(
        tmp_path / "long.m4a", ["-c:a", "aac", "-b:a", "32k"], seconds=25
    )
    blocks = list(decode_module.iter_media_blocks(path, 10.0))
    assert len(blocks) >= 2
    assert sum(block.size for block in blocks) / TARGET_SAMPLE_RATE == pytest.approx(
        25, abs=1.0
    )
    # Every block is 16 kHz mono float32.
    for block in blocks:
        assert block.dtype == np.float32
        assert block.ndim == 1


@needs_ffmpeg
def test_probe_media_seconds_reads_the_container_length(tmp_path):
    path = _write_ffmpeg_media(tmp_path / "clip.m4a", ["-c:a", "aac"], seconds=7)
    assert decode_module.probe_media_seconds(path) == pytest.approx(7, abs=0.5)


def test_a_file_longer_than_six_hours_is_refused(monkeypatch, tmp_path):
    import soundfile as sf

    monkeypatch.setattr(
        sf,
        "info",
        lambda _path: SimpleNamespace(
            duration=float(MAX_DECODE_SECONDS + 3600), frames=0, channels=1
        ),
    )
    path = _write_wav(tmp_path / "epic.wav")
    with pytest.raises(MediaDecodeError) as excinfo:
        decode_media_file(path)
    assert "h" in str(excinfo.value)


def test_a_long_stereo_file_is_decoded_with_ffmpeg_not_libsndfile(monkeypatch, tmp_path):
    """libsndfile would need gigabytes for a long stereo file.

    ffmpeg converts to 16 kHz mono while decoding, so only the final
    array exists in memory.
    """
    import soundfile as sf

    path = tmp_path / "long_stereo.wav"
    seconds = 30
    rate = 44100
    data = np.zeros((rate * seconds, 2), dtype=np.float32)
    sf.write(str(path), data, rate)

    calls = []
    original = decode_module.decode_with_soundfile

    def spy(file_path):
        calls.append(file_path)
        return original(file_path)

    monkeypatch.setattr(decode_module, "decode_with_soundfile", spy)
    # Pretend the file is long enough to blow the memory budget.
    monkeypatch.setattr(
        decode_module, "MAX_DECODE_BYTES", 1024
    )
    audio = decode_media_file(str(path))
    assert audio.size > 0
    # libsndfile was tried first and refused because of the memory budget.
    assert calls == [str(path)]


@needs_ffmpeg
def test_vbr_mp3_is_not_truncated_to_the_first_frame(tmp_path):
    """libsndfile 1.2.x returns only the first frame of a VBR MP3.

    It does not fail -- it silently hands back ~0.9 s of a ~4.7 s
    recording, so the transcript would cover a fraction of the file.
    The client must notice the length mismatch and re-decode.
    """
    path = _write_ffmpeg_media(
        tmp_path / "vbr.mp3", ["-c:a", "libmp3lame", "-q:a", "2"], seconds=5
    )
    audio = decode_media_file(path)
    seconds = audio.size / float(TARGET_SAMPLE_RATE)
    assert seconds > 4.5, f"the mp3 decoded to only {seconds:.2f}s"


@needs_ffmpeg
def test_truncated_mp3_decodes_to_what_is_actually_there(tmp_path):
    path = _write_ffmpeg_media(
        tmp_path / "cut.mp3", ["-c:a", "libmp3lame", "-b:a", "128k"]
    )
    data = open(path, "rb").read()
    cut = tmp_path / "cut_short.mp3"
    cut.write_bytes(data[: len(data) // 3])
    audio = decode_media_file(str(cut))
    # Never longer than the original, and not empty.
    assert 0 < audio.size < decode_media_file(path).size


def test_resample_keeps_the_expected_length_for_a_non_16k_source():
    from src.audio.decode import resample_mono

    audio = np.zeros(44100, dtype=np.float32)
    out = resample_mono(audio, 44100, TARGET_SAMPLE_RATE)
    assert abs(out.size - 16000) <= 1


# ---------------------------------------------------------------------------
# Client wiring
# ---------------------------------------------------------------------------


def _app_stub():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._last_decode_error = ""
    return app


def test_client_decode_returns_audio_for_a_real_file(tmp_path):
    app = _app_stub()
    path = _write_wav(tmp_path / "speech.wav")
    audio = app._decode_audio_file(path)
    assert audio is not None and audio.size > 0
    assert app._last_decode_error == ""


def test_client_decode_keeps_a_reason_for_the_user(tmp_path):
    app = _app_stub()
    assert app._decode_audio_file(str(tmp_path / "missing.mp4")) is None
    assert app._last_decode_error
    assert "exist" in app._last_decode_error


def test_dropped_file_transcription_reports_the_decode_reason(tmp_path):
    from src.state import AppState, StateManager

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._last_decode_error = ""
    app.state = StateManager()
    app._stop_batch_preview = MagicMock()
    app._update_active_api_endpoint_output_destination = MagicMock()
    app._floating_controller = None
    app._update_floating_state = MagicMock()
    app.tray = MagicMock()
    app._last_transcription = ""
    app._finish_dropped_transcription = MagicMock()

    app._decode_audio_file = MagicMock(return_value=None)
    app._last_decode_error = "ffmpeg is not installed"

    class ImmediateThread:
        def __init__(self, target=None, **_kwargs):
            self._target = target

        def start(self):
            self._target()

        def is_alive(self):
            return False

    with patch("src.main.threading.Thread", ImmediateThread):
        app._transcribe_dropped_file(str(tmp_path / "clip.mkv"))

    app._decode_audio_file.assert_called_once()
    text = app._finish_dropped_transcription.call_args.args[1]
    error = app._finish_dropped_transcription.call_args.kwargs["error"]
    assert error is True
    assert "ffmpeg is not installed" in text
    assert app.state.state == AppState.IDLE
