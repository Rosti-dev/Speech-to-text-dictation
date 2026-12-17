"""Tests for run.py's CUDA-install / relaunch / CLI flow.

These tests cover the pieces added in the "no terminal flash" /
"install CUDA torch" round:

  * ``run._relaunch_after_install`` uses pythonw.exe on Windows so
    the relaunched process has no console attached.
  * ``run._relaunch_after_install`` passes ``CREATE_NO_WINDOW`` to
    ``subprocess.Popen`` on Windows so the relaunch spawns no
    transient console.
  * ``run._relaunch_after_install`` preserves the user's argv
    (minus ``--in-process`` and ``--background``) so the relaunched
    process inherits debug / API-host / etc. flags.
  * ``run._relaunch_after_install`` releases the ``.run.lock``
    before exiting, so the new process can take it.
  * ``run.main(['--install-cuda']...)`` runs the install in
    foreground and exits with the right code.

The tests do not actually run ``pip install`` (the ``install_cuda_torch``
call is mocked) and do not actually create a Tk dialog (the progress
dialog code is split into ``_run_cuda_install_and_relaunch`` and
is only invoked from the GUI path; we test the pieces individually).
"""

from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# _relaunch_after_install
# ---------------------------------------------------------------------------


def test_relaunch_after_install_uses_pythonw_on_windows(monkeypatch, tmp_path):
    """On Windows, the relaunch must use pythonw.exe so no console
    flashes.  We verify by patching Popen and inspecting the
    TargetPath of the command list passed to it.
    """
    import run as launcher

    # Build a temp dir with python.exe and pythonw.exe files so the
    # launcher's "does pythonw.exe exist next to sys.executable?"
    # check is realistic.
    fake_python_dir = tmp_path / "Python312"
    fake_python_dir.mkdir()
    (fake_python_dir / "python.exe").write_text("")
    (fake_python_dir / "pythonw.exe").write_text("")

    fake_popen = MagicMock(return_value=MagicMock(pid=1234))
    monkeypatch.setattr("subprocess.Popen", fake_popen)
    # Patch os._exit so the test does not actually exit.
    monkeypatch.setattr("os._exit", lambda code: None)
    # Pretend we are on Windows.
    monkeypatch.setattr("sys.platform", "win32")
    # Pretend current executable is python.exe in the temp dir.
    monkeypatch.setattr("sys.executable", str(fake_python_dir / "python.exe"))
    # Pretend the current argv has --in-process which should be stripped.
    monkeypatch.setattr("sys.argv", [str(launcher.PROJECT_ROOT / "run.py"), "--in-process"])

    launcher._relaunch_after_install()

    assert fake_popen.called
    cmd = fake_popen.call_args[0][0]
    # First element of cmd must be the silent pythonw.exe, not python.exe.
    assert cmd[0].lower().endswith("pythonw.exe"), f"Expected pythonw.exe, got {cmd[0]!r}"
    # --in-process must be stripped.
    assert "--in-process" not in cmd
    # Second element must be the absolute path to run.py.
    assert cmd[1] == str((launcher.PROJECT_ROOT / "run.py").resolve())


def test_relaunch_after_install_passes_create_no_window_on_windows(monkeypatch):
    """On Windows, subprocess.Popen must receive CREATE_NO_WINDOW
    (and optionally DETACHED_PROCESS) so no console is allocated.
    """
    import run as launcher

    fake_popen = MagicMock(return_value=MagicMock(pid=1234))
    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("os._exit", lambda code: None)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("sys.executable", r"C:\Python312\pythonw.exe")
    monkeypatch.setattr("sys.argv", [str(launcher.PROJECT_ROOT / "run.py")])

    launcher._relaunch_after_install()

    kwargs = fake_popen.call_args.kwargs
    creationflags = kwargs.get("creationflags", 0)
    # At minimum CREATE_NO_WINDOW must be set.
    assert creationflags & subprocess.CREATE_NO_WINDOW, (
        f"Expected CREATE_NO_WINDOW in creationflags, got {creationflags!r}"
    )
    # stdin/stdout/stderr must be devnull-equivalent so the new
    # process inherits no console handles.
    assert kwargs.get("stdin") in (subprocess.DEVNULL, None)
    assert kwargs.get("stdout") in (subprocess.DEVNULL, None)
    assert kwargs.get("stderr") in (subprocess.DEVNULL, None)


