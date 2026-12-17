"""Experimental Parakeet + speaker-diarization composite model.

This is a separate model entry so the normal ``parakeet`` path stays
exactly as it is. Selecting ``parakeet_speakers`` loads Parakeet plus a
worker-isolated diarization model; short dictation still returns plain
text, while longer recordings are rendered as ``Speaker N: ...`` lines
with timestamps.

If the diarization worker fails for any reason, transcription falls back
to plain Parakeet text. Parakeet remains the default model.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import numpy as np

from src.diarize import (
    DEFAULT_DIARIZATION_MODEL,
    DiarizationWorker,
    format_speaker_transcript,
)
from src.models.base import BaseModelAdapter, register_model
from src.models.parakeet import ParakeetAdapter

logger = logging.getLogger(__name__)


@register_model("parakeet_speakers")
class ParakeetSpeakersAdapter(BaseModelAdapter):
    """Parakeet transcription plus optional speaker-labelled turns."""

    def __init__(self) -> None:
        self._asr: Optional[ParakeetAdapter] = None
        self._diarizer: Optional[DiarizationWorker] = None
        self._device = "cpu"
        self._min_seconds = 60.0
        self._include_timestamps = True
        self._diarization_model = DEFAULT_DIARIZATION_MODEL
        self._diarizer_restarted = False
        self._worker_generation = 0

    def load(self, device: str = "auto", **kwargs: Any) -> None:
        self._min_seconds = max(0.0, float(kwargs.get("min_seconds", 60.0)))
        self._include_timestamps = bool(kwargs.get("include_timestamps", True))
        model_id = str(
            kwargs.get("diarization_model") or DEFAULT_DIARIZATION_MODEL
        )

        # A reload must not leave the previous worker (and its GPU memory)
        # running behind the new adapter.
        self.close_worker()
        worker_generation = self._worker_generation
        if self._asr is not None:
            self._asr.unload()
            self._asr = None

        # Parakeet is loaded through its normal adapter, so the proven
        # dictation path is unchanged.
        self._asr = ParakeetAdapter()
        self._asr.load(device=device, **kwargs)
        self._device = self._asr.device

        self._diarization_model = model_id
        self._diarizer_restarted = False
        self._start_diarizer(worker_generation)

    def _start_diarizer(self, generation: int) -> Optional[DiarizationWorker]:
        """Start a fresh worker, or return None when it is unavailable.

        A fresh object is deliberate: a closed/crashed worker may still have
        an EOF marker in its response queue, and ``start()`` on the same
        object would consume that instead of the new child's ready message.
        ``generation`` prevents a shutdown/unload that raced this start from
        leaving an unowned child behind.
        """
        if generation != self._worker_generation:
            return None
        diarizer = DiarizationWorker(self._diarization_model)
        if generation != self._worker_generation:
            diarizer.close()
            return None
        # Publish the worker before start() blocks, so a concurrent
        # shutdown/unload can terminate a worker that is still loading.
        self._diarizer = diarizer
        try:
            logger.info(
                "Starting diarization worker (model=%s); the first load can "
                "take several minutes while the model downloads",
                self._diarization_model,
            )
            diarizer.start()
        except Exception:
            # Experimental feature: never fail the model switch or lose
            # dictation just because diarization is unavailable. Close the
            # half-started child; otherwise a failed startup leaves a
            # process loading Sortformer on the GPU with no owner.
            try:
                diarizer.close()
            except Exception:
                logger.debug(
                    "Could not close failed diarization worker",
                    exc_info=True,
                )
            if self._diarizer is diarizer:
                self._diarizer = None
            logger.warning(
                "Speaker diarization worker unavailable; this model will "
                "return plain Parakeet text",
                exc_info=True,
            )
            return None
        if generation != self._worker_generation:
            # close_worker() ran while start() was blocking; it may have
            # closed this child already, but never leave one behind.
            try:
                diarizer.close()
            except Exception:
                logger.debug(
                    "Could not close raced diarization worker",
                    exc_info=True,
                )
            if self._diarizer is diarizer:
                self._diarizer = None
            return None
        return diarizer

    def transcribe(self, audio: np.ndarray) -> str:
        if self._asr is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if len(audio) == 0:
            return ""

        duration = len(audio) / float(
            getattr(self._asr, "_sample_rate", 16000) or 16000
        )
        if duration < self._min_seconds:
            # Short dictation is single-speaker by nature; labels would
            # only add clutter.
            return self._asr.transcribe(audio)

        diarizer = self._diarizer
        if diarizer is None or not diarizer.is_running:
            # The worker crashed or was never available. Try one fresh
            # worker per model load; if that also fails, keep dictation
            # working with plain text instead of paying a spawn every time.
            self.close_worker()
            generation = self._worker_generation
            if self._diarizer_restarted:
                logger.warning(
                    "Speaker diarization worker is not running; returning "
                    "plain Parakeet text"
                )
                return self._asr.transcribe(audio)
            self._diarizer_restarted = True
            diarizer = self._start_diarizer(generation)
            if diarizer is None:
                return self._asr.transcribe(audio)

        try:
            turns = diarizer.diarize(audio)
            speakers = {
                turn[2]
                for turn in turns
                if isinstance(turn, (tuple, list))
                and len(turn) >= 3
                and turn[2]
            }
            if len(speakers) <= 1:
                # One speaker (or none detected): labels and timestamps
                # would only add clutter to what is effectively a normal
                # dictation recording.
                return self._asr.transcribe(audio)

            words = self._asr.transcribe_with_timestamps(audio)
            if not words:
                return self._asr.transcribe(audio)
            text = format_speaker_transcript(
                words,
                turns,
                include_timestamps=self._include_timestamps,
            )
            return text or self._asr.transcribe(audio)
        except Exception:
            logger.warning(
                "Speaker diarization failed; falling back to plain "
                "Parakeet text",
                exc_info=True,
            )
            return self._asr.transcribe(audio)

    def close_worker(self) -> None:
        """Stop the diarization child without touching the ASR adapter.

        Called by ``unload()`` and by the model service on process exit
        (where the in-process tensors are deliberately left to the OS).
        """
        self._worker_generation += 1
        if self._diarizer is not None:
            try:
                self._diarizer.close()
            except Exception:
                logger.debug("Diarization worker close failed", exc_info=True)
            self._diarizer = None

    def unload(self) -> None:
        self.close_worker()
        if self._asr is not None:
            self._asr.unload()
            self._asr = None

    @property
    def name(self) -> str:
        return "parakeet_speakers"

    @property
    def is_loaded(self) -> bool:
        return self._asr is not None and self._asr.is_loaded

    @property
    def device(self) -> str:
        return self._device
