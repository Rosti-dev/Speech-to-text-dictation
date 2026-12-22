"""Silent self-update: periodic pull + tray restart-to-apply.

The launcher checks once at startup (and that pull is imported fresh);
mid-session pulls run under the user's hands, so they only mark a
"restart pending" state that the tray surfaces as
``Restart to apply update (<sha>)``.
"""

from __future__ import annotations

import os
import subprocess
import threading
from unittest.mock import MagicMock, patch

import pytest

from src import autoupdate
from src import main as main_module
from src.autoupdate import UpdateResult


def _make_app():
    """Minimal Application shim for update-cycle/restart tests."""
    from pathlib import Path
    from types import SimpleNamespace

    from src.main import Application
    from src.state import AppState

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._shutdown_event = threading.Event()
    app._update_restart_sha = ""
    app._restart_in_progress = False
    app._autoupdate_thread = None
    app.state = SimpleNamespace(state=AppState.IDLE)
    app._request_progress_snapshot = lambda: None
    app._notify_restart_deferred = MagicMock()
    # The test conftest redirects PROJECT_ROOT to tmp_path; make the
    # launcher script exist there so the restart path is exercised.
    script = Path(main_module.PROJECT_ROOT) / "launch.pyw"
    try:
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# test launcher\n", encoding="utf-8")
    except OSError:
        pass
    return app


class TestUpdateCycle:
    def test_pull_marks_restart_pending_with_sha(self, monkeypatch):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr("src.autoupdate.check_and_update", lambda **kw: True)
        monkeypatch.setattr("src.autoupdate.current_head_short", lambda: "abc1234")

        moved = app._run_autoupdate_cycle()

        assert moved is True
        assert app._get_restart_update_label() == "abc1234"
        app.tray.update_menu.assert_called()

    def test_up_to_date_leaves_no_restart_entry(self, monkeypatch):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr("src.autoupdate.check_and_update", lambda **kw: False)

        moved = app._run_autoupdate_cycle()

        assert moved is False
        assert app._get_restart_update_label() is None

    def test_disabled_skips_check_entirely(self, monkeypatch):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: False
        check = MagicMock()
        monkeypatch.setattr("src.autoupdate.check_and_update", check)

        assert app._run_autoupdate_cycle() is False
        check.assert_not_called()

    def test_force_check_runs_while_disabled(self, monkeypatch):
        """The manual tray action must work with Auto-update off."""
        app = _make_app()
        app._is_autoupdate_enabled = lambda: False
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr("src.autoupdate.check_and_update", lambda **kw: True)
        monkeypatch.setattr("src.autoupdate.current_head_short", lambda: "deadbee")

        assert app._run_autoupdate_cycle(force_check=True) is True
        assert app._get_restart_update_label() == "deadbee"

    def test_typed_result_updated_returns_bool_true(self, monkeypatch):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        pref = MagicMock()
        monkeypatch.setattr("src.main.update_user_pref", pref)
        monkeypatch.setattr(
            "src.autoupdate.check_and_update",
            lambda **kw: UpdateResult(status="updated", detail="pulled"),
        )
        monkeypatch.setattr("src.autoupdate.current_head_short", lambda: "abc1234")

        moved = app._run_autoupdate_cycle()

        assert moved is True
        assert type(moved) is bool
        assert app._last_update_result.status == "updated"
        assert app._get_restart_update_label() == "abc1234"

    def test_typed_result_failure_returns_bool_false_and_stores_result(
        self, monkeypatch
    ):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr(
            "src.autoupdate.check_and_update",
            lambda **kw: UpdateResult(
                status="fetch_failed", detail="remote unreachable"
            ),
        )

        moved = app._run_autoupdate_cycle()

        assert moved is False
        assert type(moved) is bool
        assert app._last_update_result.status == "fetch_failed"
        assert app._last_update_result.detail == "remote unreachable"
        assert app._get_restart_update_label() is None

    @pytest.mark.parametrize(
        "status",
        ["fetch_failed", "pull_failed", "error", "not_git", "head_unknown"],
    )
    def test_failure_status_does_not_set_last_update_at(self, monkeypatch, status):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        pref = MagicMock()
        monkeypatch.setattr("src.main.update_user_pref", pref)
        monkeypatch.setattr(
            "src.autoupdate.check_and_update",
            lambda **kw: UpdateResult(status=status, detail="boom"),
        )

        assert app._run_autoupdate_cycle() is False
        kwargs = pref.call_args.kwargs
        assert "autoupdate_last_check_at" in kwargs
        assert "autoupdate_last_update_at" not in kwargs


