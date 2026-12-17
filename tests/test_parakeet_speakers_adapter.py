"""Tests for the experimental Parakeet + speakers model.

These use fakes and never import torch/NeMo, so they are safe to run while
the live host is running.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np

from src.models.base import MODEL_REGISTRY
from src.models.parakeet import ParakeetAdapter
from src.models.parakeet_speakers import ParakeetSpeakersAdapter


class _FakeAsr:
    def __init__(self) -> None:
        self.transcribe_calls = 0
        self.timestamp_calls = 0
        self.unloaded = False

    def transcribe(self, audio):
        self.transcribe_calls += 1
        return "plain text"

    def transcribe_with_timestamps(self, audio):
        self.timestamp_calls += 1
        return [
            {"word": "Hello", "start": 0.0, "end": 0.5},
            {"word": "world", "start": 0.5, "end": 1.0},
        ]

    def unload(self):
        self.unloaded = True

    @property
    def is_loaded(self):
        return True

    @property
    def device(self):
        return "cpu"


class _FakeDiarizer:
    def __init__(self, *, fail: bool = False, turns=None, running=True) -> None:
        self.fail = fail
        self.calls = 0
        self.closed = False
        self.running = running
        self.turns = turns if turns is not None else [
            (0.0, 0.5, "speaker_0"),
            (0.5, 1.5, "speaker_1"),
        ]

    def diarize(self, audio):
        self.calls += 1
        if self.fail:
            raise RuntimeError("diarization crashed")
        return self.turns

    def close(self):
        self.closed = True

    @property
    def is_running(self):
        return self.running


def _make_adapter(asr, diarizer, *, min_seconds=60.0):
    adapter = ParakeetSpeakersAdapter.__new__(ParakeetSpeakersAdapter)
    adapter._asr = asr
    adapter._diarizer = diarizer
    adapter._device = "cpu"
    adapter._min_seconds = min_seconds
    adapter._include_timestamps = True
    adapter._diarization_model = "fake/model"
    adapter._diarizer_restarted = False
    adapter._worker_generation = 0
    return adapter


def test_short_audio_stays_plain_text():
    asr = _FakeAsr()
    diarizer = _FakeDiarizer()
    adapter = _make_adapter(asr, diarizer)

    text = adapter.transcribe(np.zeros(3 * 16000, dtype=np.float32))

    assert text == "plain text"
    assert diarizer.calls == 0
    assert asr.timestamp_calls == 0


def test_long_audio_is_speaker_labelled():
    asr = _FakeAsr()
    diarizer = _FakeDiarizer()
    adapter = _make_adapter(asr, diarizer)

    text = adapter.transcribe(np.zeros(60 * 16000, dtype=np.float32))

    assert diarizer.calls == 1
    assert asr.timestamp_calls == 1
    assert "Speaker 1" in text
    assert "Speaker 2" in text
    assert "Hello" in text
    assert "world" in text


def test_single_speaker_returns_plain_text():
    asr = _FakeAsr()
    diarizer = _FakeDiarizer(turns=[(0.0, 1.5, "speaker_0")])
    adapter = _make_adapter(asr, diarizer)

    text = adapter.transcribe(np.zeros(60 * 16000, dtype=np.float32))

    assert text == "plain text"
    assert asr.timestamp_calls == 0
    assert diarizer.calls == 1


def test_diarizer_failure_falls_back_to_plain_text():
    asr = _FakeAsr()
    adapter = _make_adapter(asr, _FakeDiarizer(fail=True))

    text = adapter.transcribe(np.zeros(60 * 16000, dtype=np.float32))

    assert text == "plain text"
    assert asr.transcribe_calls == 1


def test_unload_closes_worker_and_asr():
    asr = _FakeAsr()
    diarizer = _FakeDiarizer()
    adapter = _make_adapter(asr, diarizer)

    adapter.unload()

    assert diarizer.closed is True
    assert asr.unloaded is True
    assert adapter._asr is None
    assert adapter._diarizer is None


def test_dead_worker_is_replaced_once():
    asr = _FakeAsr()
    adapter = _make_adapter(asr, _FakeDiarizer(running=False))
    fresh = _FakeDiarizer()
    adapter._start_diarizer = MagicMock(return_value=fresh)

    text = adapter.transcribe(np.zeros(60 * 16000, dtype=np.float32))

    assert adapter._start_diarizer.call_count == 1
    assert fresh.calls == 1
    assert "Speaker 1" in text


def test_dead_worker_after_one_restart_falls_back():
    asr = _FakeAsr()
    adapter = _make_adapter(asr, _FakeDiarizer(running=False))
    adapter._diarizer_restarted = True
    adapter._start_diarizer = MagicMock()

    text = adapter.transcribe(np.zeros(60 * 16000, dtype=np.float32))

    assert text == "plain text"
    adapter._start_diarizer.assert_not_called()


def test_registry_keeps_parakeet_and_adds_experimental_entry():
    assert "parakeet" in MODEL_REGISTRY
    assert "parakeet_speakers" in MODEL_REGISTRY


def test_extract_word_timestamps_prefers_seconds_and_falls_back_to_offsets():
    class _HypSeconds:
        timestamp = {
            "word": [
                {"word": "Hi", "start": 0.1, "end": 0.2},
            ]
        }

    class _HypOffsets:
        timestamp = {
            "word": [
                {"word": "Hi", "start_offset": 10, "end_offset": 20},
            ]
        }

    assert ParakeetAdapter._extract_word_timestamps(_HypSeconds()) == [
        {"word": "Hi", "start": 0.1, "end": 0.2}
    ]
    assert ParakeetAdapter._extract_word_timestamps(_HypOffsets()) == [
        {"word": "Hi", "start": 0.8, "end": 1.6}
    ]


def test_extract_word_timestamps_skips_negative_sentinels():
    class _Hyp:
        timestamp = {
            "word": [
                {"word": "unknown", "start_offset": -1, "end_offset": -1},
                {"word": "ok", "start": 0.2, "end": 0.4},
            ]
        }

    assert ParakeetAdapter._extract_word_timestamps(_Hyp()) == [
        {"word": "ok", "start": 0.2, "end": 0.4}
    ]


def test_transcribe_with_timestamps_parses_nemo_timestamp_dict():
    """NeMo returns ``hyp.timestamp['word']`` (not ``.timestep``).

    The fake model verifies the exact call the adapter makes, and that the
    parsing path works without a real GPU/NeMo import.
    """

    class _Hyp:
        timestamp = {
            "word": [
                {"word": "Hello", "start": 0.0, "end": 0.5},
                {"word": "world", "start": 0.5, "end": 1.0},
            ]
        }

    class _FakeModel:
        def __init__(self) -> None:
            self.kwargs = None

        def transcribe(self, audio, **kwargs):
            self.kwargs = kwargs
            return [_Hyp()]

    adapter = ParakeetAdapter()
    adapter._model = _FakeModel()

    words = adapter.transcribe_with_timestamps(
        np.zeros(16000, dtype=np.float32)
    )

    assert words == [
        {"word": "Hello", "start": 0.0, "end": 0.5},
        {"word": "world", "start": 0.5, "end": 1.0},
    ]
    assert adapter._model.kwargs["timestamps"] is True
