"""Tests for the run.py PID/lock stale-recovery logic.

These tests exercise the branch of ``_lock_pid_alive`` where
``.run.lock`` exists on disk but the advisory ``.run.pid`` is absent.
This is the "legacy/abandoned lock" state -- a previous launch crashed
or was killed before the PID file got written or cleaned up.

The launcher must NOT treat that state as "instance already running".
It should defer to ``_existing_runner_process`` (psutil scan) to decide
whether the lock is genuinely held or stale.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import run as launcher


def _setup_legacy_lock(tmp_path, monkeypatch):
    """Point the launcher at a tmp project root and create a stale .run.lock."""
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", tmp_path / ".run.lock")
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", tmp_path / ".run.pid")

    # Create the legacy lock file with no sibling .run.pid.
    (tmp_path / ".run.lock").write_bytes(b"x")
    assert not (tmp_path / ".run.pid").exists()


def test_lock_pid_alive_legacy_lock_no_process_is_stale(tmp_path, monkeypatch):
    """Lock file present, PID file missing, no live process: NOT alive.

    This is the bug the user hit -- the previous implementation returned
    True here, blocking every subsequent launch with "already running".
    """
    _setup_legacy_lock(tmp_path, monkeypatch)

    # No live run.py process on the system.
    with patch.object(launcher, "_existing_runner_process", return_value=None):
        assert launcher._lock_pid_alive() is False


def test_lock_pid_alive_legacy_lock_with_live_process_is_held(tmp_path, monkeypatch):
    """Lock file present, PID file missing, but a live run.py exists: held."""
    _setup_legacy_lock(tmp_path, monkeypatch)

    fake_proc = MagicMock()
    with patch.object(launcher, "_existing_runner_process", return_value=fake_proc):
        assert launcher._lock_pid_alive() is True


def test_recover_stale_lock_deletes_legacy_lock(tmp_path, monkeypatch, capsys):
    """Stale legacy lock (no PID) is removed when no live process exists."""
    _setup_legacy_lock(tmp_path, monkeypatch)

    with patch.object(launcher, "_existing_runner_process", return_value=None):
        launcher._recover_stale_lock()

    # The lock file is removed.
    assert not (tmp_path / ".run.lock").exists()
    # And a recovery message was logged to stderr.
    err = capsys.readouterr().err
    assert "Removed stale" in err


def test_recover_stale_lock_keeps_lock_when_live_process_found(tmp_path, monkeypatch):
    """If psutil finds a live run.py, the legacy lock is NOT removed."""
    _setup_legacy_lock(tmp_path, monkeypatch)

    fake_proc = MagicMock()
    with patch.object(launcher, "_existing_runner_process", return_value=fake_proc):
        launcher._recover_stale_lock()

    # Lock left intact because a live holder was detected.
    assert (tmp_path / ".run.lock").exists()


def test_fail_if_already_running_recovers_legacy_stale_lock(tmp_path, monkeypatch):
    """End-to-end: stale legacy lock + no live process = launcher recovers and starts.

    Regression test for the user's crash: ``start.bat`` refused to
    launch because a stale ``.run.lock`` from a previous session was
    present without ``.run.pid``, and the old ``_lock_pid_alive``
    returned True unconditionally.
    """
    _setup_legacy_lock(tmp_path, monkeypatch)
    # Also patch _acquire_run_lock so we don't actually take an OS lock
    # in the test process. We only want to verify the recovery path.
    monkeypatch.setattr(launcher, "_RUN_LOCK_HANDLE", MagicMock())

    with (
        patch.object(launcher, "_existing_runner_process", return_value=None),
        patch.object(launcher, "_acquire_run_lock", return_value=True) as acquire,
    ):
        result = launcher._fail_if_already_running()

    assert result is True
    # The stale .run.lock was deleted by the recovery path.
    assert not (tmp_path / ".run.lock").exists()
    # And we attempted to acquire a fresh lock.
    acquire.assert_called_once()


def test_fail_if_already_running_refuses_when_live_process_found(tmp_path, monkeypatch, capsys):
    """Stale legacy lock + live process found = launcher refuses to start."""
    _setup_legacy_lock(tmp_path, monkeypatch)

    fake_proc = MagicMock()
    with (
        patch.object(launcher, "_existing_runner_process", return_value=fake_proc),
        patch.object(launcher, "_acquire_run_lock", return_value=True) as acquire,
    ):
        result = launcher._fail_if_already_running()

    assert result is False
    # The legacy lock is NOT deleted (there's a real holder).
    assert (tmp_path / ".run.lock").exists()
    # And we never tried to acquire a new lock.
    acquire.assert_not_called()
    err = capsys.readouterr().err
    assert "already running" in err.lower()


def _setup_pid_lock(tmp_path, monkeypatch, pid_text):
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", tmp_path / ".run.lock")
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", tmp_path / ".run.pid")
    (tmp_path / ".run.lock").write_bytes(b"\x00x")
    (tmp_path / ".run.pid").write_text(str(pid_text), encoding="ascii")


def _fake_proc(name, cmdline=(), cwd="", status="running"):
    import psutil

    proc = MagicMock()
    proc.is_running.return_value = True
    proc.name.return_value = name
    proc.cmdline.return_value = list(cmdline)
    proc.cwd.return_value = cwd
    proc.status.return_value = status
    return proc


def test_lock_pid_reused_by_unrelated_process_is_stale(tmp_path, monkeypatch):
    """A recycled PID belonging to another program must not block launch."""
    import psutil

    _setup_pid_lock(tmp_path, monkeypatch, 15116)
    fake = _fake_proc("parsecd.exe", ["parsecd.exe"])
    with patch.object(psutil, "Process", return_value=fake):
        assert launcher._lock_pid_alive() is False
        launcher._recover_stale_lock()
    assert not (tmp_path / ".run.pid").exists()


def test_lock_pid_of_real_app_process_is_alive(tmp_path, monkeypatch):
    """A Python process running this project still counts as the holder."""
    import psutil

    _setup_pid_lock(tmp_path, monkeypatch, 2222)
    fake = _fake_proc(
        "pythonw.exe",
        ["pythonw.exe", str(tmp_path / "launch.pyw")],
        cwd=str(tmp_path),
    )
    with patch.object(psutil, "Process", return_value=fake):
        assert launcher._lock_pid_alive() is True


def test_acquire_run_lock_writes_single_byte(tmp_path, monkeypatch):
    """Lock file must stay exactly one byte for the OS lock primitive."""
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", tmp_path / ".run.lock")
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", tmp_path / ".run.pid")
    monkeypatch.setattr(launcher, "_RUN_LOCK_HANDLE", None)
    (tmp_path / ".run.lock").write_bytes(b"\x00x")
    assert launcher._acquire_run_lock() is True
    launcher._release_run_lock()
    # Windows blocks reading the locked byte range until it is released.
    assert (tmp_path / ".run.lock").read_bytes() == b"x"
