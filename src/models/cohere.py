"""Cohere Transcribe 03-2026 adapter using HuggingFace Transformers.

2B parameter ASR model supporting 14 languages. Requires explicit
language selection (no auto-detection).
"""

import logging
import os

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)

# Supported languages (ISO 639-1)
SUPPORTED_LANGUAGES = {
    "en": "English",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "es": "Spanish",
    "pt": "Portuguese",
    "el": "Greek",
    "nl": "Dutch",
    "pl": "Polish",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "vi": "Vietnamese",
    "ar": "Arabic",
}


@register_model("cohere")
class CohereAdapter(BaseModelAdapter):
    def __init__(self) -> None:
        self._model = None
        self._processor = None
        self._device = "cpu"
        self._sample_rate = 16000
        self._language = "de"

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from transformers import AutoProcessor, AutoModelForSpeechSeq2Seq

        self._language = kwargs.get("language", self._language)

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        model_id = "CohereLabs/cohere-transcribe-03-2026"
        logger.info(
            "Loading Cohere Transcribe on %s (language=%s)...",
            self._device,
            self._language,
        )

        try:
            self._processor = AutoProcessor.from_pretrained(
                model_id, trust_remote_code=True
            )
            self._model = AutoModelForSpeechSeq2Seq.from_pretrained(
                model_id,
                trust_remote_code=True,
                torch_dtype=torch.float32,
                device_map=self._device,
            )
        except Exception:
            self._processor = None
            raise
        self._model.eval()
        logger.info("Cohere Transcribe loaded on %s", self._device)

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None or self._processor is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        if len(audio) == 0:
            return ""

        import torch

        inputs = self._processor(
            audio,
            sampling_rate=self._sample_rate,
            return_tensors="pt",
            language=self._language,
        )
        inputs = {k: v.to(self._device) for k, v in inputs.items()}

        with torch.no_grad():
            outputs = self._model.generate(
                **inputs,
                max_new_tokens=256,
            )

        text = self._processor.batch_decode(outputs, skip_special_tokens=True)[0]
        return text.strip()

    def unload(self) -> None:
        if self._model is not None:
            del self._model
            self._model = None
        if self._processor is not None:
            del self._processor
            self._processor = None
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        logger.info("Cohere Transcribe unloaded")

    @property
    def name(self) -> str:
        return "CohereLabs/cohere-transcribe-03-2026"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
