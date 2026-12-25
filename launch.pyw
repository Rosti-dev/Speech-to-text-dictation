#!/usr/bin/env python3
"""Cross-platform single-entry launcher for SpeechRecognitionSystem.

This file replaces the platform-specific launchers (Launch.vbs, start.bat,
start.sh, fix-shortcut.ps1) with ONE entry point that works everywhere.

Why .pyw?
---------
- Windows: the .pyw extension is registered by the Python launcher to
  invoke ``pythonw.exe``, which has NO console window attached. Double-
  clicking launch.pyw from Explorer, or invoking it from a .lnk shortcut,
  therefore never flashes a terminal window.
- Linux/macOS: the .pyw extension is treated as a regular Python file.
  The shebang line lets the user run ``./launch.pyw`` directly, or
  double-click it in a file manager that supports running executables.

Design
------
Launch is in-process: ``launch.pyw`` imports ``run.py`` and calls its
``main()`` directly. There is no detached subprocess, no second Python
startup, no second round of heavy imports (torch / NeMo / etc.). The
file's ``.pyw`` extension already puts us under ``pythonw.exe`` on
Windows, so no console window ever appears -- we get the no-flash
behavior without paying for an extra interpreter.

This eliminates one of the two process hops the previous detached-spawn
design required, and removes the brief terminal flash users saw when the
detached child briefly inherited a console under some Windows builds.

What it does
------------
1. Locate the project root (the directory this file lives in).
2. Insert the project root on ``sys.path`` so ``run.py`` imports cleanly.
3. Call ``run.main(["--in-process", *argv])`` -- ``--in-process`` is
   an internal flag that tells ``run.py`` to defer autoupdate (the
   slow ``git fetch`` + ``git pull --ff-only`` step) onto a daemon
   thread that ``Application.run()`` spawns after the tray icon is up.
4. Return ``run.main()``'s exit code.

The in-process flag also keeps the lock acquisition and the pyarrow
native-deps check synchronous (both must run before any heavy work
because they are correctness guards, not UX optimizations).

The child (run.py) handles:
- Lock + PID file acquisition / stale-lock recovery.
- Native deps check (pyarrow version, etc.).
- Auto-update (deferred to a daemon thread in --in-process mode).
- Spawning the actual app (tray icon, hotkeys, API host, etc.).

Result: never any console window flash, no per-platform launcher setup.
A .lnk / .desktop shortcut that points at launch.pyw works indefinitely,
and the tray icon appears as soon as the heavy imports and
initialization have completed -- the ``git fetch`` no longer blocks the
user from seeing the UI.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# The directory this file lives in is the project root.
PROJECT_ROOT = Path(__file__).resolve().parent

# Env-var guard so the venv relaunch below can never loop.
_VENV_RELAUNCH_ENV = "SRS_LAUNCHED_VIA_VENV"


def _venv_interpreter() -> "Path | None":
    """Path to the project venv's silent interpreter, or None.

    Windows: ``venv\\Scripts\\pythonw.exe`` (consoleless GUI binary).
    POSIX:   ``venv/bin/python`` (there is no pythonw on Unix).
    """
    if os.name == "nt":
        candidate = PROJECT_ROOT / "venv" / "Scripts" / "pythonw.exe"
    else:
        candidate = PROJECT_ROOT / "venv" / "bin" / "python"
    return candidate if candidate.exists() else None


def _ensure_venv_interpreter() -> None:
    """Re-exec under the project venv when invoked with the wrong Python.

    On Windows the ``.pyw`` file association is registered to the
    *system* Python launcher (``pyw.exe``), which resolves to the system
    Python rather than the project venv.  Double-clicking ``launch.pyw``
    (or running ``start.bat``, which historically pointed at the system
    pythonw) therefore executes us under the system interpreter.  That
    environment often carries a newer numpy (e.g. 2.5) which numba
    rejects at import time -- ``import numba`` raises immediately -- and
    that breaks librosa, which breaks NeMo's
    ``AudioToMelSpectrogramPreprocessor``, so the parakeet model can
    NEVER finish loading.  Remote clients then see "model loading" /
    transcription errors forever, even though the venv stack
    (numpy<2.5 + numba 0.66 + CUDA torch) is perfectly healthy.

    The fix: if we are not already running under the project venv,
    re-exec this same file under the venv interpreter and exit.  The
    venv is the only environment with the pinned, working dependency
    set, so every entry path (shortcut, start.bat, double-click,
    ``python launch.pyw``) ends up in the same good interpreter.
    """
    if os.environ.get(_VENV_RELAUNCH_ENV) == "1":
        return  # already relaunched under the venv; never loop.
    if Path(sys.prefix).resolve() == (PROJECT_ROOT / "venv").resolve():
        return  # already inside the venv -- nothing to do.
    venv_interp = _venv_interpreter()
    if venv_interp is None:
        return  # no venv installed; run under whatever interpreter we have.
    env = os.environ.copy()
    env[_VENV_RELAUNCH_ENV] = "1"
    try:
        os.execv(
            str(venv_interp),
            [str(venv_interp), str(Path(__file__).resolve()), *sys.argv[1:]],
        )
        # On Windows os.execv returns (it spawned a child).  The child is
        # now the real app; this parent must not also run it, or we get a
        # duplicate tray.  Exit hard.
        os._exit(0)
    except OSError:
        # Re-exec failed (permissions, antivirus, ...).  Fall through and
        # run under the current interpreter -- better than nothing.
        pass


def _ensure_stdio_streams() -> None:
    """Replace ``None`` std streams with ``os.devnull`` handles.

    ``pythonw.exe`` (the silent Windows launcher that the ``.pyw``
    extension is registered to) starts the interpreter with
    ``sys.stdout`` and ``sys.stderr`` set to ``None`` because there
    is no console attached.  Any third-party code that probes
    ``sys.stdout.isatty()`` -- Uvicorn's ``DefaultFormatter`` is the
    one that surfaced this here, but the live level meter in
    ``src/audio/capture.py`` and any ``print`` call would crash the
    same way -- raises ``AttributeError`` and dies.

    Pointing both streams at ``os.devnull`` gives the rest of the app
    a file-like object that returns ``False`` from ``isatty()`` and
    silently discards writes, which is exactly the behaviour we want
    when the user explicitly launched us with no console.  The
    RotatingFileHandler installed by ``src.utils.logging.setup_logging``
    is unaffected because it writes to a file on disk, not to stdout.
    """
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            try:
                setattr(sys, stream_name, open(os.devnull, "w", encoding="utf-8"))
            except OSError:
                # If even devnull is unavailable (extremely unlikely
                # on Windows), fall back to a black-hole object so
                # ``isatty()`` and ``write()`` do not crash.
                class _NullStream:
                    encoding = "utf-8"
                    errors = "replace"
                    def isatty(self) -> bool: return False
                    def write(self, _data) -> int: return 0
                    def flush(self) -> None: pass
                    def close(self) -> None: pass
                setattr(sys, stream_name, _NullStream())


def _write_launch_error() -> None:
    """Persist an import/launch crash that happens before app logging.

    Under ``pythonw.exe`` stderr is devnull, so an import error in the
    freshly pulled code would otherwise leave no trace and look like
    "the app silently did not start".
    """
    import time
    import traceback
    from pathlib import Path

    if sys.platform == "darwin":
        path = (
            Path.home()
            / "Library"
            / "Logs"
            / "speechrecognition"
            / "launch_error.log"
        )
    else:
        base = (
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_DATA_HOME")
            or str(Path.home() / ".local" / "share")
        )
        path = Path(base) / "speechrecognition" / "logs" / "launch_error.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                "\n=== launch error %s ===\n"
                % time.strftime("%Y-%m-%d %H:%M:%S")
            )
            fh.write(traceback.format_exc())
            fh.flush()
    except Exception:
        pass


def main() -> int:
    """Entry point. Returns 0 on success, non-zero on failure.

    All arguments are forwarded to run.py (minus --background, which
    is meaningless in-process). We always add --in-process so the
    launcher skips the synchronous autoupdate step; the actual check
    runs on a daemon thread spawned by Application.run() after the
    tray icon is up.
    """
    _ensure_venv_interpreter()
    sys.path.insert(0, str(PROJECT_ROOT))
    argv = [a for a in sys.argv[1:] if a != "--background"]
    try:
        from run import main as run_main

        # Signal run.py that we are already a GUI (pythonw) process via the
        # .pyw launcher, so its console->pythonw re-exec safety net does NOT
        # fire.  On Windows os.execv spawns a NEW child instead of replacing
        # the process, so re-execing here would spawn a second full app
        # instance (duplicate tray).  launch.pyw is always run by pythonw,
        # so no re-exec is needed.
        os.environ["SRS_LAUNCHED_VIA_PYW"] = "1"
        run_main(["--in-process", *argv])
        return 0
    except SystemExit:
        raise
    except BaseException:
        _write_launch_error()
        raise


if __name__ == "__main__":
    _ensure_stdio_streams()
    raise SystemExit(main())