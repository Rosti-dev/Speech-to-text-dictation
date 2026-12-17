"""Base model adapter interface for speech recognition."""

import abc
import numpy as np


class BaseModelAdapter(abc.ABC):
    @abc.abstractmethod
    def load(self, device: str = "auto") -> None:
        raise NotImplementedError

    @abc.abstractmethod
    def transcribe(self, audio: np.ndarray) -> str:
        raise NotImplementedError

    def warmup(self) -> None:
        """Exercise real local inference without publishing any output.

        Synthetic non-silent audio takes the encoder/decoder path, unlike an
        empty input. It is not a speech-accuracy test. Remote adapters override
        this: a client must never send dummy dictation to a live host.
        """
        sample_rate = int(getattr(self, "_sample_rate", 16000))
        t = np.arange(sample_rate * 2, dtype=np.float32) / sample_rate
        audio = (0.04 * np.sin(2 * np.pi * (180 * t + 80 * t * t))).astype(np.float32)
        self.transcribe(audio)
        if str(self.device).startswith("cuda"):
            import torch

            # Inference returning must mean the first GPU computation finished.
            torch.cuda.synchronize()
            # Hand unused blocks from the warm-up back to the driver so the
            # resident VRAM reflects the steady-state model, not the probe's
            # peak. Purely a cache release; no live allocation is touched.
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass

    @abc.abstractmethod
    def unload(self) -> None:
        raise NotImplementedError

    @property
    @abc.abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @property
    @abc.abstractmethod
    def is_loaded(self) -> bool:
        raise NotImplementedError

    @property
    def device(self) -> str:
        return "cpu"


MODEL_REGISTRY: dict = {}


def register_model(name: str):
    def decorator(cls):
        MODEL_REGISTRY[name] = cls
        return cls

    return decorator


def get_adapter(model_name: str) -> BaseModelAdapter:
    if model_name not in MODEL_REGISTRY:
        available = ", ".join(MODEL_REGISTRY.keys())
        raise ValueError(f"Unknown model: {model_name}. Available: {available}")
    return MODEL_REGISTRY[model_name]()
