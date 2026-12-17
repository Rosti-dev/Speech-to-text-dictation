"""Tests for the streaming worker's natural-chunking logic.

Covers:
- ``_streaming_trailing_silence_samples`` (RMS-based silence tail detection)
- The chunk boundary selection (natural pause cut vs hard cap vs idle
  silence consumption) used by ``_streaming_worker_loop``.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from src.main import Application


def _make_audio(speech_seconds: float, silence_seconds: float,
                sample_rate: int = 16000) -> np.ndarray:
    """Build a buffer of ``speech_seconds`` of white-ish noise followed by
    ``silence_seconds`` of digital zeros."""
    speech = np.random.default_rng(42).normal(
        0, 0.05, int(speech_seconds * sample_rate)
    ).astype(np.float32)
    silence = np.zeros(int(silence_seconds * sample_rate), dtype=np.float32)
    return np.concatenate([speech, silence])


def _make_app() -> Application:
    """A bare Application instance with just the streaming state wired up."""
    app = Application.__new__(Application)
    app._streaming_lock = threading.RLock()
    app._streaming_transcribe_lock = threading.Lock()
    app._streaming_finalize_lock = threading.RLock()
    app._streaming_processed_samples = 0
    app._streaming_text_parts = []
    app._streaming_session_id = 1
    app._streaming_stop_event = threading.Event()
    app._streaming_active = True
    app._streaming_chunk_seconds = 20.0
    app._streaming_min_chunk_seconds = 2.0
    app._streaming_worker_interval = 0.5
    app._streaming_silence_seconds = 5.0
    app._streaming_silence_rms_threshold = 0.01
    app.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )
    return app


class TestTrailingSilenceSamples:
    def test_empty_audio_returns_zero(self):
        app = _make_app()
        assert app._streaming_trailing_silence_samples(
            np.array([], dtype=np.float32), 16000, 0.01
        ) == 0

    def test_all_speech_returns_zero(self):
        app = _make_app()
        audio = _make_audio(speech_seconds=3.0, silence_seconds=0.0)
        assert app._streaming_trailing_silence_samples(
            audio, 16000, 0.01
        ) == 0

    def test_trailing_silence_counted(self):
        app = _make_app()
        audio = _make_audio(speech_seconds=3.0, silence_seconds=5.0)
        # The trailing silence is the zero tail, within one frame (0.1s) of
        # exactly 5s of samples.
        assert app._streaming_trailing_silence_samples(
            audio, 16000, 0.01
        ) == 5 * 16000

    def test_short_silence_tail_returned(self):
        app = _make_app()
        audio = _make_audio(speech_seconds=2.0, silence_seconds=0.5)
        assert app._streaming_trailing_silence_samples(
            audio, 16000, 0.01
        ) == 0.5 * 16000

    def test_speech_after_silence_ends_in_speech(self):
        app = _make_app()
        # 1s silence, then 2s speech: tail must count as 0 silence.
        audio = np.concatenate(
            [
                np.zeros(16000, dtype=np.float32),
                _make_audio(speech_seconds=2.0, silence_seconds=0.0),
            ]
        )
        assert app._streaming_trailing_silence_samples(
            audio, 16000, 0.01
        ) == 0


class TestChunkBoundarySelection:
    """Exercise the real ``_streaming_chunk_end`` boundary-selection method."""

    def _decide(self, app, total, start, trailing_silence):
        chunk_samples = int(app._streaming_chunk_seconds * app._config_sr)
        silence_samples = int(app._streaming_silence_seconds * app._config_sr)
        return app._streaming_chunk_end(
            total,
            start,
            trailing_silence,
            chunk_samples=chunk_samples,
            silence_samples=silence_samples,
        )

    def test_natural_pause_cut(self):
        app = _make_app()
        app._config_sr = 16000
        sr = app._config_sr
        # 5s of speech accumulated, 6s of trailing silence -> cut at speech end.
        total = 11 * sr
        start = 0
        end = self._decide(app, total, start, trailing_silence=6 * sr)
        assert end == 5 * sr

    def test_hard_cap_when_no_pause(self):
        app = _make_app()
        app._config_sr = 16000
        sr = app._config_sr
        # Long unbroken speech, tiny trailing silence -> hard cap.
        total = 30 * sr
        start = 0
        end = self._decide(app, total, start, trailing_silence=0)
        assert end == app._streaming_chunk_seconds * sr

    def test_idle_silence_is_consumed(self):
        app = _make_app()
        app._config_sr = 16000
        sr = app._config_sr
        # Entirely silent buffer -> no transcription (None = consume only).
        total = 10 * sr
        start = 0
        end = self._decide(app, total, start, trailing_silence=total)
        assert end is None

    def test_accumulates_when_not_enough_silence_or_cap(self):
        app = _make_app()
        app._config_sr = 16000
        sr = app._config_sr
        # 3s of speech, 1s of trailing silence: not a pause, not the cap.
        total = 4 * sr
        start = 0
        end = self._decide(app, total, start, trailing_silence=1 * sr)
        assert end is None
