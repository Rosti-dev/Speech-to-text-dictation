"""ARK-ASR adapter (Edge0/ARK-ASR-0.6B).

ARK-ASR is an audio-capable autoregressive model: a Whisper-style audio
encoder, an MLP adapter and a Qwen decoder, shipped as custom ``arkasr``
remote code. It needs 16 kHz mono audio and is prompted through the
processor's chat template, so this adapter writes the waveform to a
temporary WAV for each (chunked) transcription call.

The model card recommends ``trust_remote_code=True``. That executes the
modeling code published in the Hugging Face repository, exactly as the
upstream inference script does; no other adapter in this project needs
it, so it is called out in the README / docs.
"""

import gc
import logging
import os
import tempfile
import threading
import time
from typing import Any, Optional

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


# Maximum audio window the model was trained for (the card passes
# ``audio_max_length=30 * 16000``). Leave a little headroom so a
# rounding difference cannot truncate the final samples.
_ARK_MAX_WINDOW_SECONDS = 30.0


def _build_bad_words_ids(tokenizer: Any) -> list[list[int]]:
    """Token ids the model must never emit (control/special tokens).

    Mirrors the official inference script: keep EOS allowed, ban every
    other special token plus added ``<...>`` tokens. Without this the
    decoder can emit chat/control markers instead of a transcript.
    """
    eos_ids = tokenizer.eos_token_id
    keep_ids = {eos_ids} if isinstance(eos_ids, int) else set(eos_ids or [])
    bad_ids = set(tokenizer.all_special_ids) - keep_ids
    bad_ids.update(
        token_id
        for token, token_id in tokenizer.get_added_vocab().items()
        if token.startswith("<") and token.endswith(">") and token_id not in keep_ids
    )
    return [[token_id] for token_id in sorted(bad_ids)]


