"""Direct unit tests for ``src.utils.native_deps``.

The original ``run._check_native_dependencies`` is exercised end-to-end
via ``tests/test_native_deps.py`` (which patches the call from the
launcher's perspective).  This file covers the extracted module's
contract directly so future refactors of run.py's wrapper do not break
the lazy-load path that lives in ``src.models.service``.
"""

from __future__ import annotations

import io
import logging
from contextlib import redirect_stderr

import pytest

from src.utils.native_deps import (
    CUDA_INSTALL_STATE_DONE,
    CUDA_INSTALL_STATE_PENDING,
    CUDA_INSTALL_STATE_SKIPPED,
    MIN_OK_PYARROW,
    check_cpu_only_parakeet_compatible,
    check_native_dependencies,
    check_torch_cuda_compatible,
    clear_cuda_install_state,
    install_cuda_torch,
    read_cuda_install_state,
    should_offer_cuda_install,
    write_cuda_install_state,
)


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
            "src.utils.native_deps._pkg_version",
            fake_version,
        )

    return _set


def test_safe_when_pyarrow_missing(fake_versions):
    """If pyarrow is not installed the check defers to model load."""
    fake_versions(pyarrow_ver=None, datasets_ver="5.0.0")
    ok, msg = check_native_dependencies(emit_to_stderr=False)
    assert ok is True
    assert msg is None


def test_safe_when_pyarrow_at_or_above_minimum(fake_versions):
    fake_versions("21.0.0", datasets_ver="5.0.0")
    assert check_native_dependencies(emit_to_stderr=False)[0] is True
    fake_versions("24.0.0", datasets_ver="5.0.0")
    assert check_native_dependencies(emit_to_stderr=False)[0] is True
    fake_versions("24.99.99", datasets_ver="5.0.0")
    assert check_native_dependencies(emit_to_stderr=False)[0] is True


def test_unsafe_when_pyarrow_too_old_returns_remediation_message(fake_versions):
    fake_versions("18.1.0", datasets_ver="5.0.0")
    ok, message = check_native_dependencies(emit_to_stderr=False)
    assert ok is False
    assert message is not None
    assert "18.1.0" in message
    assert "pip install" in message
    assert "pyarrow" in message


def test_unsafe_message_mentions_datasets_when_relevant(fake_versions):
    """When datasets >= 5.0 is installed the message should mention it."""
    fake_versions("18.1.0", datasets_ver="5.0.0")
    ok, message = check_native_dependencies(emit_to_stderr=False)
    assert ok is False
    assert message is not None
    assert "5.0.0" in message  # datasets version mentioned
    assert "too old" in message.lower()


def test_unsafe_when_pyarrow_too_old_without_datasets(fake_versions):
    """Even without datasets the check should fail if pyarrow < 21."""
    fake_versions("18.1.0", datasets_ver=None)
    ok, message = check_native_dependencies(emit_to_stderr=False)
    assert ok is False
    assert message is not None
    assert "18.1.0" in message
    assert "pip install" in message


def test_safe_when_pyarrow_old_but_datasets_old_too(fake_versions):
    """datasets 3.x only needs pyarrow >= 15, but we still require >= 21
    for the MSVC fix.  The check should still flag it."""
    # Actually: our check flags pyarrow < 21 regardless.
    # This is stricter than strictly necessary but prevents the MSVC bug.
    fake_versions("15.0.0", datasets_ver="3.6.0")
    ok, _ = check_native_dependencies(emit_to_stderr=False)
    assert ok is False


def test_check_does_not_emit_to_stderr_when_silenced(fake_versions, capsys):
    fake_versions("18.1.0", datasets_ver="5.0.0")
    with redirect_stderr(io.StringIO()):
        ok, _ = check_native_dependencies(emit_to_stderr=False)
    assert ok is False
    captured = capsys.readouterr()
    assert "pyarrow" not in captured.err


def test_check_emits_to_stderr_by_default(fake_versions, capsys):
    fake_versions("18.1.0", datasets_ver="5.0.0")
    ok, _ = check_native_dependencies()  # emit_to_stderr default True
    assert ok is False
    captured = capsys.readouterr()
    assert "pyarrow" in captured.err
    assert "pip install" in captured.err


