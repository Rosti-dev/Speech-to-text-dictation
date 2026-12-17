"""Transcription service managing model lifecycle and inference."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import numpy as np

from src.models.base import BaseModelAdapter, get_adapter, MODEL_REGISTRY

logger = logging.getLogger(__name__)
_process_exit_services: list = []


def _fatal_cuda_error(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and any(marker in str(exc).lower() for marker in (
        "illegal memory access", "device-side assert", "cuda error:",
    ))


class ModelLoadCancelled(RuntimeError):
    """A user asked to abandon a model load before it was published.

    Native ``from_pretrained``/warm-up calls cannot be interrupted once
    they enter native code. The service checks this event before the
    native load, after weights are loaded, and after warm-up; in the
    latter two cases it unloads the just-built adapter instead of
    publishing it as ready.
    """


class TranscriptionService:
    def __init__(
        self, model_name: str = "parakeet", device: str = "auto", **load_kwargs
    ) -> None:
        self._model_name = model_name
        self._device = device
        self._load_kwargs = load_kwargs
        self._adapter: Optional[BaseModelAdapter] = None
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._load_lock = threading.Lock()
        # Serializes ALL adapter inference (desktop batch, desktop
        # streaming worker, API /asr requests). Concurrent
        # adapter.transcribe() calls can corrupt CUDA state and thrash
        # VRAM; one-at-a-time also lets unload_model()/switch_model()
        # take the same lock so the model can never be torn down while
        # an inference is in flight (auto-unload used to race /asr).
        self._transcribe_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._model_phase = "unloaded"
        self._activity = None
        self._activity_started = None
        self._stall_seconds = 90.0
        self._last_success = None
        self._last_error = None
        self._activity_timer = None
        self._runtime_device = device
        self._stopping = threading.Event()
        self._load_cancel = threading.Event()

    def request_load_cancel(self) -> None:
        """Ask the current/next load to abort instead of publishing ready."""
        self._load_cancel.set()

    def clear_load_cancel(self) -> None:
        """Acknowledge a cancelled load before starting a fresh one."""
        self._load_cancel.clear()

    @property
    def load_cancelled(self) -> bool:
        return self._load_cancel.is_set()

    @property
    def is_stopping(self) -> bool:
        return self._stopping.is_set()

    def begin_shutdown(self) -> None:
        """Fence new load/inference BEFORE draining HTTP/background workers."""
        self._stopping.set()

    def _check_running(self) -> None:
        if self.is_stopping:
            raise RuntimeError("Model service is stopping; retain audio and retry later")

    def _set_activity(self, activity, stall_seconds: float = 90.0) -> None:
        with self._status_lock:
            if self._activity_timer is not None:
                self._activity_timer.cancel()
            self._activity = activity
            self._activity_started = time.monotonic() if activity else None
            self._stall_seconds = stall_seconds
            self._activity_timer = None
            if activity:
                timer = threading.Timer(stall_seconds, self._report_stall, args=(self._activity_started,))
                timer.daemon = True
                self._activity_timer = timer
                timer.start()

    def _report_stall(self, started) -> None:
        """One diagnostic per slow native call; never unload/reset that call."""
        with self._status_lock:
            if self._activity_started != started or self._activity is None:
                return
            activity = self._activity
        logger.warning("Model work has stalled: model=%s phase=%s", self._model_name, activity)
        try:
            import faulthandler
            from src.utils.logging import get_log_dir

            with open(get_log_dir() / "inference-stalls.log", "a", encoding="utf-8") as handle:
                handle.write(f"\nStall at {time.time():.3f}: model={self._model_name} phase={activity}\n")
                handle.flush()
                faulthandler.dump_traceback(file=handle, all_threads=True)
        except Exception:
            logger.exception("Could not record model-stall thread diagnostics")

    def load_model(self) -> BaseModelAdapter:
        """Serialize startup load + warm-up with inference, switch and unload."""
        self._check_running()
        with self._transcribe_lock:
            self._check_running()
            return self._ensure_loaded()

    def _ensure_loaded(self) -> BaseModelAdapter:
        with self._load_lock:
            self._check_running()
            if self._load_cancel.is_set():
                raise ModelLoadCancelled("Model load cancelled before it started")
            if self._last_error == "cuda_context_failed":
                raise RuntimeError("CUDA context failed; restart the host or explicitly reload the model")
            if self._adapter is None or not self._adapter.is_loaded:
                # Native-deps gate. ``run.py`` runs the same check at
                # startup, but NeMo's lazy-load dependency path also needs
                # the guard. Preserve its current version-specific guidance;
                # do not recommend the obsolete PyArrow <19 workaround.
                from src.utils.native_deps import (
                    check_cpu_only_parakeet_compatible,
                    check_native_dependencies,
                )

                _ok, message = check_native_dependencies(emit_to_stderr=False)
                if not _ok and message:
                    logger.error(
                        "Refusing to load model '%s' due to incompatible "
                        "native dependencies: %s",
                        self._model_name,
                        message.strip(),
                    )
                    raise RuntimeError(
                        "Refusing to load model: incompatible native "
                        f"dependencies. {message.strip()}"
                    )

                # Parakeet-on-CPU guard. NVIDIA Parakeet TDT 0.6B v3 in
                # NeMo 2.7.x deterministically crashes with a Windows
                # ACCESS_VIOLATION during post-inference cleanup when
                # running on CPU-only torch with no NVIDIA GPU. The
                # upstream ``disable_cuda_graphs()`` workaround does
                # not cover the CPU path. We refuse here so the app
                # surfaces a clean error and stays alive (instead of
                # the silent ~1-second-after-load crash that would
                # kill the whole process).
                _ok, message = check_cpu_only_parakeet_compatible(
                    model_name=self._model_name, emit_to_stderr=False,
                )
                if not _ok and message:
                    logger.error(
                        "Refusing to load Parakeet on CPU-only torch "
                        "with no GPU. Install CUDA torch or switch to "
                        "moonshine. %s",
                        message.strip(),
                    )
                    raise RuntimeError(
                        "Refusing to load Parakeet: CPU-only torch with "
                        "no NVIDIA GPU. Either install the CUDA-enabled "
                        "torch wheel "
                        "('pip install torch torchaudio --index-url "
                        "https://download.pytorch.org/whl/cu124') or "
                        "switch the active model to 'moonshine' (which "
                        "is designed to run on CPU)."
                    )

                logger.info("Loading model: %s", self._model_name)
                adapter = get_adapter(self._model_name)
                self._adapter = None
                with self._status_lock:
                    self._model_phase = "loading"
                    self._last_error = None
                    self._last_success = None
                try:
                    self._set_activity("loading", 180.0)
                    load_started = time.monotonic()
                    adapter.load(device=self._device, **self._load_kwargs)
                    logger.info("Model load finished: model=%s elapsed=%.3fs", self._model_name, time.monotonic() - load_started)
                    if self._load_cancel.is_set():
                        raise ModelLoadCancelled(
                            "Model load cancelled after weights were loaded"
                        )
                    if self.is_stopping:
                        # Keep references until exit; skip warm-up if quit was
                        # requested during a cold load. Never unload concurrently.
                        self._adapter = adapter
                        return adapter
                    with self._status_lock:
                        self._runtime_device = getattr(adapter, "device", self._device)
                        self._model_phase = "warming_up"
                    self._set_activity("warmup")
                    started = time.monotonic()
                    logger.info("Priming model for inference: %s", self._model_name)
                    if self._model_name != "api_endpoint":
                        adapter.warmup()
                    logger.info(
                        "Model warm-up complete: model=%s device=%s elapsed=%.3fs",
                        self._model_name, getattr(adapter, "device", self._device),
                        time.monotonic() - started,
                    )
                    if self._load_cancel.is_set():
                        raise ModelLoadCancelled(
                            "Model load cancelled after warm-up"
                        )
                except BaseException as exc:
                    if isinstance(exc, ModelLoadCancelled):
                        # User abandoned this load. Do not mark the model
                        # failed and do not let the retry machinery start
                        # another one; release whatever native memory the
                        # adapter acquired and stay unloaded.
                        with self._status_lock:
                            self._model_phase = "unloaded"
                            self._last_error = None
                        try:
                            adapter.unload()
                        except Exception:
                            logger.exception(
                                "Cleanup after cancelled model load"
                            )
                        self._adapter = None
                        raise
                    with self._status_lock:
                        self._model_phase = "failed"
                        self._last_error = (
                            "cuda_context_failed" if self._model_name != "api_endpoint" and _fatal_cuda_error(exc)
                            else type(exc).__name__
                        )
                    if self._model_name == "api_endpoint":
                        # This adapter has no local weights. Preserve its
                        # unloaded diagnostic state so the tray can distinguish
                        # "host warming up" from a lost network connection.
                        self._adapter = adapter
                    elif not self.is_stopping:
                        try:
                            adapter.unload()
                        except Exception:
                            logger.exception("Cleanup after failed model warm-up")
                    else:
                        self._adapter = adapter
                    raise
                finally:
                    self._set_activity(None)
                # Publish ONLY after the inference probe and GPU synchronization
                # succeeded. /health and the tray cannot advertise partial load.
                self._adapter = adapter
                with self._status_lock:
                    self._model_phase = "ready"
                    self._last_success = time.time()
            return self._adapter

    def transcribe(
        self, audio: np.ndarray, request_id: Optional[str] = None,
        *, text_filters: bool = False,
    ) -> str:
        # Hold the inference lock for the whole call, including the
        # lazy model load and the CUDA-OOM CPU fallback.
        waiting = time.monotonic()
        self._check_running()
        with self._transcribe_lock:
            self._check_running()
            logger.debug("Model lock acquired: wait=%.3fs", time.monotonic() - waiting)
            return self._transcribe_locked(audio, request_id=request_id, text_filters=text_filters)

    def try_transcribe_preview(self, audio: np.ndarray) -> Optional[str]:
        """Best-effort display-only inference. Never queue, load or switch.

        A started native call remains serialized and cannot be safely killed;
        callers must discard its result if recording stopped in the meantime.
        """
        if self.is_stopping or not self._transcribe_lock.acquire(blocking=False):
            return None
        try:
            if self.is_stopping or self._adapter is None or not self.inference_status["ready"]:
                return None
            if self._model_name == "api_endpoint":
                if getattr(self._adapter, "supports_preview", False) is not True:
                    return None  # older hosts cannot enforce preview backpressure
                self._set_activity("preview")
                try:
                    return self._adapter.transcribe(audio, preview=True)
                finally:
                    self._set_activity(None)
            return self._transcribe_locked(audio, preview=True)
        finally:
            self._transcribe_lock.release()

    def _transcribe_locked(
        self, audio: np.ndarray, request_id: Optional[str] = None,
        *, text_filters: bool = False, preview: bool = False,
    ) -> str:
        if len(audio) == 0:
            logger.warning("Empty audio, skipping transcription")
            return ""

        if self._last_error == "cuda_context_failed" and self._adapter is not None:
            raise RuntimeError("Model is not ready after a CUDA failure; restart or explicitly reload it")

        adapter = self._adapter if preview else self._ensure_loaded()
        self._check_running()
        duration = len(audio) / 16000.0
        self._set_activity("preview" if preview else "inference", max(90.0, duration * 2.0 + 30.0))
        started = time.monotonic()

        try:
            if self._model_name == "api_endpoint" and (request_id or text_filters):
                text = adapter.transcribe(audio, request_id=request_id, text_filters=text_filters)
            else:
                text = adapter.transcribe(audio)
            with self._status_lock:
                self._last_success = time.time()
                self._last_error = None
            logger.info(
                "Transcription complete: model=%s, %d chars (%d words)",
                self._model_name,
                len(text),
                len(text.split()),
            )
            return text
        except RuntimeError as e:
            with self._status_lock:
                self._last_error = type(e).__name__
                if self._model_name != "api_endpoint" and _fatal_cuda_error(e):
                    # Do not repeatedly run a possibly poisoned CUDA context.
                    # Recovery is explicit, never a concurrent automatic reload.
                    self._model_phase = "failed"
                    self._last_error = "cuda_context_failed"
            if not preview and "CUDA out of memory" in str(e) and self._device != "cpu":
                self._check_running()
                logger.warning("CUDA OOM during transcription, falling back to CPU")
                if self._adapter:
                    self._unload_adapter("oom_fallback")
                self._device = "cpu"
                adapter = self._ensure_loaded()
                self._set_activity("inference", max(90.0, duration * 2.0 + 30.0))
                text = adapter.transcribe(audio)
                with self._status_lock:
                    self._last_success = time.time()
                    self._last_error = None
                logger.info(
                    "Transcription complete (CPU fallback): model=%s, %d chars (%d words)",
                    self._model_name,
                    len(text),
                    len(text.split()),
                )
                return text
            raise
        finally:
            logger.info(
                "Model inference finished: model=%s elapsed=%.3fs",
                self._model_name, time.monotonic() - started,
            )
            self._set_activity(None)

    def transcribe_async(self, audio: np.ndarray, callback=None):
        future = self._executor.submit(self.transcribe, audio)
        if callback:
            future.add_done_callback(callback)
        return future

    def switch_model(self, model_name: str, device: str = "auto", **kwargs) -> None:
        # Wait for any in-flight inference so the adapter is never
        # unloaded from under a running transcribe() call.
        self._check_running()
        with self._transcribe_lock:
            self._check_running()
            # An explicit model change is a fresh intent; any pending
            # "abandon the previous load" flag must not block it.
            self._load_cancel.clear()
            if (
                model_name == self._model_name
                and device == self._device
                and kwargs == self._load_kwargs
                and self._adapter is not None
                and self._adapter.is_loaded
                and self._model_phase != "failed"
            ):
                # Same model/device/language already live. Skipping the
                # unload avoids a full unload+reload per request when a
                # client repeats the same language on every chunk.
                return
            if self._adapter and self._adapter.is_loaded:
                self._unload_adapter("model_switch")
            self._model_name = model_name
            self._device = device
            self._load_kwargs = kwargs
            self._adapter = None
            with self._status_lock:
                self._model_phase = "unloaded"
                self._last_success = None
                self._last_error = None

    def stage_load_kwargs(self, desired: dict) -> tuple[dict, bool]:
        """Stage desired load kwargs without tearing down a live adapter.

        Returns ``(desired, needs_reload)``. When the desired kwargs already
        match ``_load_kwargs`` nothing is needed. When an adapter is loaded
        the current adapter is left untouched and ``needs_reload`` is True
        so the caller can perform a safe unload/reload on a worker thread.
        When no adapter is loaded the desired kwargs are stored directly so
        the next load uses them; no reload is needed.
        """
        with self._transcribe_lock:
            if desired == self._load_kwargs:
                return desired, False
            if self._adapter is not None and self._adapter.is_loaded:
                return desired, True
            self._load_kwargs = dict(desired)
            return desired, False

    def update_api_endpoint_output_destination(self, output_destination: str) -> bool:
        """Point the api_endpoint adapter at ``host`` or ``client`` output.

        The destination is persisted into ``_load_kwargs`` FIRST, before
        touching any live adapter: when the adapter is not loaded (fresh
        startup, idle auto-unload, lost host connection) the next load
        must construct it with this destination. The old early-return
        here left ``_load_kwargs`` stale in exactly that situation, so
        the first dictation of a session went nowhere -- the client
        suppressed its local paste (pref said host) while the host never
        received the ``output=host`` header. Returns True whenever the
        destination was recorded, adapter loaded or not.
        """
        if self._model_name != "api_endpoint":
            return False
        destination = str(output_destination).strip().lower() or "client"
        self._load_kwargs = dict(self._load_kwargs)
        self._load_kwargs["output_destination"] = destination
        self._load_kwargs.pop("remote_output_destination", None)
        if self._adapter is not None:
            updater = getattr(self._adapter, "update_output_destination", None)
            if callable(updater):
                updater(destination)
        return True

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def language(self) -> str:
        """Language the current model is configured with (``"auto"`` if none).

        Used by the API to report the *host-owned* language in hosted
        mode, where client-sent language hints are ignored.
        """
        value = self._load_kwargs.get("language")
        return str(value) if value else "auto"

    @property
    def available_models(self) -> list:
        return list(MODEL_REGISTRY.keys())

    @property
    def is_model_loaded(self) -> bool:
        return self._adapter is not None and self._adapter.is_loaded

    @property
    def inference_status(self) -> dict:
        """Non-blocking readiness snapshot; never executes model/GPU work."""
        loaded = self.is_model_loaded
        with self._status_lock:
            elapsed = (
                time.monotonic() - self._activity_started
                if self._activity_started is not None else 0.0
            )
            stalled = self._activity is not None and elapsed > self._stall_seconds
            failed = self._model_phase == "failed"
            stopping = self.is_stopping
            return {
                "ready": loaded and not stalled and not failed and not stopping and self._activity != "unloading",
                "phase": "stopping" if stopping else self._activity or ("ready" if loaded and not failed else self._model_phase),
                "activity": self._activity,
                "busy_seconds": round(elapsed, 3),
                "degraded": stalled or failed,
                "last_success_at": self._last_success,
                "last_error": self._last_error,
                "device": getattr(self._adapter, "device", self._runtime_device),
            }

    def unload_model(self) -> bool:
        """Unload the model unless an inference is currently in flight.

        Best-effort by design: callers (auto-unload on the app's main
        loop, Remote-Mode toggles) must never block for the length of
        an inference or a cold model load. When the adapter is busy the
        unload is skipped and the next poll retries.

        Returns:
            True when no model is loaded (or it was just unloaded),
            False when an inference is running and the unload was
            skipped.
        """
        if not self._transcribe_lock.acquire(blocking=False):
            logger.info("Model unload skipped: inference in progress")
            return False
        try:
            if self.is_stopping:
                logger.info("Explicit model unload skipped: process stopping")
                return False
            if self._adapter and self._adapter.is_loaded:
                self._unload_adapter("unload")
                with self._status_lock:
                    self._model_phase = "unloaded"
                    self._last_success = None
            self._load_cancel.clear()
            return True
        finally:
            self._transcribe_lock.release()

    def _unload_adapter(self, reason: str) -> None:
        """Called only with the model lock held; track native teardown too."""
        self._set_activity("unloading")
        started = time.monotonic()
        logger.info("Model unload begin: model=%s reason=%s", self._model_name, reason)
        try:
            self._adapter.unload()
        except BaseException as exc:
            with self._status_lock:
                self._model_phase = "failed"
                self._last_error = "cuda_context_failed" if _fatal_cuda_error(exc) else type(exc).__name__
            raise
        finally:
            logger.info("Model unload finished: model=%s elapsed=%.3fs", self._model_name, time.monotonic() - started)
            self._set_activity(None)

    def shutdown(self, *, unload: bool = True) -> None:
        self.begin_shutdown()
        self._executor.shutdown(wait=False, cancel_futures=True)
        # The diarizer is a separate process: stop it even when in-process
        # tensor teardown is deliberately deferred. A worker stuck in model
        # loading would otherwise outlive the app and keep GPU memory.
        close_worker = getattr(self._adapter, "close_worker", None)
        if callable(close_worker):
            try:
                close_worker()
            except Exception:
                logger.debug(
                    "Diarization worker shutdown failed", exc_info=True
                )
        if not unload:
            # On complete app/process exit deliberately retain adapter refs.
            # OS/CUDA context teardown still occurs at exit; avoid an additional
            # tensor-destructor/empty_cache pass BEFORE that exit.
            logger.info("Model service stopping: explicit unload deferred to process exit")
            if self not in _process_exit_services:
                _process_exit_services.append(self)
            return
        if not self._transcribe_lock.acquire(blocking=False):
            logger.info("Shutdown unload skipped: native model work in progress")
            return
        try:
            if self._adapter and self._adapter.is_loaded:
                self._unload_adapter("service_shutdown")
        finally:
            self._transcribe_lock.release()