class TestCheckForUpdatesNowDialog:
    def _run_dialog(self, monkeypatch, result):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        app._show_pairing_error_dialog = MagicMock()
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr("src.autoupdate.current_head_short", lambda: "abc1234")
        monkeypatch.setattr(
            "src.autoupdate.check_and_update", lambda **kw: result
        )
        app._check_for_updates_now()
        return app._show_pairing_error_dialog.call_args.kwargs

    def test_updated_shows_existing_wording(self, monkeypatch):
        kwargs = self._run_dialog(
            monkeypatch, UpdateResult(status="updated", detail="pulled")
        )
        assert kwargs["heading"] == "Update downloaded"
        assert "Restart to apply update" in kwargs["body"]

    def test_up_to_date_shows_existing_wording(self, monkeypatch):
        kwargs = self._run_dialog(
            monkeypatch, UpdateResult(status="up_to_date")
        )
        assert kwargs["heading"] == "Up to date"
        assert "No new commits" in kwargs["body"]

    def test_disabled_shows_disabled_not_failure(self, monkeypatch):
        kwargs = self._run_dialog(
            monkeypatch,
            UpdateResult(
                status="disabled", detail="Automatic updates are disabled."
            ),
        )
        assert kwargs["heading"] == "Updates disabled"
        assert kwargs["body"] == "Automatic updates are disabled."
        assert "failed" not in kwargs["heading"].lower()

    def test_not_git_shows_installed_build_not_failure(self, monkeypatch):
        kwargs = self._run_dialog(
            monkeypatch,
            UpdateResult(status="not_git", detail="Not a git repository"),
        )
        assert kwargs["title"] == "Check for updates"
        assert kwargs["heading"] == "Installed build"
        assert "failed" not in kwargs["heading"].lower()
        assert "failed" not in kwargs["body"].lower()
        assert "GitHub Releases" in kwargs["body"]
        assert "git checkout" in kwargs["body"]

    @pytest.mark.parametrize(
        "status,detail",
        [
            ("fetch_failed", "fatal: could not read from remote"),
            ("pull_failed", "error: Your local changes would be overwritten"),
            ("error", "git timed out: 30 seconds"),
            ("head_unknown", "Could not determine local or remote HEAD"),
        ],
    )
    def test_failure_statuses_show_failure_not_up_to_date(
        self, monkeypatch, status, detail
    ):
        kwargs = self._run_dialog(
            monkeypatch, UpdateResult(status=status, detail=detail)
        )
        assert kwargs["heading"] == "Update check failed"
        assert "Up to date" not in kwargs["heading"]
        assert detail in kwargs["body"]
        assert kwargs["body"].startswith("Update check failed:")