def test_check_handles_pre_release_versions(fake_versions):
    """``21.0.0.dev0`` parses to (21, 0, 0) which is the minimum."""
    fake_versions("21.0.0.dev0", datasets_ver="5.0.0")
    with redirect_stderr(io.StringIO()):
        ok, _ = check_native_dependencies(emit_to_stderr=False)
    # 21.0.0.dev0 parses as (21, 0, 0) which == MIN_OK_PYARROW
    assert ok is True


def test_check_does_not_crash_on_garbage_version_strings(fake_versions):
    """An unparseable pyarrow version string must not block startup."""
    fake_versions("not-a-version", datasets_ver="5.0.0")
    ok, msg = check_native_dependencies(emit_to_stderr=False)
    assert ok is True
    assert msg is None


def test_check_uses_injected_logger_when_provided(fake_versions, caplog):
    """The ``logger_to_use`` parameter overrides the module logger."""
    fake_versions("18.1.0", datasets_ver="5.0.0")

    class _Probe(logging.Logger):
        def __init__(self, name):
            super().__init__(name)

    probe_logger = logging.getLogger("test.native_deps_probe")
    with caplog.at_level(logging.ERROR, logger="test.native_deps_probe"):
        ok, _ = check_native_dependencies(
            emit_to_stderr=False, logger_to_use=probe_logger
        )
    assert ok is False
    # The probe logger should have at least one record mentioning pyarrow.
    assert any(
        "pyarrow" in rec.message and "18.1.0" in rec.message
        for rec in caplog.records
    )


def test_constants_match_documented_bounds():
    """If the bounds shift we want a test to fail loudly."""
    assert MIN_OK_PYARROW == (21, 0, 0)


# ---------------------------------------------------------------------
# Tests for check_torch_cuda_compatible
# ---------------------------------------------------------------------


@pytest.fixture
def fake_torch_and_gpu(monkeypatch):
    """Patch _safe_version (torch) and _has_nvidia_gpu for the CUDA check."""
    from src.utils import native_deps

    def _set(torch_ver, has_gpu):
        def fake_safe_version(name):
            if name == "torch":
                return torch_ver
            raise ImportError(f"unexpected package lookup: {name}")
        monkeypatch.setattr(native_deps, "_safe_version", fake_safe_version)
        monkeypatch.setattr(native_deps, "_has_nvidia_gpu", lambda: has_gpu)
        return native_deps

    return _set


def test_torch_check_safe_when_torch_missing(fake_torch_and_gpu):
    """No torch installed -> defer to import; not our problem."""
    fake_torch_and_gpu(torch_ver=None, has_gpu=True)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is True
    assert msg is None


def test_torch_check_safe_when_cpu_build_no_gpu(fake_torch_and_gpu):
    """CPU-only torch + no NVIDIA GPU -> consistent environment, OK."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is True
    assert msg is None


def test_torch_check_safe_when_cuda_build_with_gpu(fake_torch_and_gpu):
    """CUDA torch + GPU -> fine, no warning."""
    fake_torch_and_gpu(torch_ver="2.12.1+cu124", has_gpu=True)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is True
    assert msg is None


def test_torch_check_unsafe_when_cpu_build_with_gpu(fake_torch_and_gpu):
    """CPU-only torch + GPU present -> flag with the cu124 install command."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is False
    assert msg is not None
    # The remediation must point the user at the CUDA index URL.
    assert "download.pytorch.org/whl/cu124" in msg
    assert "pip install" in msg
    # And quote the installed version so the user can confirm.
    assert "2.12.1+cpu" in msg


def test_torch_check_emits_to_stderr_by_default(fake_torch_and_gpu, capsys):
    """Default ``emit_to_stderr=True`` should print the remediation."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    ok, _ = check_torch_cuda_compatible()
    assert ok is False
    captured = capsys.readouterr()
    assert "download.pytorch.org/whl/cu124" in captured.err


def test_torch_check_silent_when_silenced(fake_torch_and_gpu, capsys):
    """``emit_to_stderr=False`` keeps stderr clean for the lazy-load path."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    with redirect_stderr(io.StringIO()):
        ok, _ = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is False
    captured = capsys.readouterr()
    assert "download.pytorch.org" not in captured.err


