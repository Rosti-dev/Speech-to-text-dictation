"""Inference serialization in :class:`TranscriptionService`.

The host serves /asr with the same service the desktop app uses for
local dictation. Without a service-level lock, a remote API request and
a local streaming chunk could run ``adapter.transcribe()`` concurrently
(CUDA state corruption / VRAM thrash), and the idle auto-unload could
tear the adapter down mid-inference.
"""

from __future__ import annotations

import threading
import time

import numpy as np

from src.models.service import TranscriptionService


class _SlowAdapter:
    """Adapter whose transcribe call records overlap and takes a nap."""

    def __init__(self, delay: float = 0.05) -> None:
        self._delay = delay
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.unloaded = False

    @property
    def is_loaded(self) -> bool:
        return not self.unloaded

    @property
    def name(self) -> str:
        return "slow-test-adapter"

    def transcribe(self, audio: np.ndarray) -> str:
        with self._lock:
            self.active += 1
            self.calls += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(self._delay)
        with self._lock:
            self.active -= 1
        return "ok"

    def unload(self) -> None:
        self.unloaded = True


def _service_with(adapter: _SlowAdapter) -> TranscriptionService:
    service = TranscriptionService("parakeet")
    # Bypass _ensure_loaded: the adapter reports itself as loaded.
    service._adapter = adapter
    return service


def test_concurrent_transcribe_calls_are_serialized():
    adapter = _SlowAdapter(delay=0.05)
    service = _service_with(adapter)

    results: list[str] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(service.transcribe(np.zeros(16, dtype=np.float32)))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert not errors
    assert results == ["ok"] * 4
    # The whole point: never two adapter calls at once.
    assert adapter.max_active == 1
    assert adapter.calls == 4


def test_unload_skips_while_inference_in_flight_then_succeeds():
    """Auto-unload must never block the caller: while an inference is
    running the unload is skipped (returns False) and the next poll
    retries; once idle it unloads (returns True)."""
    adapter = _SlowAdapter(delay=0.2)
    service = _service_with(adapter)

    thread = threading.Thread(
        target=service.transcribe, args=(np.zeros(16, dtype=np.float32),)
    )
    thread.start()
    # Let the inference enter the adapter before asking to unload.
    time.sleep(0.05)

    start = time.time()
    skipped = service.unload_model()
    elapsed = time.time() - start

    assert skipped is False
    assert elapsed < 0.15  # non-blocking: returned while inference ran
    assert adapter.unloaded is False

    thread.join(timeout=5.0)
    assert service.unload_model() is True
    assert adapter.unloaded is True


def test_switch_model_same_config_does_not_unload():
    """Repeated identical switch requests (a standalone client sending
    the same language on every chunk) must not unload/reload the model."""
    adapter = _SlowAdapter()
    service = _service_with(adapter)

    service.switch_model("parakeet", "auto")

    assert adapter.unloaded is False
    assert adapter.calls == 0


def test_switch_model_changed_language_unloads():
    adapter = _SlowAdapter()
    service = _service_with(adapter)

    service.switch_model("parakeet", "auto", language="de")

    assert adapter.unloaded is True


def test_language_property_reports_configured_language():
    assert TranscriptionService("parakeet").language == "auto"

    service = TranscriptionService("canary")
    service.switch_model("canary", "auto", language="de")
    assert service.language == "de"
