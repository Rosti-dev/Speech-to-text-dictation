"""Moondream Parakeet Redux: opt-in ternary model through Photon.

The real runtime (``moondream`` -> ``kestrel`` -> ``torch>=2.8``) is not
installed here on purpose: this host pins torch 2.6 for NeMo/parakeet
v3.  These tests inject a fake ``moondream`` module, so the adapter's
contract is verified without touching the production environment.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from src.models import parakeet_redux
from src.models.base import MODEL_REGISTRY, get_adapter


def _fake_moondream(monkeypatch, *, device: str | None = "cuda"):
    """Install a fake ``moondream`` module and return the call log."""
    calls: list[dict] = []
    reported_device = device

    class FakeSpeech:
        device = reported_device

        def __init__(self) -> None:
            self.closed = False

        def transcribe(self, audio=None, **_kwargs):
            calls.append({"audio": audio})
            return {"text": " hello from redux. "}

        def close(self):
            self.closed = True

    client = FakeSpeech()

    def photon(model_id, **kwargs):
        calls.append({"model_id": model_id, "kwargs": kwargs})
        return client

    module = ModuleType("moondream")
    module.photon = photon  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "moondream", module)
    return calls, client


def test_model_is_registered_but_not_the_default():
    import src.main as main

    assert "parakeet_redux" in MODEL_REGISTRY
    assert main.DEFAULT_MODEL == "parakeet"


def test_load_transcribe_unload(monkeypatch, tmp_path):
    calls, client = _fake_moondream(monkeypatch)

    adapter = parakeet_redux.ParakeetReduxAdapter()
    adapter.load(device="cuda")

    assert adapter.is_loaded
    assert adapter.device == "cuda"
    assert adapter.name == "moondream/parakeet-redux"
    assert calls[0] == {
        "model_id": "moondream/parakeet-redux",
        "kwargs": {"device": "cuda"},
    }

    audio = np.zeros(16000, dtype=np.float32)
    text = adapter.transcribe(audio)
    assert text == "hello from redux."
    # A WAV path is handed to Photon, not the raw array.
    assert calls[-1]["audio"].endswith(".wav")

    adapter.unload()
    assert not adapter.is_loaded
    assert client.closed


def test_auto_device_lets_photon_choose(monkeypatch):
    calls, _client = _fake_moondream(monkeypatch, device="cuda")
    adapter = parakeet_redux.ParakeetReduxAdapter()
    adapter.load(device="auto")
    assert calls[0]["kwargs"] == {}  # no explicit device
    adapter.unload()


def test_a_bogus_device_falls_back_to_auto(monkeypatch):
    calls, _client = _fake_moondream(monkeypatch)
    adapter = parakeet_redux.ParakeetReduxAdapter()
    adapter.load(device="tpu")
    assert calls[0]["kwargs"] == {}
    adapter.unload()


def test_missing_runtime_raises_an_actionable_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "moondream", None)  # import fails
    adapter = parakeet_redux.ParakeetReduxAdapter()
    with pytest.raises(RuntimeError) as excinfo:
        adapter.load(device="cpu")
    message = str(excinfo.value)
    assert "pip install moondream" in message
    assert "torch" in message
    assert not adapter.is_loaded


def test_photon_failure_is_reported_with_the_model_id(monkeypatch):
    module = ModuleType("moondream")

    def photon(*_args, **_kwargs):
        raise RuntimeError("no usable backend on this CPU")

    module.photon = photon  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "moondream", module)

    adapter = parakeet_redux.ParakeetReduxAdapter()
    with pytest.raises(RuntimeError) as excinfo:
        adapter.load()
    assert "moondream/parakeet-redux" in str(excinfo.value)
    assert "no usable backend" in str(excinfo.value)
    assert not adapter.is_loaded


@pytest.mark.parametrize(
    "result,expected",
    [
        ({"text": "one"}, "one"),
        ("two", "two"),
        (SimpleNamespace(text="three"), "three"),
        ({"text": ""}, ""),
        (None, ""),
    ],
)
def test_result_shapes(result, expected):
    assert parakeet_redux.ParakeetReduxAdapter._text_from_result(result) == expected


def test_empty_audio_never_calls_photon(monkeypatch):
    calls, _client = _fake_moondream(monkeypatch)
    adapter = parakeet_redux.ParakeetReduxAdapter()
    adapter.load()
    before = len(calls)
    assert adapter.transcribe(np.zeros(0, dtype=np.float32)) == ""
    assert len(calls) == before
    adapter.unload()


# ---------------------------------------------------------------------------
# Availability gate: hidden when the runtime is missing
# ---------------------------------------------------------------------------


def test_unavailable_models_are_detected_without_importing():
    import src.main as main

    assert "parakeet_redux" in main._unavailable_optional_models(lambda _name: None)
    assert main._unavailable_optional_models(lambda _name: object()) == frozenset()


def test_unavailable_model_is_hidden_and_never_restored():
    import src.main as main

    if "parakeet_redux" not in main._UNAVAILABLE_MODELS:
        pytest.skip("moondream is installed in this environment")
    assert "parakeet_redux" not in main.MODEL_LABELS
    assert "parakeet_redux" in main._NOT_SELECTABLE
    # Every default model is still offered.
    for name in ("parakeet", "canary", "qwen", "granite", "cohere", "moonshine", "api_endpoint"):
        assert name in main.MODEL_LABELS


def test_the_adapter_is_constructible_even_without_the_runtime():
    # get_adapter must not import moondream; only load() does.
    adapter = get_adapter("parakeet_redux")
    assert not adapter.is_loaded