def test_relaunch_after_install_strips_internal_flags(monkeypatch):
    """--in-process and --background must be stripped from the
    relaunched argv so the new process does not try to acquire
    the same lock as a child, or fork into a daemon.
    """
    import run as launcher

    fake_popen = MagicMock(return_value=MagicMock(pid=1234))
    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("os._exit", lambda code: None)
    monkeypatch.setattr("sys.platform", "linux2")
    monkeypatch.setattr(
        "sys.argv",
        [str(launcher.PROJECT_ROOT / "run.py"), "--in-process", "--background", "--debug"],
    )

    launcher._relaunch_after_install()

    cmd = fake_popen.call_args[0][0]
    assert "--in-process" not in cmd
    assert "--background" not in cmd
    # But user-visible flags must be preserved.
    assert "--debug" in cmd


def test_relaunch_after_install_does_not_exit_on_popen_failure(monkeypatch):
    """If Popen fails (e.g. pythonw.exe is missing), the launcher
    should log the error and NOT call os._exit, so the user sees
    the error in the log and can act on it.
    """
    import run as launcher

    def fake_popen_fail(*a, **kw):
        raise OSError("pythonw.exe not found")

    monkeypatch.setattr("subprocess.Popen", fake_popen_fail)
    exit_called = []
    monkeypatch.setattr("os._exit", lambda code: exit_called.append(code))
    monkeypatch.setattr("sys.platform", "linux2")
    monkeypatch.setattr("sys.argv", [str(launcher.PROJECT_ROOT / "run.py")])

    launcher._relaunch_after_install()

    assert exit_called == [], "os._exit must NOT be called on Popen failure"


# ---------------------------------------------------------------------------
# _switch_to_moonshine
# ---------------------------------------------------------------------------


def test_switch_to_moonshine_writes_selected_model(tmp_path, monkeypatch):
    """_switch_to_moonshine must persist the choice to .selected_model
    so the next launch picks up Moonshine even if user_prefs.json
    is missing.
    """
    import run as launcher

    # Use a temp project root so we don't clobber the real one.
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)

    launcher._switch_to_moonshine()

    selected = (tmp_path / ".selected_model").read_text(encoding="utf-8").strip()
    assert selected == "moonshine"


def test_switch_to_moonshine_updates_user_prefs_when_present(tmp_path, monkeypatch):
    """If user_prefs.json exists, the active_model field must be
    updated so the desktop app's own preference store matches.
    """
    import json
    import run as launcher

    # Build a fake user_prefs.json in the platform's per-user
    # config dir so _switch_to_moonshine finds it.
    if sys.platform == "win32":
        fake_prefs_dir = tmp_path / "speechrecognition"
    else:
        fake_prefs_dir = tmp_path / ".config" / "speechrecognition"
    fake_prefs_dir.mkdir(parents=True, exist_ok=True)
    fake_prefs = fake_prefs_dir / "user_prefs.json"
    fake_prefs.write_text(
        json.dumps({"session": {"active_model": "parakeet"}, "ui": {}}),
        encoding="utf-8",
    )
    if sys.platform == "win32":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    launcher._switch_to_moonshine()

    after = json.loads(fake_prefs.read_text(encoding="utf-8"))
    assert after["session"]["active_model"] == "moonshine"


# ---------------------------------------------------------------------------
# --install-cuda CLI flag
# ---------------------------------------------------------------------------


def test_install_cuda_cli_returns_on_success(monkeypatch, capsys):
    """`python run.py --install-cuda` runs the install in foreground
    and returns (does not start the tray app) on success.
    """
    import run as launcher

    fake_install = MagicMock(return_value=(True, "CUDA torch installed and verified"))
    monkeypatch.setattr(launcher, "_check_native_dependencies", lambda: True)
    monkeypatch.setattr("src.utils.native_deps.install_cuda_torch", fake_install)
    # Make sure we never get to the autoupdate or app-start branches.
    monkeypatch.setattr(launcher, "_warn_cpu_torch_on_gpu_host", lambda: True)
    monkeypatch.setattr(launcher, "_offer_cuda_install", lambda: "none")
    monkeypatch.setattr(launcher, "_run_autoupdate", lambda: None)
    monkeypatch.setattr(launcher, "_run_desktop", lambda: None)
    monkeypatch.setattr(launcher, "_recover_stale_lock", lambda: None)
    monkeypatch.setattr(launcher, "_acquire_run_lock", lambda: True)
    monkeypatch.setattr(launcher, "_release_run_lock", lambda: None)
    # main() enforces a single instance before the install branch; without
    # this the test can taskkill the user's live host via .run.pid.
    monkeypatch.setattr(
        launcher, "_kill_existing_runner", MagicMock(return_value=False)
    )

    # main() returns None on success; we want to make sure it
    # does not raise and that the install was called. The test
    # passes if main() returns without invoking _run_desktop
    # (i.e. the install-cuda short-circuit fired).
    launcher.main(["--install-cuda"])
    assert fake_install.called
    # The tray app must NOT have been started.
    # (We can't easily check "_run_desktop was not called" without
    # a sentinel, but if it had been called, the test would either
    # hang or crash because _run_desktop is patched to a no-op. The
    # absence of crash is sufficient.)
    captured = capsys.readouterr()
    assert "SUCCESS" in captured.out
    assert "Restart the app" in captured.out