class _ArkAsrAdapter(BaseModelAdapter):
    """Shared implementation for the ARK-ASR checkpoint."""

    MODEL_ID = ""
    LABEL = "ARK-ASR"

    def __init__(self) -> None:
        self._model = None
        self._processor = None
        self._tokenizer = None
        self._device = "cpu"
        self._dtype = None
        self._sample_rate = 16000
        self._chunk_seconds = _ARK_MAX_WINDOW_SECONDS - 1.0
        self._chunk_overlap_seconds = 0.25
        self._bad_words_ids: Optional[list[list[int]]] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoProcessor, AutoTokenizer

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        self._chunk_seconds = min(
            _ARK_MAX_WINDOW_SECONDS,
            float(kwargs.get("chunk_seconds", self._chunk_seconds)),
        )
        self._chunk_overlap_seconds = float(
            kwargs.get("chunk_overlap_seconds", self._chunk_overlap_seconds)
        )

        # ARK's 3B card uses bfloat16, but Turing-class cards (RTX 20xx)
        # have no native BF16. FP16 is numerically safe for this decoder
        # and supported everywhere CUDA is; CPU stays FP32.
        self._dtype = torch.float16 if self._device == "cuda" else torch.float32
        model_id = self.MODEL_ID
        logger.info(
            "Loading %s on %s (dtype=%s)...",
            model_id,
            self._device,
            self._dtype,
        )

        self._processor = AutoProcessor.from_pretrained(
            model_id, trust_remote_code=True
        )
        self._tokenizer = AutoTokenizer.from_pretrained(
            model_id, trust_remote_code=True
        )

        model_kwargs: dict[str, Any] = {
            "trust_remote_code": True,
            "torch_dtype": self._dtype,
            "low_cpu_mem_usage": True,
        }
        if self._device == "cuda":
            model_kwargs["attn_implementation"] = "sdpa"

        try:
            self._model = AutoModelForCausalLM.from_pretrained(
                model_id, **model_kwargs
            )
        except Exception:
            if "attn_implementation" not in model_kwargs:
                raise
            # Some remote-code revisions reject an explicit attention
            # backend. Retry with the repository default rather than
            # failing the whole model selection.
            logger.warning(
                "%s rejected attn_implementation=sdpa; retrying with the "
                "model default",
                model_id,
                exc_info=True,
            )
            model_kwargs.pop("attn_implementation", None)
            self._model = AutoModelForCausalLM.from_pretrained(
                model_id, **model_kwargs
            )

        self._model = self._model.to(self._device)
        self._model.eval()
        self._bad_words_ids = _build_bad_words_ids(self._tokenizer)
        logger.info("%s loaded on %s", self.LABEL, self._device)

    def unload(self) -> None:
        started = time.monotonic()
        self._model = None
        self._processor = None
        self._tokenizer = None
        self._bad_words_ids = None
        # Auto GC is disabled by the app because Tcl/Tk objects must never be
        # finalized off the main thread; only collect here when it is safe.
        if threading.current_thread() is threading.main_thread():
            gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            logger.debug("%s CUDA cache flush failed", self.LABEL, exc_info=True)
        logger.info(
            "%s unloaded (references released, elapsed=%.3fs)",
            self.LABEL,
            time.monotonic() - started,
        )

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None or self._processor is None or self._tokenizer is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if len(audio) == 0:
            return ""

        chunk_samples = int(self._sample_rate * self._chunk_seconds)
        if chunk_samples > 0 and len(audio) > chunk_samples:
            return self._transcribe_chunked(audio, chunk_samples)
        return self._transcribe_single(audio)

    def _transcribe_chunked(self, audio: np.ndarray, chunk_samples: int) -> str:
        overlap_samples = max(
            0, int(self._sample_rate * self._chunk_overlap_seconds)
        )
        step = max(1, chunk_samples - overlap_samples)
        parts: list[str] = []
        start = 0
        chunk_index = 0
        while start < len(audio):
            end = min(len(audio), start + chunk_samples)
            chunk_index += 1
            chunk = audio[start:end]
            try:
                text = self._transcribe_single(chunk).strip()
            except Exception:
                logger.exception(
                    "%s chunk %d failed after %d completed chunks",
                    self.LABEL,
                    chunk_index,
                    len(parts),
                )
                if parts:
                    return " ".join(parts).strip()
                raise
            if text:
                parts.append(text)
            if end >= len(audio):
                break
            start += step
        return " ".join(parts).strip()

    def _apply_chat_template(self, conversation: list[dict]) -> Any:
        """Build model inputs, tolerating processor-version kwargs.

        The model card's exact call includes ``text_kwargs``; older
        remote-code revisions do not accept it. The fallback keeps the
        audio parameters (which matter for correct framing) and drops
        only the optional text padding hint.
        """
        common: dict[str, Any] = {
            "add_generation_prompt": True,
            "return_tensors": "pt",
            "sampling_rate": self._sample_rate,
            "audio_padding": "longest",
            "audio_max_length": int(self._sample_rate * _ARK_MAX_WINDOW_SECONDS),
        }
        try:
            return self._processor.apply_chat_template(
                conversation,
                text_kwargs={"padding": "longest"},
                **common,
            )
        except TypeError:
            logger.debug(
                "%s processor rejected text_kwargs; retrying without it",
                self.LABEL,
                exc_info=True,
            )
            return self._processor.apply_chat_template(conversation, **common)

    def _transcribe_single(self, audio: np.ndarray) -> str:
        import torch

        if self._model is None or self._processor is None or self._tokenizer is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        waveform = np.asarray(audio, dtype=np.float32).reshape(-1)
        # Very short clips have too few encoder frames; a small pad is
        # cheaper (and more predictable) than a model-side error.
        min_samples = int(self._sample_rate * 0.5)
        if len(waveform) < min_samples:
            waveform = np.pad(waveform, (0, min_samples - len(waveform)))

        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name

            import soundfile as sf

            sf.write(tmp_name, waveform, self._sample_rate)

            conversation = [
                {
                    "role": "user",
                    "content": [
                        {"type": "audio", "path": tmp_name},
                        {"type": "text", "text": "Please transcribe this audio."},
                    ],
                }
            ]
            inputs = self._apply_chat_template(conversation)

            # ``BatchFeature`` has .to(); a plain dict (some processor
            # versions) must be moved tensor by tensor.
            if hasattr(inputs, "to"):
                if "audios" in inputs and hasattr(inputs["audios"], "to"):
                    inputs["audios"] = inputs["audios"].to(dtype=self._dtype)
                inputs = inputs.to(self._device)
                input_len = int(inputs["input_ids"].shape[1])
            else:
                moved = {}
                for key, value in dict(inputs).items():
                    if key == "audios" and hasattr(value, "to"):
                        value = value.to(dtype=self._dtype)
                    if hasattr(value, "to"):
                        value = value.to(self._device)
                    moved[key] = value
                inputs = moved
                input_len = int(inputs["input_ids"].shape[1])

            generate_kwargs: dict[str, Any] = {
                "do_sample": False,
                "max_new_tokens": 256,
                "eos_token_id": self._tokenizer.eos_token_id,
                "bad_words_ids": self._bad_words_ids,
            }
            if self._tokenizer.pad_token_id is not None:
                generate_kwargs["pad_token_id"] = self._tokenizer.pad_token_id

            with torch.inference_mode():
                outputs = self._model.generate(**inputs, **generate_kwargs)

            decoded = self._tokenizer.batch_decode(
                outputs[:, input_len:], skip_special_tokens=True
            )
            return str(decoded[0]).strip() if decoded else ""
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self.MODEL_ID

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device


@register_model("ark_asr_small")
class ArkAsr06BAdapter(_ArkAsrAdapter):
    """ARK-ASR 0.6B — the efficient multilingual checkpoint."""

    MODEL_ID = "Edge0/ARK-ASR-0.6B"
    LABEL = "ARK-ASR 0.6B"
