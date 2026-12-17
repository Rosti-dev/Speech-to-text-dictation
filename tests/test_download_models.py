"""Tests for the model downloader script."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "download_models.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "download_models_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def downloader(tmp_path, monkeypatch):
    module = _load_module()
    cache_dir = tmp_path / "models-cache"
    monkeypatch.setattr(module, "configure_model_cache", lambda: cache_dir)
    return module, cache_dir


def test_main_downloads_selected_model_and_prints_cache(
    downloader, monkeypatch, capsys
):
    module, cache_dir = downloader
    calls = []

    def fake_check_gpu():
        calls.append(("gpu",))
        return False, "No GPU"

    def fake_download_nemo(hf_id, device):
        calls.append(("nemo", hf_id, device))
        return True

    monkeypatch.setattr(module, "check_gpu", fake_check_gpu)
    monkeypatch.setattr(module, "download_nemo_model", fake_download_nemo)
    monkeypatch.setattr(
        sys,
        "argv",
        ["download_models.py", "--models", "parakeet", "--cpu-only"],
    )

    rc = module.main()

    assert rc == 0
    assert calls == [
        ("nemo", "nvidia/parakeet-tdt-0.6b-v3", "cpu"),
    ]
    out = capsys.readouterr().out
    assert "VoxNote" in out
    assert str(cache_dir) in out


def test_main_returns_one_when_download_fails(downloader, monkeypatch, capsys):
    module, cache_dir = downloader
    monkeypatch.setattr(module, "check_gpu", lambda: (False, "No GPU"))
    monkeypatch.setattr(
        module, "download_nemo_model", lambda hf_id, device: False
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["download_models.py", "--models", "parakeet", "--cpu-only"],
    )

    rc = module.main()

    assert rc == 1
    out = capsys.readouterr().out
    assert str(cache_dir) in out
