"""NVIDIA Canary 1B v2 multilingual adapter using NeMo."""

import logging
import os
import tempfile

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


@register_model("canary")
class CanaryAdapter(BaseModelAdapter):
    def __init__(self) -> None:
        self._model = None
        self._device = "cpu"
        self._sample_rate = 16000
        self._language = "de"

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from nemo.collections.asr.models import EncDecMultiTaskModel

        self._language = kwargs.get("language", "de")

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        logger.info("Loading Canary on %s...", self._device)
        self._model = EncDecMultiTaskModel.from_pretrained("nvidia/canary-1b-v2")

        if self._device == "cuda":
            self._model = self._model.cuda()

        self._model.eval()
        logger.info("Canary loaded on %s", self._device)

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        if len(audio) == 0:
            return ""

        import soundfile as sf

        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name
            sf.write(tmp_name, audio, self._sample_rate)
            results = self._model.transcribe(
                [tmp_name],
                source_lang=self._language,
                target_lang=self._language,
            )
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        if results and len(results) > 0:
            result = results[0]
            if hasattr(result, "text"):
                return result.text.strip()
            while isinstance(result, list) and len(result) > 0:
                result = result[0]
            return str(result).strip()

        return ""

    def unload(self) -> None:
        if self._model is not None:
            del self._model
            self._model = None
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            logger.info("Canary model unloaded")

    @property
    def name(self) -> str:
        return "nvidia/canary-1b-v2"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
