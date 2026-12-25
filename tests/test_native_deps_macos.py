"""Platform guard tests for the CPU-only Parakeet check on macOS.

The NeMo CPU-only Parakeet crash is Windows-specific; on macOS (where every
Mac ships CPU-only torch) parakeet must be allowed. Windows refusal must
remain unchanged.
"""

from __future__ import annotations

import io
from contextlib import redirect_stderr

import pytest

from src.utils import native_deps
from src.utils.native_deps import check_cpu_only_parakeet_compatible


@pytest.fixture
def fake_parakeet_env(monkeypatch):
    def _set(torch_ver, has_gpu):
        def fake_safe_version(name):
            if name == "torch":
                return torch_ver
            raise ImportError(f"unexpected package lookup: {name}")

        monkeypatch.setattr(native_deps, "_safe_version", fake_safe_version)
        monkeypatch.setattr(native_deps, "_has_nvidia_gpu", lambda: has_gpu)

    return _set


def test_darwin_cpu_only_torch_parakeet_is_allowed(monkeypatch, fake_parakeet_env):
    monkeypatch.setattr(native_deps.sys, "platform", "darwin")
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()) as err:
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=True
        )
    assert ok is True
    assert msg is None
    assert err.getvalue() == ""


def test_windows_cpu_only_torch_parakeet_still_refused(monkeypatch, fake_parakeet_env):
    monkeypatch.setattr(native_deps.sys, "platform", "win32")
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is False
    assert msg is not None
    assert "Option A" in msg
    assert "Option B" in msg
    assert "cu124" in msg
    assert "moonshine" in msg.lower()


def test_windows_cpu_only_torch_non_parakeet_ok(monkeypatch, fake_parakeet_env):
    monkeypatch.setattr(native_deps.sys, "platform", "win32")
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="moonshine", emit_to_stderr=False
        )
    assert ok is True
    assert msg is None


def test_darwin_gpu_detection_not_required(monkeypatch, fake_parakeet_env):
    """On darwin the guard returns before probing nvidia-smi/torch."""
    monkeypatch.setattr(native_deps.sys, "platform", "darwin")
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)

    def _boom():
        raise AssertionError("GPU probe should not run on darwin")

    monkeypatch.setattr(native_deps, "_has_nvidia_gpu", _boom)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is True
    assert msg is None
