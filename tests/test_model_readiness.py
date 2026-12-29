"""Startup readiness without loading any real model or accessing CUDA."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.models.base import BaseModelAdapter
from src.models.service import TranscriptionService
from src.models import service as service_module
from src.utils import native_deps


class ProbeAdapter(BaseModelAdapter):
    def __init__(self):
        self.loaded = False
        self.calls = []
        self.entered = threading.Event()
        self.release = None
        self.error = None
        self.unloads = 0
        self._device = "cpu"

    def load(self, **kwargs):
        self.loaded = True

    def transcribe(self, audio):
        self.calls.append(audio.copy())
        self.entered.set()
        if self.release is not None:
            assert self.release.wait(3)
        if self.error is not None:
            raise self.error
        return "probe text must not be delivered"

    def unload(self):
        self.loaded = False
        self.unloads += 1

    @property
    def is_loaded(self):
        return self.loaded

    @property
    def name(self):
        return "probe"

    @property
    def device(self):
        return self._device


@pytest.fixture
def model_env(monkeypatch):
    monkeypatch.setattr(native_deps, "check_native_dependencies", lambda **kwargs: (True, None))
    monkeypatch.setattr(native_deps, "check_cpu_only_parakeet_compatible", lambda **kwargs: (True, None))
    adapter = ProbeAdapter()
    monkeypatch.setattr(service_module, "get_adapter", lambda name: adapter)
    service = TranscriptionService("parakeet")
    yield service, adapter
    if adapter.release is not None:
        adapter.release.set()
    service.shutdown()


def test_warmup_is_non_silent_and_runs_once_per_load(model_env):
    service, adapter = model_env
    assert not service.is_model_loaded
    service.load_model()
    assert service.is_model_loaded and service.inference_status["ready"]
    assert len(adapter.calls) == 1
    sample = adapter.calls[0]
    assert sample.shape == (32000,) and sample.dtype == np.float32
    assert np.max(np.abs(sample)) > 0
    service.load_model()
    assert len(adapter.calls) == 1
    service.transcribe(np.ones(8, dtype=np.float32))
    assert len(adapter.calls) == 2
    service.unload_model()
    service.load_model()
    assert len(adapter.calls) == 3


def test_ready_remains_false_until_warmup_finishes(model_env):
    service, adapter = model_env
    adapter.release = threading.Event()
    errors = []

    def load():
        try:
            service.load_model()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=load)
    thread.start()
    try:
        assert adapter.entered.wait(2)
        assert adapter.loaded  # weights exist, but NOT published as ready
        assert not service.is_model_loaded
        assert service.inference_status["phase"] == "warmup"
        assert not service.inference_status["ready"]
        assert service.unload_model() is False
    finally:
        adapter.release.set()
        thread.join(3)
    assert not errors and service.is_model_loaded


def test_warmup_failure_does_not_publish_adapter(model_env):
    service, adapter = model_env
    adapter.error = RuntimeError("probe failed")
    with pytest.raises(RuntimeError, match="probe failed"):
        service.load_model()
    assert service._adapter is None and adapter.unloads == 1
    assert service.inference_status["phase"] == "failed"
    assert not service.inference_status["ready"]
    adapter.error = None
    service.load_model()
    assert service.inference_status["ready"]


def test_gpu_warmup_synchronizes_only_mocked_cuda(monkeypatch):
    cuda = MagicMock()
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    adapter = ProbeAdapter()
    adapter._device = "cuda"
    adapter.warmup()
    cuda.synchronize.assert_called_once_with()


def test_remote_adapter_is_not_primed_with_dummy_audio(model_env):
    service, adapter = model_env
    service._model_name = "api_endpoint"
    adapter.warmup = MagicMock(side_effect=AssertionError("must not send probe"))
    service.load_model()
    adapter.warmup.assert_not_called()
    assert adapter.calls == []


def test_remote_load_failure_preserves_host_warmup_state_and_can_retry(model_env, monkeypatch):
    from src.host_identity import generate_host_identity
    from src.models.api_endpoint import APIEndpointAdapter

    service, _ = model_env
    service._model_name = "api_endpoint"
    service._load_kwargs = {
        "url": "https://host",
        "port": 9000,
        "pinned_cert_pem": generate_host_identity().cert_pem,
    }
    adapter = APIEndpointAdapter()
    state = {"ready": False}

    def _health(*_a, **_kw):
        return {
            "model_loaded": state["ready"],
            "model_ready": state["ready"],
        }

    monkeypatch.setattr(adapter, "_request_json", _health)
    monkeypatch.setattr(service_module, "get_adapter", lambda name: adapter)
    with pytest.raises(RuntimeError, match="still loading"):
        service.load_model()
    assert service._adapter is adapter and not service.is_model_loaded
    assert adapter.is_host_model_loading
    state["ready"] = True
    service.load_model()
    assert service.is_model_loaded and not adapter.is_host_model_loading


def test_stall_is_visible_without_taking_model_lock(model_env, monkeypatch):
    service, adapter = model_env
    service.load_model()
    clock = [100.0]
    monkeypatch.setattr(service_module.time, "monotonic", lambda: clock[0])
    service._set_activity("inference")
    clock[0] += 91
    assert service.inference_status["degraded"]
    assert not service.inference_status["ready"]
    assert service.is_model_loaded
    service._set_activity(None)


def test_stall_dump_is_bounded_to_current_activity(model_env, monkeypatch, tmp_path):
    import faulthandler
    from src.utils import logging as logging_module

    service, _ = model_env
    monkeypatch.setattr(logging_module, "get_log_dir", lambda: tmp_path)
    dump = MagicMock()
    monkeypatch.setattr(faulthandler, "dump_traceback", dump)
    service._set_activity("warmup")
    started = service._activity_started
    service._report_stall(started)
    dump.assert_called_once()
    assert (tmp_path / "inference-stalls.log").exists()
    service._set_activity(None)
    service._report_stall(started)
    assert dump.call_count == 1


def test_fatal_cuda_error_disables_readiness_without_unloading_busy_model(model_env):
    service, adapter = model_env
    service.load_model()
    adapter.error = RuntimeError("CUDA error: an illegal memory access was encountered")
    with pytest.raises(RuntimeError, match="CUDA error"):
        service.transcribe(np.ones(8, dtype=np.float32))
    assert service.is_model_loaded and not service.inference_status["ready"]
    assert service.inference_status["phase"] == "failed"
    assert adapter.unloads == 0
    with pytest.raises(RuntimeError, match="not ready"):
        service.transcribe(np.ones(8, dtype=np.float32))
    assert len(adapter.calls) == 2  # warm-up and original failed call, no repeated CUDA work


def test_fatal_warmup_error_does_not_repeat_native_work_on_background_retry(model_env):
    service, adapter = model_env
    adapter.error = RuntimeError("CUDA error: device-side assert triggered")
    with pytest.raises(RuntimeError, match="CUDA error"):
        service.load_model()
    with pytest.raises(RuntimeError, match="CUDA context failed"):
        service.load_model()
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("value,expected", [(0, 1), (200, 128), ("bad", 64), (4, 4)])
def test_queue_config_limits_are_validated(tmp_path, value, expected):
    from src.config import load_config

    path = tmp_path / "queue.yaml"
    path.write_text(f"api_host:\n  max_pending_jobs: {value}\n", encoding="utf-8")
    assert load_config(str(path)).api_host.max_pending_jobs == expected