def test_torch_check_uses_injected_logger(fake_torch_and_gpu, caplog):
    """``logger_to_use`` overrides the module logger."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    probe = logging.getLogger("test.torch_cuda_probe")
    with caplog.at_level(logging.ERROR, logger="test.torch_cuda_probe"):
        check_torch_cuda_compatible(
            emit_to_stderr=False, logger_to_use=probe
        )
    assert any(
        "2.12.1+cpu" in rec.message and "download.pytorch.org" in rec.message
        for rec in caplog.records
    )


def test_torch_check_handles_gpu_detection_failure(fake_torch_and_gpu, monkeypatch):
    """If nvidia-smi subprocess blows up, treat it as 'no GPU'."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=False)
    from src.utils import native_deps
    monkeypatch.setattr(
        native_deps,
        "_has_nvidia_gpu",
        lambda: (_ for _ in ()).throw(OSError("simulated smi failure")),
    )
    with redirect_stderr(io.StringIO()):
        ok, _ = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is True


def test_torch_check_handles_missing_torch_metadata(monkeypatch):
    """No torch metadata -> defer to import path, do not crash."""
    from src.utils import native_deps
    monkeypatch.setattr(native_deps, "_safe_version", lambda name: None)
    monkeypatch.setattr(native_deps, "_has_nvidia_gpu", lambda: True)
    with redirect_stderr(io.StringIO()):
        ok, _ = check_torch_cuda_compatible(emit_to_stderr=False)
    assert ok is True


def test_has_nvidia_gpu_returns_bool_on_no_smi(monkeypatch):
    """Without an nvidia-smi binary, _has_nvidia_gpu must return False."""
    from src.utils import native_deps
    monkeypatch.setattr(native_deps.shutil, "which", lambda _: None)
    assert native_deps._has_nvidia_gpu() is False


def test_has_nvidia_gpu_returns_false_on_subprocess_error(monkeypatch):
    """nvidia-smi present but subprocess failure -> False (no crash)."""
    from src.utils import native_deps
    monkeypatch.setattr(
        native_deps.shutil, "which", lambda _: "C:/fake/nvidia-smi"
    )

    class _FakeProc:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        native_deps.subprocess,
        "run",
        lambda *a, **kw: _FakeProc(),
    )
    assert native_deps._has_nvidia_gpu() is False


def test_has_nvidia_gpu_hides_console_window(monkeypatch):
    """The nvidia-smi probe must never flash a console on Windows: the
    app runs under pythonw, and an unflagged subprocess pops a terminal
    window on the user's desktop (reported on client laptops)."""
    import sys

    from src.utils import native_deps

    monkeypatch.setattr(
        native_deps.shutil, "which", lambda _: "C:/fake/nvidia-smi"
    )
    calls = {}

    class _FakeProc:
        returncode = 0
        stdout = "NVIDIA GeForce RTX 2070 SUPER\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        calls.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(native_deps.subprocess, "run", fake_run)

    assert native_deps._has_nvidia_gpu() is True
    assert "creationflags" in calls
    if sys.platform == "win32":
        assert calls["creationflags"] == getattr(
            native_deps.subprocess, "CREATE_NO_WINDOW", 0
        )
    else:
        assert calls["creationflags"] == 0


# ---------------------------------------------------------------------
# Tests for check_cpu_only_parakeet_compatible
# ---------------------------------------------------------------------


@pytest.fixture
def fake_parakeet_env(monkeypatch):
    """Patch torch+GPU detection for the parakeet CPU guard."""
    from src.utils import native_deps

    def _set(torch_ver, has_gpu):
        def fake_safe_version(name):
            if name == "torch":
                return torch_ver
            raise ImportError(f"unexpected package lookup: {name}")
        monkeypatch.setattr(native_deps, "_safe_version", fake_safe_version)
        monkeypatch.setattr(native_deps, "_has_nvidia_gpu", lambda: has_gpu)
        return native_deps

    return _set