class TestCheckAndUpdateResults:
    def _patch_heads(self, monkeypatch, branch="main", local="a" * 40, remote="b" * 40):
        monkeypatch.setattr(autoupdate, "_get_current_branch", lambda: branch)
        monkeypatch.setattr(autoupdate, "_get_local_head", lambda: local)
        monkeypatch.setattr(autoupdate, "_get_remote_head", lambda b: remote)

    def test_disabled_status(self, monkeypatch):
        calls = []
        monkeypatch.setattr(autoupdate, "_run_git", lambda *a: calls.append(a))
        result = autoupdate.check_and_update(enabled=False)
        assert result.status == "disabled"
        assert bool(result) is False
        assert calls == []

    def test_not_git_status(self, monkeypatch):
        monkeypatch.setattr(autoupdate, "_get_current_branch", lambda: None)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "not_git"
        assert bool(result) is False

    def test_head_unknown_status(self, monkeypatch):
        self._patch_heads(monkeypatch, local=None, remote="b" * 40)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "head_unknown"
        assert result.local_head is None
        assert bool(result) is False

    def test_remote_head_unknown_status(self, monkeypatch):
        self._patch_heads(monkeypatch, remote=None)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "head_unknown"
        assert bool(result) is False

    def test_up_to_date_status(self, monkeypatch):
        self._patch_heads(monkeypatch, local="a" * 40, remote="a" * 40)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "up_to_date"
        assert bool(result) is False
        assert result.local_head == "a" * 40
        assert result.remote_head == "a" * 40

    def test_fetch_failed_status_and_redaction(self, monkeypatch):
        self._patch_heads(monkeypatch)
        stderr = (
            "fatal: unable to access "
            "'https://user:s3cr3t@github.com/org/repo.git/': "
            "Could not resolve host"
        )

        def fake_git(*args):
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout="", stderr=stderr
            )

        monkeypatch.setattr(autoupdate, "_run_git", fake_git)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "fetch_failed"
        assert bool(result) is False
        assert "s3cr3t" not in result.detail
        assert "user:" not in result.detail
        assert "https://***@github.com/org/repo.git/" in result.detail

    def test_pull_failed_status(self, monkeypatch):
        self._patch_heads(monkeypatch)

        def fake_git(*args):
            if args and args[0] == "fetch":
                return subprocess.CompletedProcess(
                    args=["git", *args], returncode=0, stdout="", stderr=""
                )
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=1,
                stdout="",
                stderr="error: Your local changes would be overwritten by merge",
            )

        monkeypatch.setattr(autoupdate, "_run_git", fake_git)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "pull_failed"
        assert bool(result) is False
        assert "local changes" in result.detail

    def test_updated_status_is_truthy(self, monkeypatch):
        self._patch_heads(monkeypatch)

        def fake_git(*args):
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=0,
                stdout="Updating abc..def\nFast-forward",
                stderr="",
            )

        monkeypatch.setattr(autoupdate, "_run_git", fake_git)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "updated"
        assert bool(result) is True
        assert result.local_head == "a" * 40
        assert result.remote_head == "b" * 40

    def test_force_check_runs_when_disabled(self, monkeypatch):
        self._patch_heads(monkeypatch, local="a" * 40, remote="a" * 40)
        result = autoupdate.check_and_update(enabled=False, force_check=True)
        assert result.status == "up_to_date"

    def test_timeout_returns_error_result(self, monkeypatch):
        def raise_timeout(*args):
            raise subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=30)

        monkeypatch.setattr(autoupdate, "_get_current_branch", lambda: "main")
        monkeypatch.setattr(autoupdate, "_run_git", raise_timeout)

        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "error"
        assert bool(result) is False
        assert "timed out" in result.detail

    def test_oserror_returns_error_result(self, monkeypatch):
        def raise_oserror(*args):
            raise OSError("cannot spawn process")

        monkeypatch.setattr(autoupdate, "_get_current_branch", lambda: "main")
        monkeypatch.setattr(autoupdate, "_run_git", raise_oserror)

        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "error"
        assert bool(result) is False
        assert "cannot spawn process" in result.detail

    def test_file_not_found_returns_error_result(self, monkeypatch):
        def raise_missing(*args):
            raise FileNotFoundError("git")

        monkeypatch.setattr(autoupdate, "_get_current_branch", lambda: "main")
        monkeypatch.setattr(autoupdate, "_run_git", raise_missing)

        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "error"
        assert bool(result) is False
        assert "git executable not found" in result.detail

    def test_detail_is_trimmed_and_capped(self, monkeypatch):
        self._patch_heads(monkeypatch)
        long_stderr = "  " + ("x" * 1000) + "\n"

        def fake_git(*args):
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout="", stderr=long_stderr
            )

        monkeypatch.setattr(autoupdate, "_run_git", fake_git)
        result = autoupdate.check_and_update(enabled=True)
        assert result.status == "fetch_failed"
        assert len(result.detail) <= 300
        assert not result.detail.startswith(" ")
        assert not result.detail.endswith("\n")

    def test_redact_detail_handles_token_urls(self):
        detail = autoupdate.redact_detail(
            "failed https://x-access-token:ghp_abc123@github.com/o/r.git"
        )
        assert "ghp_abc123" not in detail
        assert "x-access-token" not in detail
        assert "https://***@github.com/o/r.git" in detail

    def test_legacy_bool_compat_in_cycle(self, monkeypatch):
        app = _make_app()
        app._is_autoupdate_enabled = lambda: True
        monkeypatch.setattr("src.main.update_user_pref", MagicMock())
        monkeypatch.setattr("src.autoupdate.check_and_update", lambda **kw: True)
        monkeypatch.setattr("src.autoupdate.current_head_short", lambda: "abc1234")
        assert app._run_autoupdate_cycle() is True
        assert app._last_update_result.status == "updated"

        monkeypatch.setattr("src.autoupdate.check_and_update", lambda **kw: False)
        assert app._run_autoupdate_cycle() is False
        assert app._last_update_result.status == "up_to_date"


