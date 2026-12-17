"""Moondream Parakeet Redux adapter (ternary Parakeet via Photon).

``moondream/parakeet-redux`` is a 1.58-bit (ternary) version of
``nvidia/parakeet-tdt-0.6b-v3`` -- the same architecture, tokenizer and
25 languages, with every encoder weight restricted to -1, 0 or +1.  It
ships 178 MB of packed weights instead of 1.2 GB and runs on Photon
(``pip install moondream``) on CPUs, Apple silicon and CUDA.

Why a separate adapter instead of a NeMo one:

* Photon reads the packed ternary weights directly; NeMo cannot load
  them, and the model card explicitly targets Photon.
* Photon segments long audio itself with a VAD head, so no NeMo
  long-audio path is needed.

The existing ``parakeet`` adapter (full-precision v3 through NeMo) is
untouched and remains the default.  This model is opt-in.

Installation note: ``moondream`` depends on ``kestrel``, which requires
``torch>=2.8``.  A host pinned to ``torch 2.6`` (NeMo 2.7) must not
install it into the same environment -- use a separate environment and
point ``model.parakeet_redux.python`` at it, or upgrade torch
deliberately.  Importing this module never imports ``moondream``; it is
loaded only when this model is selected.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)

MODEL_ID = "moondream/parakeet-redux"

# Photon devices. "auto" lets Photon pick CUDA, then Apple silicon, then CPU.
_DEVICES = {"auto", "cpu", "cuda", "mps"}


@register_model("parakeet_redux")
class ParakeetReduxAdapter(BaseModelAdapter):
    """Ternary Parakeet through Moondream's Photon runtime."""

    def __init__(self) -> None:
        self._speech = None
        self._device = "cpu"
        self._sample_rate = 16000
        self._model_id = MODEL_ID

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def load(self, device: str = "auto", **kwargs) -> None:
        try:
            import moondream as md  # noqa: F401 - optional dependency
        except ImportError as exc:  # pragma: no cover - depends on the venv
            raise RuntimeError(
                "Parakeet Redux needs the 'moondream' package "
                "(pip install moondream). It requires torch>=2.8, so do "
                "not install it into an environment pinned to torch 2.6 "
                "(NeMo) -- use a separate environment instead. The "
                "default Parakeet model is unaffected."
            ) from exc

        requested = (device or "auto").strip().lower()
        if requested not in _DEVICES:
            requested = "auto"
        self._model_id = str(kwargs.get("model_id") or MODEL_ID)

        logger.info("Loading Parakeet Redux (%s) on %s...", self._model_id, requested)
        started = time.monotonic()
        try:
            if requested == "auto":
                self._speech = md.photon(self._model_id)
            else:
                self._speech = md.photon(self._model_id, device=requested)
        except Exception as exc:
            self._speech = None
            raise RuntimeError(
                f"Photon could not load {self._model_id}: {exc}"
            ) from exc

        self._device = self._resolve_device(requested)
        logger.info(
            "Parakeet Redux loaded (device=%s) in %.1fs",
            self._device,
            time.monotonic() - started,
        )

    def _resolve_device(self, requested: str) -> str:
        """Report the device Photon actually uses.

        Photon does not expose a uniform ``device`` attribute, so ask it
        when possible and otherwise report the request (``auto`` becomes
        ``cuda`` only when torch says a GPU is usable).
        """
        for attr in ("device", "runtime_device"):
            value = getattr(self._speech, attr, None)
            if isinstance(value, str) and value:
                return value.lower()
        if requested != "auto":
            return requested
        try:
            import torch

            return "cuda" if torch.cuda.is_available() else "cpu"
        except Exception:
            return "cpu"

    def unload(self) -> None:
        speech = self._speech
        self._speech = None
        if speech is None:
            return
        started = time.monotonic()
        logger.info("Parakeet Redux unload: closing Photon client")
        try:
            close = getattr(speech, "close", None)
            if callable(close):
                close()
        except Exception:
            logger.debug("Parakeet Redux close failed", exc_info=True)
        logger.info(
            "Parakeet Redux unloaded elapsed=%.3fs", time.monotonic() - started
        )

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    def transcribe(self, audio: np.ndarray) -> str:
        if self._speech is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if audio is None or len(audio) == 0:
            return ""

        # Photon accepts raw mono PCM, but a WAV file is the documented
        # path and avoids relying on its sample-rate inference.  The
        # service already hands us 16 kHz mono float32.
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name
            import soundfile as sf

            sf.write(tmp_name, np.asarray(audio, dtype=np.float32), self._sample_rate)
            result = self._speech.transcribe(audio=tmp_name)
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return self._text_from_result(result)

    @staticmethod
    def _text_from_result(result) -> str:
        """Extract the transcript from Photon's result shape.

        The documented shape is ``{"text": str}``; a bare string is
        accepted too so a future API change cannot silently return "".
        """
        if result is None:
            return ""
        if isinstance(result, str):
            return result.strip()
        try:
            text = result["text"]  # dict-like
        except Exception:
            text = getattr(result, "text", "")
        return str(text or "").strip()

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self._model_id

    @property
    def is_loaded(self) -> bool:
        return self._speech is not None

    @property
    def device(self) -> str:
        return self._device


__all__ = ["MODEL_ID", "ParakeetReduxAdapter"]
