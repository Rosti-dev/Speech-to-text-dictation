"""Tests for the run.py native-dependency guard.

Verifies the launcher's startup check that detects incompatible
pyarrow versions (pyarrow < 21 crashes with datasets 5.x because
``pa.json_()`` does not exist, and also had the MSVC runtime bug
fixed in pyarrow 19.0.0 — see apache/arrow#44855).
"""

from __future__ import annotations

import io
import logging
import sys
from contextlib import redirect_stderr
from unittest.mock import patch

import pytest

import run as launcher


@pytest.fixture
def fake_versions(monkeypatch):
    """Patch importlib.metadata.version so the guard sees chosen versions."""
    import importlib.metadata as _md

    def _set(pyarrow_ver: str | None, datasets_ver: str | None = None):
        def fake_version(name, *args, **kwargs):
            if name == "pyarrow" and pyarrow_ver is not None:
                return pyarrow_ver
            if name == "datasets" and datasets_ver is not None:
                return datasets_ver
            raise _md.PackageNotFoundError(name)

        monkeypatch.setattr(
            "importlib.metadata.version",
            fake_version,
            raising=False,
        )
        # Patch the already-imported binding in native_deps too.
        monkeypatch.setattr(
            "src.utils.native_deps._pkg_version",
            fake_version,
        )

    return _set


def test_check_passes_when_pyarrow_missing(capsys):
    """Missing pyarrow must not block startup -- the model load path
    will surface a clearer ImportError later."""
    with patch.dict(sys.modules, {"pyarrow": None}):
        result = launcher._check_native_dependencies()
    assert result is True


def test_check_passes_when_pyarrow_in_safe_range(fake_versions):
    fake_versions("21.0.0", datasets_ver="5.0.0")
    assert launcher._check_native_dependencies() is True

    fake_versions("24.0.0", datasets_ver="5.0.0")
    assert launcher._check_native_dependencies() is True


def test_check_fails_when_pyarrow_too_old(fake_versions, capsys, caplog):
    fake_versions("18.1.0", datasets_ver="5.0.0")
    with caplog.at_level(logging.ERROR, logger="run"):
        result = launcher._check_native_dependencies()
    assert result is False
    assert any(
        "18.1.0" in rec.message and "pyarrow" in rec.message
        for rec in caplog.records
    )
    captured = capsys.readouterr()
    assert "pyarrow" in captured.err
    assert "pip install" in captured.err


def test_check_handles_pre_release_strings(fake_versions):
    """pyarrow '21.0.0.dev0' parses to (21, 0, 0) which is the minimum."""
    fake_versions("21.0.0.dev0", datasets_ver="5.0.0")
    with redirect_stderr(io.StringIO()):
        assert launcher._check_native_dependencies() is True


def test_check_does_not_block_when_version_unparseable(fake_versions):
    """If version string is junk, fall through to 'safe' rather than crash."""
    fake_versions("not-a-version", datasets_ver="5.0.0")
    assert launcher._check_native_dependencies() is True


def test_check_blocks_launch_via_main(fake_versions, capsys):
    """run.py::main() must refuse to launch on a bad pyarrow version.

    We patch _fail_if_already_running so the test doesn't acquire the
    real .run.lock, and patch check_and_update to avoid network/git calls.
    """
    fake_versions("18.1.0", datasets_ver="5.0.0")

    with (
        patch.object(launcher, "_fail_if_already_running", return_value=True),
        patch.object(launcher, "check_and_update", return_value=False),
        patch.object(launcher, "_run_autoupdate"),
        pytest.raises(SystemExit) as exc_info,
    ):
        launcher.main([])
    assert exc_info.value.code == 1