class TestUpdateWorkerLoop:
    def test_loop_runs_cycle_then_exits_on_shutdown(self, monkeypatch, tmp_path):
        (tmp_path / ".git").mkdir()
        app = _make_app()
        monkeypatch.setattr(main_module, "_AUTOUPDATE_STARTUP_DELAY_SECONDS", 0.01)
        monkeypatch.setattr(main_module, "_AUTOUPDATE_INTERVAL_SECONDS", 30.0)
        calls: list[bool] = []

        def cycle(force_check: bool = False) -> bool:
            calls.append(force_check)
            app._shutdown_event.set()
            return False

        app._run_autoupdate_cycle = cycle
        app._autoupdate_worker_loop()

        assert calls == [False]

    def test_loop_exits_immediately_when_shutdown_set(self, monkeypatch, tmp_path):
        (tmp_path / ".git").mkdir()
        app = _make_app()
        app._shutdown_event.set()
        called = MagicMock()
        app._run_autoupdate_cycle = called

        app._autoupdate_worker_loop()

        called.assert_not_called()

    def test_loop_returns_without_cycle_when_no_git_checkout(self, monkeypatch):
        app = _make_app()
        called = MagicMock()
        app._run_autoupdate_cycle = called

        app._autoupdate_worker_loop()

        called.assert_not_called()
        assert any(
            "Installed build" in str(call.args[0])
            for call in app.logger.info.call_args_list
        )


