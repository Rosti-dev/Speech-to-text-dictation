"""NVIDIA Parakeet TDT 0.6B v3 adapter using NeMo."""

import logging
import os
import tempfile
import time

import numpy as np

from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


@register_model("parakeet")
class ParakeetAdapter(BaseModelAdapter):
    def __init__(self) -> None:
        self._model = None
        self._device = "cpu"
        self._sample_rate = 16000
        self._chunk_seconds = 30.0
        self._chunk_overlap_seconds = 0.25
        self._stream = None

    def load(self, device: str = "auto", **kwargs) -> None:
        import torch
        from nemo.collections.asr.models.rnnt_bpe_models import EncDecRNNTBPEModel

        if device == "auto":
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self._device = device

        self._chunk_seconds = float(kwargs.get("chunk_seconds", self._chunk_seconds))
        self._chunk_overlap_seconds = float(
            kwargs.get("chunk_overlap_seconds", self._chunk_overlap_seconds)
        )

        logger.info("Loading Parakeet on %s...", self._device)
        self._model = EncDecRNNTBPEModel.from_pretrained("nvidia/parakeet-tdt-0.6b-v3")

        if self._device == "cuda":
            self._model = self._model.cuda()

        self._model.eval()

        # NeMo issues #15423 / #15757 workaround: TDT decoding on CPU
        # leaves the CUDA-graph decoding computer in a state that
        # triggers a Windows ACCESS_VIOLATION shortly after load
        # completes. The upstream-recommended fix is to explicitly
        # disable CUDA graphs on the decoding computer after
        # `from_pretrained()` and `eval()`. `disable_cuda_graphs()`
        # is a no-op when CUDA graphs were already off (which they
        # are when CUDA is unavailable), but the call re-initializes
        # the decoding computer's internal state. Safe to call on
        # both CPU and GPU.
        if hasattr(self._model, "disable_cuda_graphs"):
            try:
                if self._model.disable_cuda_graphs():
                    logger.info("Disabled CUDA graph decoding for Parakeet TDT")
            except Exception as e:
                logger.warning("Could not disable CUDA graph decoding: %s", e)

        logger.info("Parakeet loaded on %s", self._device)

    def transcribe(self, audio: np.ndarray) -> str:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        if len(audio) == 0:
            return ""

        chunk_samples = int(self._sample_rate * self._chunk_seconds)
        if chunk_samples > 0 and len(audio) > chunk_samples:
            return self._transcribe_chunked(audio, chunk_samples)

        return self._transcribe_single(audio)

    def transcribe_with_timestamps(self, audio: np.ndarray) -> list[dict]:
        """Return word-level timestamps for the recording (additive).

        This does not change ``transcribe()``. It returns a list of
        ``{"word", "start", "end"}`` dicts in seconds from the start of
        the supplied audio, or ``[]`` when the model revision does not
        provide timestamps.
        """
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if len(audio) == 0:
            return []

        chunk_samples = int(self._sample_rate * self._chunk_seconds)
        if chunk_samples > 0 and len(audio) > chunk_samples:
            return self._transcribe_timestamps_chunked(audio, chunk_samples)
        return self._transcribe_single_with_timestamps(audio)

    def _transcribe_single_with_timestamps(self, audio: np.ndarray) -> list[dict]:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        import soundfile as sf

        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name
            padded_audio = np.concatenate(
                [audio, np.zeros(int(self._sample_rate * 0.05), dtype=audio.dtype)]
            )
            sf.write(tmp_name, padded_audio, self._sample_rate)
            results = self._model.transcribe(
                [tmp_name], batch_size=1, verbose=False, timestamps=True
            )
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        if not results:
            return []
        result = results[0]
        while isinstance(result, list) and result:
            result = result[0]
        return self._extract_word_timestamps(result)

    @staticmethod
    def _extract_word_timestamps(result) -> list[dict]:
        """Best-effort extraction across NeMo Hypothesis revisions."""
        timestamp = getattr(result, "timestep", None)
        if timestamp is None:
            timestamp = getattr(result, "timestamp", None)

        entries = []
        if isinstance(timestamp, dict):
            entries = timestamp.get("word") or []
        elif isinstance(timestamp, list):
            entries = timestamp

        words: list[dict] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("word") or "").strip()
            if not text:
                continue
            start = entry.get("start")
            end = entry.get("end")
            if start is None:
                # FastConformer: window_stride 0.01 * subsampling 8.
                start = float(entry.get("start_offset") or 0) * 0.08
            if end is None:
                end = float(entry.get("end_offset") or 0) * 0.08
            try:
                start = float(start)
                end = float(end)
            except (TypeError, ValueError):
                continue
            if start < 0 or end < 0:
                # NeMo writes -1 offsets for words whose timestamps are
                # unknown. Assigning that to a speaker turn puts the word
                # at a negative time; drop it instead.
                continue
            if end < start:
                start, end = end, start
            words.append({"word": text, "start": start, "end": end})
        return words

    def _transcribe_timestamps_chunked(
        self, audio: np.ndarray, chunk_samples: int
    ) -> list[dict]:
        overlap_samples = max(
            0, int(self._sample_rate * self._chunk_overlap_seconds)
        )
        step_samples = max(1, chunk_samples - overlap_samples)
        words: list[dict] = []
        seen: set[tuple[str, float]] = set()

        start = 0
        while start < len(audio):
            end = min(len(audio), start + chunk_samples)
            chunk = audio[start:end]
            offset = start / float(self._sample_rate)
            for word in self._transcribe_single_with_timestamps(chunk):
                absolute_start = word["start"] + offset
                absolute_end = word["end"] + offset
                key = (word["word"].lower(), round(absolute_start, 2))
                if key in seen:
                    continue
                seen.add(key)
                words.append(
                    {
                        "word": word["word"],
                        "start": absolute_start,
                        "end": absolute_end,
                    }
                )
            if end >= len(audio):
                break
            start += step_samples
        return words

    def create_stream(self) -> None:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if self._stream is not None:
            raise RuntimeError("Stream already active")
        self._stream = self._model.createStream()

    def stream_step(self, audio_chunk: np.ndarray) -> str:
        if self._stream is None:
            raise RuntimeError("No active stream")
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        if len(audio_chunk) == 0:
            return ""
        self._model.feedAudioContent(self._stream, audio_chunk)
        return self._text_from_result(self._model.intermediateDecode(self._stream))

    def finish_stream(self) -> str:
        if self._stream is None:
            raise RuntimeError("No active stream")
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")
        stream = self._stream
        try:
            return self._text_from_result(self._model.finishStream(stream))
        finally:
            self._stream = None

    def is_streaming(self) -> bool:
        return self._stream is not None

    def _transcribe_single(self, audio: np.ndarray) -> str:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load() first.")

        import soundfile as sf

        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name
            padded_audio = np.concatenate([audio, np.zeros(int(self._sample_rate * 0.05), dtype=audio.dtype)])
            sf.write(tmp_name, padded_audio, self._sample_rate)
            results = self._model.transcribe(
                [tmp_name], batch_size=1, verbose=False
            )
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        if results and len(results) > 0:
            return self._text_from_result(results[0])

        return ""

    @staticmethod
    def _text_from_result(result) -> str:
        if hasattr(result, "text"):
            return str(result.text).strip()
        while isinstance(result, list) and len(result) > 0:
            result = result[0]
            if hasattr(result, "text"):
                return str(result.text).strip()
        return str(result).strip()

    def _transcribe_chunked(self, audio: np.ndarray, chunk_samples: int) -> str:
        overlap_samples = max(0, int(self._sample_rate * self._chunk_overlap_seconds))
        step_samples = max(1, chunk_samples - overlap_samples)
        parts: list[str] = []

        start = 0
        chunk_index = 0
        while start < len(audio):
            end = min(len(audio), start + chunk_samples)
            chunk = audio[start:end]
            chunk_index += 1
            try:
                text = self._transcribe_single(chunk).strip()
            except Exception:
                logger.exception(
                    "Parakeet chunk %d failed after %d completed chunks",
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
            start += step_samples

        return " ".join(parts).strip()

    def unload(self) -> None:
        self._stream = None
        if self._model is not None:
            started = time.monotonic()
            logger.info("Parakeet unload: releasing model references (device=%s)", self._device)
            del self._model
            self._model = None
            logger.info("Parakeet unload: references released elapsed=%.3fs", time.monotonic() - started)
            try:
                if str(self._device).startswith("cuda"):
                    import torch

                    logger.info("Parakeet unload: CUDA cache flush begin")
                    torch.cuda.empty_cache()
                    logger.info("Parakeet unload: CUDA cache flush finished elapsed=%.3fs", time.monotonic() - started)
            except Exception:
                logger.exception("Parakeet unload: CUDA cache flush failed")
            logger.info("Parakeet model unloaded")

    @property
    def name(self) -> str:
        return "nvidia/parakeet-tdt-0.6b-v3"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device
