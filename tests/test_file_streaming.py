"""Long media files are streamed in blocks, and the log stays readable.

Covers the 2026-10-20 follow-ups:
  * a multi-hour recording is transcribed block by block instead of one
    enormous upload, so there is no file-length limit and the host is
    never blocked for minutes;
  * a block that fails is queued for later delivery instead of losing
    the whole file;
  * third-party INFO noise (NeMo's per-second "Lhotse CutSet" lines) no
    longer fills the log, while warnings and our own records survive.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.main import Application


# ---------------------------------------------------------------------------
# The client streams long files
# ---------------------------------------------------------------------------


def _app_stub():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._last_decode_error = ""
    return app


def _block(seconds: float = 600.0) -> np.ndarray:
    return np.zeros(int(seconds * 16000), dtype=np.float32)


def test_a_long_file_is_transcribed_in_blocks_and_joined(monkeypatch):
    import src.audio.decode as decode_module

    app = _app_stub()
    blocks = [_block(600.0), _block(600.0), _block(120.0)]
    monkeypatch.setattr(
        decode_module, "iter_media_blocks", lambda path, size: iter(blocks)
    )

    sent = []

    def transcribe(audio, source="", max_attempts=None, **_kwargs):
        sent.append((len(audio), source))
        return f"part {len(sent)}."

    app._transcribe_with_retry = transcribe

    text = app._transcribe_streamed_media_file("C:/rec.mkv", 1320.0)

    assert len(sent) == 3
    assert text == "part 1. part 2. part 3."
    # Every block is its own request (its own retry identity).
    assert all(source == "Dropped file block" for _size, source in sent)


def test_a_failing_block_does_not_lose_the_rest_of_the_file(monkeypatch):
    import src.audio.decode as decode_module

    app = _app_stub()
    blocks = [_block(600.0), _block(600.0)]
    monkeypatch.setattr(
        decode_module, "iter_media_blocks", lambda path, size: iter(blocks)
    )

    saved = []
    app._save_failed_audio = lambda audio, **kwargs: saved.append(len(audio))

    calls = {"n": 0}

    def transcribe(audio, source="", max_attempts=None, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("host unreachable")
        return "second half."

    app._transcribe_with_retry = transcribe

    text = app._transcribe_streamed_media_file("C:/rec.mkv", 1200.0)

    assert text == "second half."
    assert saved, "the failed block was not queued for later delivery"


def test_a_short_file_is_sent_as_one_request(monkeypatch):
    import src.audio.decode as decode_module

    app = _app_stub()
    monkeypatch.setattr(
        decode_module, "probe_media_seconds", lambda path: 12.0
    )
    app._decode_audio_file = MagicMock(return_value=_block(12.0))
    app._transcribe_with_retry = MagicMock(return_value="hello world.")

    text = app._transcribe_media_file("C:/short.wav")

    assert text == "hello world."
    app._transcribe_with_retry.assert_called_once()
    assert app._transcribe_with_retry.call_args.kwargs["source"] == "Dropped file"


def test_a_long_file_never_decodes_the_whole_thing(monkeypatch):
    import src.audio.decode as decode_module

    app = _app_stub()
    monkeypatch.setattr(
        decode_module, "probe_media_seconds", lambda path: 7200.0
    )
    app._decode_audio_file = MagicMock(side_effect=AssertionError("must not decode"))
    app._transcribe_with_retry = MagicMock(return_value="ok")
    monkeypatch.setattr(
        decode_module, "iter_media_blocks", lambda path, size: iter([_block(600.0)])
    )

    text = app._transcribe_media_file("C:/two_hours.mkv")

    assert text == "ok"
    app._decode_audio_file.assert_not_called()


def test_a_long_file_that_the_streamer_cannot_read_reports_the_reason(monkeypatch):
    import src.audio.decode as decode_module

    app = _app_stub()
    monkeypatch.setattr(
        decode_module, "probe_media_seconds", lambda path: 7200.0
    )

    def broken(path, size):
        raise decode_module.MediaDecodeError("ffmpeg could not decode the file")
        yield  # pragma: no cover - generator marker

    monkeypatch.setattr(decode_module, "iter_media_blocks", broken)

    with pytest.raises(decode_module.MediaDecodeError):
        app._transcribe_media_file("C:/two_hours.mkv")


# ---------------------------------------------------------------------------
# The log stays readable
# ---------------------------------------------------------------------------


def _record(name: str, level: int, message: str = "x") -> logging.LogRecord:
    return logging.LogRecord(name, level, "path", 1, message, None, None)


def test_third_party_info_noise_is_dropped():
    from src.utils.logging import ThirdPartyNoiseFilter

    filt = ThirdPartyNoiseFilter()
    # NeMo logs through the root logger, once per second.
    assert not filt.filter(_record("root", logging.INFO))
    assert not filt.filter(_record("nv_one_logger.exporter", logging.INFO))
    assert not filt.filter(_record("numexpr.utils", logging.INFO))
    # Our own records survive.
    assert filt.filter(_record("api_server", logging.INFO))
    assert filt.filter(_record("src.main", logging.INFO))
    assert filt.filter(_record("src.audio.decode", logging.INFO))


def test_third_party_warnings_and_errors_are_kept():
    from src.utils.logging import ThirdPartyNoiseFilter

    filt = ThirdPartyNoiseFilter()
    assert filt.filter(_record("root", logging.WARNING))
    assert filt.filter(_record("root", logging.ERROR))
    assert filt.filter(_record("nv_one_logger", logging.WARNING))
