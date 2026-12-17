"""Single-instance enforcement via a kernel-level named mutex.

run.py's ``.run.lock`` mechanism covers launcher-based starts (run.py /
launch.pyw), but its psutil process scan only matches ``run.py`` in the
command line -- a launch.pyw instance (the standard shortcut / double-click
entry point) is invisible to it, and the venv re-exec path (os.execv on
Windows spawns a child instead of replacing the process) can leave two
live app processes running at once.

Two live app processes mean two keyboard hooks, two microphone streams
and two streaming workers -- each transcribing and pasting the same
audio. That is exactly the duplicate-text bug reported in the streaming
client (the host log showed the same chunk arriving as two separate
``/asr`` requests, milliseconds apart).

A named mutex closes the gap: the OS grants the handle to exactly one
process at a time regardless of how it was started, and the handle is
released automatically when the process dies -- even on a hard crash
(access violation) -- so no stale-lock recovery is ever needed.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Optional

_MUTEX_NAME = "Local\\SpeechRecognitionSystem"

# Keep the handle/file-descriptor alive for the lifetime of the process.
# Closing it would release the mutex and allow a second instance in.
_handle: Optional[int] = None
_lock_fd: Optional[int] = None


def acquire(wait_seconds: float = 0.0) -> bool:
    """Claim the single-instance mutex.

    Returns True if this process is the sole instance (mutex acquired),
    False if another live instance is already running. ``wait_seconds``
    lets an update handoff wait for the old process to finish exiting
    instead of racing its mutex release and quitting.
    """
    global _handle, _lock_fd
    if _handle is not None or _lock_fd is not None:
        return True

    deadline = time.monotonic() + max(0.0, float(wait_seconds))

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        ERROR_ALREADY_EXISTS = 183
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        while True:
            handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
            if not handle:
                # Cannot create the mutex; never block startup on failure.
                return True
            if ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
                _handle = int(handle)
                return True
            kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    # POSIX fallback: advisory lock file in the app data directory.
    # The descriptor stays open for the process lifetime; the OS releases
    # the lock automatically on exit or crash.
    from src.utils.logging import get_log_dir

    lock_path = get_log_dir().parent / "single_instance.lock"
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            return True
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
            continue
        _lock_fd = fd
        return True


def release() -> None:
    """Release the single-instance mutex.

    Used by tests and by explicit shutdown paths. The process normally
    keeps the handle for its whole lifetime, so calling this is optional
    in production.
    """
    global _handle, _lock_fd
    if _handle is not None:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle(ctypes.c_void_p(_handle))
        _handle = None
    if _lock_fd is not None:
        try:
            os.close(_lock_fd)
        except OSError:
            pass
        _lock_fd = None