class TestRestartToApplyUpdate:
    def test_spawns_launcher_and_shuts_down(self):
        app = _make_app()
        app.shutdown = MagicMock()

        with patch("subprocess.Popen") as popen:
            started = app._restart_to_apply_update()

        assert started is True
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        assert "launch.pyw" in " ".join(cmd)
        # The successor must identify itself as the restart handoff so
        # run.py waits for this process to release .run.lock before failing
        # "already running"; otherwise the restart only closes the app.
        env = popen.call_args.kwargs["env"]
        assert env["SRS_RESTART_HANDOFF"] == "1"
        assert env["SRS_RESTART_PARENT_PID"] == str(os.getpid())
        app.shutdown.assert_called_once()

    def test_restart_handoff_waits_for_parent_pid_when_pid_file_missing(
        self, monkeypatch
    ):
        """Parent PID from env keeps waiting even if .run.pid vanished."""
        import run as launcher

        monkeypatch.setenv("SRS_RESTART_HANDOFF", "1")
        monkeypatch.setenv("SRS_RESTART_PARENT_PID", "4242")
        alive = iter([True, False])
        monkeypatch.setattr(
            launcher, "_pid_belongs_to_this_app",
            lambda pid: next(alive) if pid == 4242 else False,
        )
        lock_checks: list[int] = []
        monkeypatch.setattr(
            launcher, "_lock_pid_alive",
            lambda: lock_checks.append(1) or False,
        )
        slept: list[float] = []
        monkeypatch.setattr(
            launcher.time, "sleep", lambda seconds: slept.append(seconds)
        )
        monkeypatch.setattr(launcher.time, "monotonic", lambda: 0.0)
        launcher._wait_for_handoff_lock(timeout=60.0)
        assert len(slept) == 1
        assert lock_checks == []

    def test_restart_handoff_waits_for_old_lock_then_succeeds(
        self, monkeypatch
    ):
        import run as launcher

        monkeypatch.setenv("SRS_RESTART_HANDOFF", "1")
        alive = iter([True, True, False])
        monkeypatch.setattr(launcher, "_lock_pid_alive", lambda: next(alive))
        slept: list[float] = []
        monkeypatch.setattr(
            launcher.time, "sleep", lambda seconds: slept.append(seconds)
        )
        monkeypatch.setattr(
            launcher.time, "monotonic", lambda: 0.0
        )
        # Use a generous deadline so the fake monotonic=0 never expires.
        launcher._wait_for_handoff_lock(timeout=60.0)
        assert len(slept) == 2

    def test_restart_handoff_wait_is_inactive_for_normal_launch(
        self, monkeypatch
    ):
        import run as launcher

        monkeypatch.delenv("SRS_RESTART_HANDOFF", raising=False)
        called: list[int] = []
        monkeypatch.setattr(
            launcher, "_lock_pid_alive", lambda: called.append(1) or True
        )
        launcher._wait_for_handoff_lock(timeout=60.0)
        assert called == []

    def test_restart_handoff_wait_stops_after_timeout(self, monkeypatch):
        import run as launcher

        monkeypatch.setenv("SRS_RESTART_HANDOFF", "1")
        monkeypatch.setattr(launcher, "_lock_pid_alive", lambda: True)
        now = {"t": 0.0}

        def fake_monotonic():
            return now["t"]

        def fake_sleep(seconds):
            now["t"] += seconds

        monkeypatch.setattr(launcher.time, "monotonic", fake_monotonic)
        monkeypatch.setattr(launcher.time, "sleep", fake_sleep)
        launcher._wait_for_handoff_lock(timeout=0.5)
        assert now["t"] >= 0.5

    def test_double_invocation_is_guarded(self):
        app = _make_app()
        app.shutdown = MagicMock()
        app._restart_in_progress = True

        with patch("subprocess.Popen") as popen:
            assert app._restart_to_apply_update() is False

        popen.assert_not_called()
        app.shutdown.assert_not_called()

    def test_restart_is_deferred_while_recording(self):
        from types import SimpleNamespace

        from src.state import AppState

        app = _make_app()
        app.shutdown = MagicMock()
        app.state = SimpleNamespace(state=AppState.RECORDING)

        with patch("subprocess.Popen") as popen:
            assert app._restart_to_apply_update() is False

        popen.assert_not_called()
        app.shutdown.assert_not_called()
        app._notify_restart_deferred.assert_called_once()

    def test_spawn_failure_keeps_app_alive(self):
        app = _make_app()
        app.shutdown = MagicMock()

        with patch("subprocess.Popen", side_effect=OSError("no exec")):
            assert app._restart_to_apply_update() is False

        app.shutdown.assert_not_called()
        assert app._restart_in_progress is False
