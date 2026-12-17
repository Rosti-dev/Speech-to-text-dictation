"""IBM Granite 4.0 1B Speech adapter using HuggingFace Transformers."""

import logging
from pathlib import Path

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


@register_model("granite")
class GraniteAdapter(BaseModelAdapter):
    def __init__(self) -> None:
        self._model = None
        self._processor = None
        self._device = "cpu"
        self._dtype = None
        self._sample_rate = 16000

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        self._dtype = torch.bfloat16 if self._device == "cuda" else torch.float32

        try:
            model_id = "ibm-granite/granite-4.0-1b-speech"
            logger.info("Loading Granite 4.0 1B on %s...", self._device)

            self._processor = AutoProcessor.from_pretrained(model_id)

            model_kwargs = {
                "torch_dtype": self._dtype,
                "low_cpu_mem_usage": True,
            }
            if self._device == "cuda":
                model_kwargs["device_map"] = "auto"
                model_kwargs["offload_folder"] = str(
                    Path(__file__).parent.parent.parent / ".offload"
                )

            self._model = AutoModelForSpeechSeq2Seq.from_pretrained(
                model_id, **model_kwargs
            )

            if self._device == "cpu":
                self._model = self._model.to("cpu")

            self._model.eval()
            logger.info("Granite 4.0 1B loaded on %s", self._device)
        except Exception as e:
            if "CUDA out of memory" in str(e) and self._device == "cuda":
                logger.warning("CUDA OOM, falling back to CPU")
                self._device = "cpu"
                self._dtype = torch.float32
                self._model = AutoModelForSpeechSeq2Seq.from_pretrained(
                    model_id,
                    torch_dtype=torch.float32,
                    low_cpu_mem_usage=True,
                )
                self._model = self._model.to("cpu")
                self._model.eval()
            else:
                logger.exception("Failed to load Granite model")
                raise

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None or self._processor is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        if len(audio) == 0:
            return ""

        try:
            import torch

            tokenizer = self._processor.tokenizer

            user_prompt = (
                "<|audio|>can you transcribe the speech into a written format?"
            )
            chat = [{"role": "user", "content": user_prompt}]
            prompt = tokenizer.apply_chat_template(
                chat, tokenize=False, add_generation_prompt=True
            )

            audio_tensor = torch.from_numpy(audio).float()
            if audio_tensor.dim() == 1:
                audio_tensor = audio_tensor.unsqueeze(0)

            model_inputs = self._processor(
                prompt,
                audio_tensor,
                device=self._device,
                return_tensors="pt",
            ).to(self._device)

            with torch.no_grad():
                model_outputs = self._model.generate(
                    **model_inputs,
                    max_new_tokens=200,
                    do_sample=False,
                    num_beams=1,
                )

            num_input_tokens = model_inputs["input_ids"].shape[-1]
            new_tokens = model_outputs[0, num_input_tokens:].unsqueeze(0)
            text = tokenizer.batch_decode(
                new_tokens, add_special_tokens=False, skip_special_tokens=True
            )[0]
            return text.strip()
        except Exception:
            logger.exception("Granite transcription failed")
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
        logger.info("Granite model unloaded")

    @property
    def name(self) -> str:
        return "ibm-granite/granite-4.0-1b-speech"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
