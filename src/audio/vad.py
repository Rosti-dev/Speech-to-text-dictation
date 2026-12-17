"""Silero VAD integration for voice activity detection."""

import logging
import os
import time
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch

logger = logging.getLogger(__name__)

_VAD_MODEL: Any = None
_VAD_UTILS: tuple[Any, ...] | None = None


class VADManager:
    def __init__(self, sensitivity: float = 0.5, frame_size: int = 1536) -> None:
        self.sensitivity = sensitivity
        self.frame_size = frame_size
        self._model: Any = None
        self._get_speech_timestamps: Any = None
        self._silence_samples = 0
        self._speech_detected = False

    def load(self) -> None:
        global _VAD_MODEL, _VAD_UTILS

        if _VAD_MODEL is not None:
            self._model = _VAD_MODEL
            if _VAD_UTILS is None:
                raise RuntimeError("Silero VAD model loaded without utilities")
            (self._get_speech_timestamps, _, _, _, _) = _VAD_UTILS
            logger.info("Silero VAD loaded from cache")
            return

        logger.info("Loading Silero VAD...")

        # Bypass GitHub API validation by patching _validate_not_a_forked_repo
        import torch.hub

        _orig_validate = torch.hub._validate_not_a_forked_repo
        torch.hub._validate_not_a_forked_repo = lambda *a, **kw: None

        try:
            loaded = cast(tuple[Any, Any], torch.hub.load(
                repo_or_dir="snakers4/silero-vad",
                model="silero_vad",
                force_reload=False,
                onnx=False,
                trust_repo="force",
            ))
            model, utils = loaded
            _VAD_MODEL = model
            _VAD_UTILS = utils
            self._model = model
            (self._get_speech_timestamps, _, _, _, _) = utils
            logger.info("Silero VAD loaded successfully")
        except Exception:
            logger.exception("Failed to load Silero VAD")
            raise
        finally:
            torch.hub._validate_not_a_forked_repo = _orig_validate

    def is_speech(self, frame: np.ndarray) -> bool:
        if self._model is None:
            return False

        if len(frame) == 0:
            return False

        tensor = torch.from_numpy(frame.astype(np.float32))

        if len(tensor) < 512:
            padding = torch.zeros(512 - len(tensor))
            tensor = torch.cat([tensor, padding])

        try:
            speech_prob = self._model(tensor, 16000).item()
            return speech_prob > self.sensitivity
        except Exception:
            return False

    def process_frame(self, frame: np.ndarray, silence_threshold_samples: int) -> bool:
        if self.is_speech(frame):
            self._silence_samples = 0
            self._speech_detected = True
            return False
        else:
            if self._speech_detected:
                self._silence_samples += len(frame)
                if self._silence_samples >= silence_threshold_samples:
                    return True
            return False

    def get_speech_timestamps(self, audio: np.ndarray):
        if self._model is None or self._get_speech_timestamps is None:
            return []

        tensor = torch.from_numpy(audio.astype(np.float32))
        return self._get_speech_timestamps(tensor, 16000, threshold=self.sensitivity)

    def reset(self) -> None:
        self._silence_samples = 0
        self._speech_detected = False
        if self._model is not None:
            try:
                self._model.reset_states()
            except Exception:
                pass

    @property
    def is_loaded(self) -> bool:
        return self._model is not None
