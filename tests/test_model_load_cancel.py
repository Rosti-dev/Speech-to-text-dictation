"""Cancellation and startup-lazy behaviour for the model lifecycle.

These tests use a fake adapter and never import torch/NeMo, so they are
safe to run while the live host app is running.
"""

from __future__ import annotations

import pytest

from src.models import service as service_module
from src.models.service import ModelLoadCancelled, TranscriptionService


class _FakeAdapter:
    def __init__(self) -> None:
        self.load_called = False
        self.loaded = False
        self.warmed = False
        self.unloaded = False
        self._device = "cpu"

    def load(self, device: str = "auto", **kwargs) -> None:
        self.load_called = True
        self.loaded = True

    def warmup(self) -> None:
        self.warmed = True

    def unload(self) -> None:
        self.unloaded = True
        self.loaded = False

    def transcribe(self, audio) -> str:  # pragma: no cover - not used here
        return ""

    @property
    def name(self) -> str:
        return "fake"

    @property
    def is_loaded(self) -> bool:
        return self.loaded

    @property
    def device(self) -> str:
        return self._device


@pytest.fixture
def fake_service(monkeypatch):
    adapter = _FakeAdapter()
    monkeypatch.setattr(service_module, "get_adapter", lambda _name: adapter)
    monkeypatch.setattr(
        "src.utils.native_deps.check_native_dependencies",
        lambda emit_to_stderr=False: (True, ""),
    )
    monkeypatch.setattr(
        "src.utils.native_deps.check_cpu_only_parakeet_compatible",
        lambda model_name="", emit_to_stderr=False: (True, ""),
    )
    svc = TranscriptionService("parakeet")
    return svc, adapter


def test_cancel_before_load_never_touches_the_adapter(fake_service):
    svc, adapter = fake_service
    svc.request_load_cancel()

    with pytest.raises(ModelLoadCancelled):
        svc.load_model()

    assert adapter.load_called is False
    assert svc.is_model_loaded is False


def test_cancel_during_native_load_unloads_and_does_not_publish(fake_service):
    svc, adapter = fake_service

    def _load(device="auto", **kwargs):
        adapter.load_called = True
        adapter.loaded = True
        svc.request_load_cancel()

    adapter.load = _load  # type: ignore[assignment]

    with pytest.raises(ModelLoadCancelled):
        svc.load_model()

    assert adapter.load_called is True
    assert adapter.unloaded is True
    assert svc.is_model_loaded is False
    assert svc.inference_status["phase"] == "unloaded"


def test_successful_load_still_publishes_ready(fake_service):
    svc, adapter = fake_service

    adapter_out = svc.load_model()

    assert adapter_out is adapter
    assert adapter.warmed is True
    assert svc.is_model_loaded is True


def test_unload_acknowledges_a_stale_cancel_flag(fake_service):
    svc, adapter = fake_service
    svc.request_load_cancel()

    assert svc.unload_model() is True  # nothing loaded; also clears the flag
    adapter_out = svc.load_model()

    assert adapter_out is adapter
    assert svc.is_model_loaded is True
