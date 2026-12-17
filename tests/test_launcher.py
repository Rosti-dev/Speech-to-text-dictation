"""Launcher flag and background-spawn tests."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import run as launcher


def test_launcher_paths_are_isolated_from_the_live_app(tmp_path):
    """The test suite must never taskkill the user's running host.

    Regression guard (2026-12-03): the --install-cuda tests called
    launcher.main(), which read the real .run.pid and killed the live
    app. The autouse conftest fixture must keep both lock paths in the
    test's temp directory and disable the process scan.
    """
    assert launcher.RUN_LOCK_PATH == tmp_path / ".run.lock"
    assert launcher.RUN_LOCK_PID_PATH == tmp_path / ".run.pid"
    assert launcher._runner_candidates() == []


def test_debug_background_conflict_fails_before_spawn(capsys):
    with patch.object(launcher, "_fail_if_already_running") as fail_if_running:
        with pytest.raises(SystemExit) as exc_info:
            launcher.main(["--debug", "--background"])

    assert exc_info.value.code == 2
    fail_if_running.assert_not_called()
    assert "--debug cannot be combined with --background" in capsys.readouterr().err


def test_foreground_background_conflict_fails_before_spawn(capsys):
    with patch.object(launcher, "_fail_if_already_running") as fail_if_running:
        with pytest.raises(SystemExit) as exc_info:
            launcher.main(["--foreground", "--background"])

    assert exc_info.value.code == 2
    fail_if_running.assert_not_called()
    assert "--foreground cannot be combined with --background" in capsys.readouterr().err


def test_help_bypasses_run_lock_and_does_not_spawn():
    with (
        patch.object(launcher, "_fail_if_already_running") as fail_if_running,
        patch.object(launcher, "_spawn_background") as spawn_background,
        patch.object(launcher, "_run_desktop") as run_desktop,
        pytest.raises(SystemExit) as exc_info,
    ):
        launcher.main(["--help"])

    assert exc_info.value.code == 0
    fail_if_running.assert_not_called()
    spawn_background.assert_not_called()
    run_desktop.assert_not_called()


def test_background_spawns_child_without_background_flag():
    with (
        patch.object(launcher, "_check_native_dependencies", return_value=True),
        patch.object(launcher, "_run_autoupdate"),
        patch.object(launcher, "_fail_if_already_running", return_value=True),
        patch.object(launcher, "_spawn_background") as spawn_background,
        patch.object(launcher, "_run_desktop") as run_desktop,
    ):
        launcher.main(["--background"])

    spawn_background.assert_called_once_with([], api_mode=False)
    run_desktop.assert_not_called()


def test_api_background_uses_console_python_not_pythonw(tmp_path):
    captured: dict[str, object] = {}

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return MagicMock()

    stdout = io.BytesIO()
    stderr = io.BytesIO()

    with (
        patch.object(launcher, "_check_native_dependencies", return_value=True),
        patch.object(launcher, "_run_autoupdate"),
        patch.object(launcher, "_fail_if_already_running", return_value=True),
        patch.object(launcher, "_background_log_files", return_value=(stdout, stderr)),
        patch.object(launcher, "_gui_python", return_value=Path(sys.executable)),
        patch.object(launcher.subprocess, "Popen", side_effect=fake_popen),
    ):
        launcher.main(["--api", "--background"])

    assert captured["command"] == [str(Path(sys.executable)), str(launcher.PROJECT_ROOT / "run.py"), "--api"]
    assert captured["kwargs"]["env"][launcher.BACKGROUND_CHILD_ENV] == "1"
