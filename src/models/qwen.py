"""Qwen3 ASR 0.6B adapter - small multilingual model for CPU/GPU."""

import logging

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


@register_model("qwen")
class QwenAdapter(BaseModelAdapter):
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

        dtype = torch.float16 if self._device == "cuda" else torch.float32

        try:
            model_id = "Qwen/Qwen3-ASR-0.6B"
            logger.info("Loading Qwen3 ASR 0.6B on %s...", self._device)

            self._processor = AutoProcessor.from_pretrained(model_id)

            model_kwargs = {
                "torch_dtype": dtype,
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
            logger.info("Qwen3 ASR 0.6B loaded on %s", self._device)
        except Exception:
            logger.exception("Failed to load Qwen3 ASR model")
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

            prompt_ids = self._processor.tokenizer.encode(
                "<|im_start|>system\nYou are Qwen, a multilingual ASR model. Transcribe the audio.<|im_end|>\n<|im_start|>user\n<|audio|><|im_end|>\n<|im_start|>assistant\n",
                return_tensors="pt",
            )
            if self._device == "cuda":
                prompt_ids = prompt_ids.to("cuda")

            inputs["input_ids"] = prompt_ids
            inputs["attention_mask"] = torch.ones_like(prompt_ids)

            with torch.no_grad():
                generated_ids = self._model.generate(
                    **inputs,
                    max_new_tokens=256,
                    do_sample=False,
                )

            text = self._processor.tokenizer.batch_decode(
                generated_ids[:, prompt_ids.shape[1] :],
                skip_special_tokens=True,
            )[0]
            return text.strip()
        except Exception:
            logger.exception("Qwen3 ASR transcription failed")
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
        logger.info("Qwen3 ASR model unloaded")

    @property
    def name(self) -> str:
        return "Qwen/Qwen3-ASR-0.6B"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