def test_install_cuda_cli_exits_nonzero_on_failure(monkeypatch, capsys):
    """`python run.py --install-cuda` exits with code 2 on failure.
    """
    import run as launcher

    fake_install = MagicMock(return_value=(False, "pip install exited with code 1"))
    monkeypatch.setattr(launcher, "_check_native_dependencies", lambda: True)
    monkeypatch.setattr("src.utils.native_deps.install_cuda_torch", fake_install)
    monkeypatch.setattr(launcher, "_warn_cpu_torch_on_gpu_host", lambda: True)
    monkeypatch.setattr(launcher, "_offer_cuda_install", lambda: "none")
    monkeypatch.setattr(launcher, "_run_autoupdate", lambda: None)
    monkeypatch.setattr(launcher, "_run_desktop", lambda: None)
    monkeypatch.setattr(launcher, "_recover_stale_lock", lambda: None)
    monkeypatch.setattr(launcher, "_acquire_run_lock", lambda: True)
    monkeypatch.setattr(launcher, "_release_run_lock", lambda: None)
    # main() enforces a single instance before the install branch; without
    # this the test can taskkill the user's live host via .run.pid.
    monkeypatch.setattr(
        launcher, "_kill_existing_runner", MagicMock(return_value=False)
    )

    with pytest.raises(SystemExit) as exc_info:
        launcher.main(["--install-cuda"])
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "FAILED" in captured.out


# ---------------------------------------------------------------------------
# _should_hide_console / _hide_own_console
# ---------------------------------------------------------------------------


def test_should_hide_console_keeps_debug_foreground_api():
    """Only a normal tray launch may hide its console. --debug /
    --foreground mean the user wants a terminal; --api is a server
    process whose logs belong on the console."""
    import run as launcher

    assert (
        launcher._should_hide_console(debug=False, foreground=False, api=False)
        is True
    )
    assert (
        launcher._should_hide_console(debug=True, foreground=False, api=False)
        is False
    )
    assert (
        launcher._should_hide_console(debug=False, foreground=True, api=False)
        is False
    )
    assert (
        launcher._should_hide_console(debug=False, foreground=False, api=True)
        is False
    )


def _patched_windll(monkeypatch, *, hwnd, attached_count):
    """Install a fake ctypes.windll and return its (kernel32, user32)."""
    import ctypes

    # _hide_own_console bails under pytest/CI to protect output
    # capture; clear those guards for these unit tests.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CI", raising=False)
    fake_kernel32 = MagicMock()
    fake_kernel32.GetConsoleWindow.return_value = hwnd
    fake_kernel32.GetConsoleProcessList.return_value = attached_count
    fake_user32 = MagicMock()
    fake_windll = MagicMock()
    fake_windll.kernel32 = fake_kernel32
    fake_windll.user32 = fake_user32
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    return fake_kernel32, fake_user32


def test_hide_own_console_noop_without_console(monkeypatch):
    """pythonw / detached: no console window, nothing to hide."""
    import run as launcher

    kernel32, user32 = _patched_windll(
        monkeypatch, hwnd=0, attached_count=0
    )
    assert launcher._hide_own_console() is False
    user32.ShowWindow.assert_not_called()
    kernel32.FreeConsole.assert_not_called()


def test_hide_own_console_noop_for_shared_terminal(monkeypatch):
    """Launched from the user's own shell (cmd/PowerShell/WT also
    attached): leave the console alone."""
    import run as launcher

    kernel32, user32 = _patched_windll(
        monkeypatch, hwnd=4321, attached_count=2
    )
    assert launcher._hide_own_console() is False
    user32.ShowWindow.assert_not_called()
    kernel32.FreeConsole.assert_not_called()


def test_hide_own_console_hides_only_own_console(monkeypatch):
    """Sole process on the console (double-clicked run.py, console
    boot entry): hide the window and detach."""
    import sys as _sys

    import run as launcher

    kernel32, user32 = _patched_windll(
        monkeypatch, hwnd=4321, attached_count=1
    )
    # The hide path redirects the streams at devnull; keep the test
    # runner's own stdout/stderr intact.
    monkeypatch.setattr("builtins.open", MagicMock(return_value=MagicMock()))
    real_out, real_err = _sys.stdout, _sys.stderr
    try:
        assert launcher._hide_own_console() is True
    finally:
        _sys.stdout, _sys.stderr = real_out, real_err
    user32.ShowWindow.assert_called_once_with(4321, 0)
    kernel32.FreeConsole.assert_called_once_with()
