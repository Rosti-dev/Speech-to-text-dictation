"""Moonshine Streaming adapter - ultra-small, CPU-friendly, streaming ASR."""

import logging

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


@register_model("moonshine")
class MoonshineAdapter(BaseModelAdapter):
    def __init__(self) -> None:
        self._model = None
        self._processor = None
        self._device = "cpu"
        self._sample_rate = 16000

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        try:
            model_id = "usefulsensors/moonshine-streaming-medium"
            logger.info("Loading Moonshine Streaming Medium on %s...", self._device)

            self._processor = AutoProcessor.from_pretrained(model_id)

            model_kwargs = {
                "torch_dtype": torch.float32,
                "low_cpu_mem_usage": True,
            }
            if self._device == "cuda":
                model_kwargs["device_map"] = "auto"
                model_kwargs["offload_folder"] = str(
                    __import__("pathlib").Path(__file__).parent.parent.parent
                    / ".offload"
                )

            self._model = AutoModelForSpeechSeq2Seq.from_pretrained(
                model_id, **model_kwargs
            )

            if self._device == "cpu":
                self._model = self._model.to("cpu")

            self._model.eval()
            logger.info("Moonshine loaded on %s", self._device)
        except Exception:
            logger.exception("Failed to load Moonshine model")
            raise

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None or self._processor is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        if len(audio) == 0:
            return ""

        try:
            import torch

            inputs = self._processor(
                audio,
                sampling_rate=self._sample_rate,
                return_tensors="pt",
            )

            if self._device == "cuda":
                inputs = {k: v.to("cuda") for k, v in inputs.items()}

            with torch.no_grad():
                generated_ids = self._model.generate(
                    **inputs,
                    max_new_tokens=256,
                )

            text = self._processor.batch_decode(
                generated_ids, skip_special_tokens=True
            )[0]
            return text.strip()
        except Exception:
            logger.exception("Moonshine transcription failed")
            raise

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
        logger.info("Moonshine model unloaded")

    @property
    def name(self) -> str:
        return "usefulsensors/moonshine-streaming-medium"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