def test_parakeet_ok_when_not_parakeet(fake_parakeet_env):
    """Non-parakeet models are never blocked, regardless of torch."""
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="moonshine", emit_to_stderr=False
        )
    assert ok is True
    assert msg is None


def test_parakeet_ok_when_gpu_present(fake_parakeet_env):
    """If an NVIDIA GPU is present, the parakeet check passes even if
    torch is CPU-only -- the user can install CUDA torch after."""
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=True)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is True
    assert msg is None


def test_parakeet_ok_when_torch_has_cuda(fake_parakeet_env):
    """If torch is a CUDA build (no GPU visible here but
    ``+cu124`` wheel installed), defer to the import path."""
    fake_parakeet_env(torch_ver="2.12.1+cu124", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is True
    assert msg is None


def test_parakeet_blocked_on_cpu_only_no_gpu(fake_parakeet_env):
    """The bad combo: parakeet + CPU-only torch + no NVIDIA GPU.
    Returns False with the remediation block."""
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is False
    assert msg is not None
    # The remediation must mention both options so the user can pick.
    assert "Option A" in msg
    assert "Option B" in msg
    assert "cu124" in msg
    assert "moonshine" in msg.lower()


def test_parakeet_blocked_emits_to_stderr_by_default(fake_parakeet_env, capsys):
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    ok, msg = check_cpu_only_parakeet_compatible(model_name="parakeet")
    assert ok is False
    captured = capsys.readouterr()
    assert "Option A" in captured.err
    assert "Option B" in captured.err


def test_parakeet_blocked_silent_when_silenced(fake_parakeet_env, capsys):
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is False
    captured = capsys.readouterr()
    assert "Option A" not in captured.err


def test_parakeet_blocked_handles_gpu_detection_failure(fake_parakeet_env, monkeypatch):
    """If nvidia-smi throws, treat it as 'no GPU' and apply the
    CPU-parakeet guard."""
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    from src.utils import native_deps
    monkeypatch.setattr(
        native_deps,
        "_has_nvidia_gpu",
        lambda: (_ for _ in ()).throw(OSError("smi died")),
    )
    with redirect_stderr(io.StringIO()):
        ok, msg = check_cpu_only_parakeet_compatible(
            model_name="parakeet", emit_to_stderr=False
        )
    assert ok is False
    assert msg is not None


def test_is_torch_cpu_only_detects_cpu_suffix(fake_parakeet_env):
    fake_parakeet_env(torch_ver="2.12.1+cpu", has_gpu=False)
    from src.utils import native_deps
    assert native_deps._is_torch_cpu_only() is True


def test_is_torch_cpu_only_detects_cu_suffix(fake_parakeet_env):
    fake_parakeet_env(torch_ver="2.12.1+cu124", has_gpu=False)
    from src.utils import native_deps
    assert native_deps._is_torch_cpu_only() is False


def test_is_torch_cpu_only_returns_false_when_torch_missing(fake_parakeet_env):
    fake_parakeet_env(torch_ver=None, has_gpu=False)
    from src.utils import native_deps
    # No torch -> defer to import path; we don't claim it's CPU-only.
    assert native_deps._is_torch_cpu_only() is False


# ---------------------------------------------------------------------
# Tests for the auto-install flow
# ---------------------------------------------------------------------


@pytest.fixture
def temp_marker_path(monkeypatch, tmp_path):
    """Redirect the CUDA install marker file to tmp_path."""
    from src.utils import native_deps
    fake_marker = tmp_path / "torch-cuda-install.state"
    monkeypatch.setattr(
        native_deps,
        "get_cuda_install_marker_path",
        lambda: fake_marker,
    )
    return fake_marker


def test_should_offer_cuda_install_when_cpu_torch_and_gpu_present(
    temp_marker_path, fake_torch_and_gpu
):
    """The bad combo -> offer the install."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    assert should_offer_cuda_install() is True


def test_should_not_offer_cuda_install_when_torch_has_cuda(
    temp_marker_path, fake_torch_and_gpu
):
    fake_torch_and_gpu(torch_ver="2.12.1+cu124", has_gpu=True)
    assert should_offer_cuda_install() is False


def test_should_not_offer_cuda_install_when_no_gpu(
    temp_marker_path, fake_torch_and_gpu
):
    """CPU + no-GPU is the client's case: parakeet should be blocked
    via the existing check_cpu_only_parakeet_compatible gate, NOT
    the CUDA install prompt (which is for hosts with NVIDIA hardware)."""
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=False)
    assert should_offer_cuda_install() is False


def test_should_not_offer_cuda_install_when_user_skipped(
    temp_marker_path, fake_torch_and_gpu
):
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    write_cuda_install_state(CUDA_INSTALL_STATE_SKIPPED)
    assert should_offer_cuda_install() is False


def test_should_not_offer_cuda_install_when_install_done(
    temp_marker_path, fake_torch_and_gpu
):
    fake_torch_and_gpu(torch_ver="2.12.1+cpu", has_gpu=True)
    write_cuda_install_state(CUDA_INSTALL_STATE_DONE)
    assert should_offer_cuda_install() is False


def test_cuda_install_state_round_trip(temp_marker_path):
    write_cuda_install_state(CUDA_INSTALL_STATE_PENDING)
    assert read_cuda_install_state() == CUDA_INSTALL_STATE_PENDING
    write_cuda_install_state(CUDA_INSTALL_STATE_SKIPPED)
    assert read_cuda_install_state() == CUDA_INSTALL_STATE_SKIPPED
    clear_cuda_install_state()
    assert read_cuda_install_state() is None


def test_cuda_install_state_write_does_not_crash_on_bad_path(
    monkeypatch, tmp_path
):
    """Write must be best-effort: even if the directory is unwritable
    or the path is broken, it must not raise."""
    from src.utils import native_deps

    def bad_marker():
        return tmp_path / "nonexistent" / "missing" / "marker"

    monkeypatch.setattr(native_deps, "get_cuda_install_marker_path", bad_marker)
    # Should NOT raise; just silently fail.
    write_cuda_install_state(CUDA_INSTALL_STATE_SKIPPED)


def test_cuda_install_state_clear_when_no_file(temp_marker_path):
    """Clearing a non-existent marker is a no-op, not an error."""
    clear_cuda_install_state()  # must not raise
    assert read_cuda_install_state() is None


def test_install_cuda_torch_uses_sys_executable(monkeypatch):
    """The pip subprocess must be invoked via ``sys.executable -m pip``
    so the install uses the SAME Python the app is running under.
    Hard-coding ``pip`` on PATH would use a different interpreter."""
    import sys as _sys
    from src.utils.native_deps import install_cuda_torch

    captured = {}

    class _FakeProc:
        returncode = 0
        stdout_lines = ["Successfully installed torch-2.12.1+cu124\n", ""]

        def __init__(self):
            self._iter = iter(self.stdout_lines)
            self.stdout = self

        def readline(self):
            try:
                return next(self._iter)
            except StopIteration:
                return ""

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def kill(self):
            return None

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    # Make _verify_torch_sees_cuda return False so the result is
    # (False, "pip install succeeded but torch..."). This is enough
    # to verify the command line.
    monkeypatch.setattr(
        "src.utils.native_deps._verify_torch_sees_cuda",
        lambda: False,
    )
    ok, summary = install_cuda_torch(cu_tag="cu124")
    # The result is False here because _verify returns False; the
    # important thing is that the command was built correctly.
    assert ok is False
    assert "cmd" in captured
    cmd = captured["cmd"]
    assert cmd[0] == _sys.executable
    assert cmd[1:3] == ["-m", "pip"]
    assert "--force-reinstall" in cmd
    assert "torch" in cmd
    assert "torchaudio" in cmd
    assert "--index-url" in cmd
    # The cu124 URL must be the install source.
    assert any("cu124" in str(a) for a in cmd)
    # Must not be hard-coded to 'pip' on PATH.
    assert cmd[0] != "pip"


def test_install_cuda_torch_writes_pending_marker_during_run(
    monkeypatch, temp_marker_path
):
    """While the install is in flight the marker must be PENDING so
    a second concurrent launch (rare but possible) sees the in-
    progress state and backs off."""
    from src.utils.native_deps import install_cuda_torch

    seen_states = []

    real_write = write_cuda_install_state

    def tracking_write(state):
        seen_states.append(state)
        real_write(state)

    monkeypatch.setattr(
        "src.utils.native_deps.write_cuda_install_state", tracking_write
    )

    class _FakeProc:
        returncode = 0
        _lines = [""]
        def __init__(self):
            self.stdout = self
        def readline(self):
            return ""
        def wait(self, timeout=None):
            return 0
        def poll(self):
            return 0
        def kill(self):
            return None

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(
        "src.utils.native_deps._verify_torch_sees_cuda", lambda: True
    )
    install_cuda_torch()
    assert CUDA_INSTALL_STATE_PENDING in seen_states
    assert CUDA_INSTALL_STATE_DONE in seen_states


def test_install_cuda_torch_returns_false_on_nonzero_exit(monkeypatch):
    """pip exit non-zero -> ok=False with summary."""
    from src.utils.native_deps import install_cuda_torch

    class _FakeProc:
        returncode = 1
        def __init__(self):
            self.stdout = self
        def readline(self):
            return ""
        def wait(self, timeout=None):
            return 1
        def poll(self):
            return 1
        def kill(self):
            return None

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _FakeProc())
    ok, summary = install_cuda_torch()
    assert ok is False
    assert "1" in summary or "exit" in summary.lower()


def test_install_cuda_torch_returns_false_on_timeout(monkeypatch):
    """If the install takes longer than timeout_seconds we kill the
    process and return ok=False with a 'timed out' summary."""
    from src.utils.native_deps import install_cuda_torch

    class _FakeProc:
        def __init__(self):
            self.stdout = self
        def readline(self):
            import time as _t
            _t.sleep(2.0)  # longer than the 1s test timeout
            return ""
        def wait(self, timeout=None):
            return -1
        def poll(self):
            return None
        def kill(self):
            return None

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _FakeProc())
    ok, summary = install_cuda_torch(timeout_seconds=1)
    assert ok is False
    assert "timed out" in summary.lower()


def test_install_cuda_torch_returns_false_on_oserror(monkeypatch):
    """If Popen itself fails (e.g. permission denied), return ok=False."""
    from src.utils.native_deps import install_cuda_torch

    def fake_popen(*a, **kw):
        raise OSError("permission denied")

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    ok, summary = install_cuda_torch()
    assert ok is False
    assert "pip" in summary.lower() or "launch" in summary.lower()


def test_install_cuda_torch_success_when_verify_says_cuda(monkeypatch, temp_marker_path):
    from src.utils.native_deps import install_cuda_torch

    class _FakeProc:
        returncode = 0
        def __init__(self):
            self.stdout = self
        def readline(self):
            return ""
        def wait(self, timeout=None):
            return 0
        def poll(self):
            return 0
        def kill(self):
            return None

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(
        "src.utils.native_deps._verify_torch_sees_cuda", lambda: True
    )
    ok, summary = install_cuda_torch()
    assert ok is True
    assert "CUDA" in summary or "verified" in summary.lower()
    assert read_cuda_install_state() == CUDA_INSTALL_STATE_DONE


def test_install_cuda_torch_invokes_status_callback(monkeypatch):
    """status_callback must be called with the pip output lines so the
    progress dialog in run.py can display live status."""
    from src.utils.native_deps import install_cuda_torch

    seen = []

    class _FakeProc:
        returncode = 0
        def __init__(self):
            self.stdout = self
            self._lines = ["Downloading torch-2.6.0+cu124\n", "Installing collected packages: torch\n", ""]
            self._i = 0
        def readline(self):
            if self._i >= len(self._lines):
                return ""
            line = self._lines[self._i]
            self._i += 1
            return line
        def wait(self, timeout=None):
            return 0
        def poll(self):
            return 0
        def kill(self):
            return None

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr("src.utils.native_deps._verify_torch_sees_cuda", lambda: True)

    install_cuda_torch(status_callback=seen.append)
    # We expect at least the "Running: pip install" prelude plus
    # the two fake pip output lines.
    assert any("Running: pip install" in s for s in seen)
    assert any("Downloading" in s for s in seen)
    assert any("Installing collected" in s for s in seen)
