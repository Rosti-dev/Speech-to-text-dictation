"""Cross-platform launcher for VoxNote."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
BACKGROUND_CHILD_ENV = "SRS_BACKGROUND_CHILD"

# Redirect HF/torch caches to the fixed project models/ folder before any
# model-related import.  ``run.py`` is the common entry point for the
# desktop app AND the standalone ``--api`` server, so the env vars must be
# set here (not just in src/main.py) or the API path would download weights
# to ~/.cache on the system drive.  Imported before src.config / src.models.
from src.model_cache import configure_model_cache  # noqa: E402

configure_model_cache()

from src.autoupdate import check_and_update
from src.config import load_config
from src.user_prefs import (
    UserPrefs,
    load_user_prefs,
    save_user_prefs,
    update_pref,
)


# Windows-native-crash guard. The actual version bounds live in
# ``src.utils.native_deps`` so the lazy-load path inside
# ``src.models.service`` can reuse the same check without importing
# this script.  See that module for the rationale and references.
# (Legacy constants removed — the pyarrow upper bound was based on a
#  misidentified MSVC runtime issue that was fixed in pyarrow 19.0.0.
#  See native_deps.py docstring for the full history.)
_MIN_OK_PYARROW = (21, 0, 0)


def _check_native_dependencies() -> bool:
    """Detect the pyarrow / arrow.dll crash class before it can hit.

    Thin wrapper around :func:`src.utils.native_deps.check_native_dependencies`
    that uses the ``run`` logger instead of the standalone ``native_deps``
    logger so the existing ``run.*`` records keep their expected name
    in the user's ``speechrecognition.log``.  Kept here (rather than
    letting callers import the new module directly) so the existing
    public surface of ``run.py`` is unchanged and the test module
    ``tests/test_native_deps.py`` continues to patch ``run._check_native_dependencies``
    without needing an import path update.

    See ``src/utils/native_deps.py`` for the rationale and the
    references that prove this guard is needed; this wrapper just
    adapts the message semantics for ``run.py``.
    """
    from src.utils.native_deps import check_native_dependencies

    ok, _ = check_native_dependencies(
        emit_to_stderr=True,
        logger_to_use=logging.getLogger("run"),
    )
    return ok


def _warn_cpu_torch_on_gpu_host() -> bool:
    """Detect CPU-only torch on a GPU-equipped host and warn loudly.

    The app still works on CPU -- just slowly, and (per the Parakeet
    TDT observations logged on this repo's bug history) some NeMo
    inference paths crash more often on CPU.  We do NOT block startup
    on this condition (a CPU install on a GPU host is at worst a
    speed regression, not a correctness bug for the api_endpoint
    client flow); we only print the remediation block to stderr and
    to the log so the user can opt to fix it.

    Returns ``True`` if the environment is OK or no remediation is
    applicable (e.g. no torch installed, no NVIDIA GPU detected);
    ``False`` if CPU torch + GPU was detected (remediation printed).
    The bool exists for symmetry with :func:`_check_native_dependencies`
    and so a future caller can decide to block on it.
    """
    from src.utils.native_deps import check_torch_cuda_compatible

    ok, _ = check_torch_cuda_compatible(
        emit_to_stderr=True,
        logger_to_use=logging.getLogger("run"),
    )
    return ok


def _offer_cuda_install() -> str:
    """Prompt the user to install the CUDA torch wheel and restart.

    Detects the bad-combo of CPU-only torch + NVIDIA GPU and asks
    the user (via a modal tkinter dialog) whether to install the
    CUDA wheel automatically. On yes, runs ``pip install`` in a
    background thread, then relaunches the app and exits the
    current process so the new torch wheel takes effect.

    Returns the action the user took: ``"install"``, ``"moonshine"``
    (switch the active model), ``"skipped"`` (don't ask again), or
    ``"none"`` (no prompt was needed or offered).

    Side effects: writes the install-state marker, may spawn a
    subprocess to relaunch, and may call ``os._exit`` to terminate
    the current process after a successful install + relaunch.

    The install subprocess AND the relaunch subprocess are both
    spawned with the Windows ``CREATE_NO_WINDOW`` flag so no
    transient console window ever appears (the user explicitly
    asked that the app never flash a terminal).
    """
    from src.utils.native_deps import (
        CUDA_INSTALL_STATE_SKIPPED,
        install_cuda_torch,
        should_offer_cuda_install,
        write_cuda_install_state,
    )

    if not should_offer_cuda_install():
        return "none"

    # Build a modal dialog with three options. We have to use
    # tkinter directly (not the Application's dialog machinery,
    # which is not yet constructed at this point in the startup
    # sequence).
    import tkinter as _tk
    from tkinter import ttk  # noqa: F401  -- used by the dialog below

    user_choice = {"value": "moonshine"}  # default if the dialog is killed

    try:
        root = _tk.Tk()
    except Exception:
        # No display available (e.g. running under --api on a server
        # with no console). Fall back to "moonshine" so the app still
        # works for that case.
        logging.getLogger("run").warning(
            "Could not open CUDA install dialog (no display). "
            "Falling back to Moonshine."
        )
        return "moonshine"

    root.title("VoxNote")
    root.attributes("-topmost", True)
    root.resizable(True, False)

    frame = ttk.Frame(root, padding=20)
    frame.pack(fill=_tk.BOTH, expand=True)

    ttk.Label(
        frame,
        text=(
            "Parakeet TDT needs a CUDA-enabled PyTorch build, but this\n"
            "machine has the CPU-only wheel installed (and an NVIDIA GPU)."
        ),
        font=("", 11, "bold"),
    ).pack(anchor=_tk.W)
    ttk.Label(
        frame,
        text=(
            "VoxNote can install the correct wheel for\n"
            "you (~800 MB, takes a few minutes) and then restart itself.\n"
            "After restart, Parakeet will load on your RTX 2070 SUPER."
        ),
        wraplength=480,
        justify=_tk.LEFT,
    ).pack(anchor=_tk.W, pady=(8, 12))

    btn_row = ttk.Frame(frame)
    btn_row.pack(anchor=_tk.E)

    def _choose(value: str) -> None:
        user_choice["value"] = value
        root.destroy()

    ttk.Button(
        btn_row, text="Install CUDA torch now", width=22,
        command=lambda: _choose("install"),
    ).pack(side=_tk.LEFT, padx=4)
    ttk.Button(
        btn_row, text="Switch to Moonshine", width=22,
        command=lambda: _choose("moonshine"),
    ).pack(side=_tk.LEFT, padx=4)
    ttk.Button(
        btn_row, text="Don't ask again", width=18,
        command=lambda: _choose("skipped"),
    ).pack(side=_tk.LEFT, padx=4)

    try:
        root.mainloop()
    except Exception:
        pass
    try:
        root.destroy()
    except Exception:
        pass

    choice = user_choice["value"]
    if choice == "install":
        return _run_cuda_install_and_relaunch()
    elif choice == "skipped":
        write_cuda_install_state(CUDA_INSTALL_STATE_SKIPPED)
        logging.getLogger("run").info(
            "User opted out of CUDA install. Will not ask again. "
            "Parakeet is unavailable until CUDA torch is installed."
        )
        return "skipped"
    else:
        # "moonshine"
        _switch_to_moonshine()
        return "moonshine"


def _run_cuda_install_and_relaunch() -> str:
    """Run the pip install with a progress dialog, then relaunch.

    Split out from ``_offer_cuda_install`` so the test suite can
    exercise the install step and the relaunch step independently.
    The relaunch uses ``CREATE_NO_WINDOW`` (Windows) so no
    transient console appears.

    Returns the action the user effectively took: ``"install"``
    if the install + relaunch succeeded, ``"moonshine"`` if the
    install failed and we fell back to the Moonshine model.

    This function may call ``os._exit(0)`` on a successful
    install+relaunch, which will not return.
    """
    import tkinter as _tk
    from tkinter import ttk
    from src.utils.native_deps import install_cuda_torch

    logger = logging.getLogger("run")
    logger.info("User accepted CUDA torch install. Running pip install cu124...")

    # Show a progress dialog so the user knows the install is
    # running.  Use a non-modal Toplevel so the underlying tk
    # root loop still runs.  We update the label from a thread-safe
    # queue so the user sees live status.
    status_queue: "queue.Queue[str]" = queue.Queue()
    progress: dict = {"root": None, "label": None, "done": False, "result": None}

    def _show_progress() -> None:
        try:
            win = _tk.Toplevel()
            win.title("Installing CUDA torch...")
            win.attributes("-topmost", True)
            win.resizable(True, False)
            progress["root"] = win
            frm = ttk.Frame(win, padding=20)
            frm.pack(fill=_tk.BOTH, expand=True)
            ttk.Label(
                frm,
                text="Installing PyTorch with CUDA support (~800 MB).",
                font=("", 11, "bold"),
            ).pack(anchor=_tk.W)
            lbl = ttk.Label(
                frm,
                text="Starting pip install...",
                wraplength=520,
                justify=_tk.LEFT,
            )
            lbl.pack(anchor=_tk.W, pady=(8, 0))
            progress["label"] = lbl
            ttk.Button(frm, text="Hide", command=win.withdraw).pack(anchor=_tk.E, pady=(12, 0))
            # Pump the status queue while the install runs.
            def _pump() -> None:
                if progress["done"]:
                    return
                try:
                    while True:
                        msg = status_queue.get_nowait()
                        if progress["label"] is not None:
                            progress["label"].config(text=msg[:200])
                except queue.Empty:
                    pass
                try:
                    win.after(200, _pump)
                except Exception:
                    pass
            win.after(200, _pump)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not open install progress dialog: %s", exc)

    def _install_worker() -> None:
        try:
            _show_progress()
        except Exception:
            pass
        # The actual install.  ``install_cuda_torch`` runs the pip
        # subprocess with ``CREATE_NO_WINDOW`` on Windows so the
        # user never sees a flash of cmd.exe.
        ok, summary = install_cuda_torch(
            cu_tag="cu124",
            logger_to_use=logger,
            status_callback=status_queue.put,
        )
        progress["result"] = (ok, summary)
        progress["done"] = True
        # Close the progress dialog
        try:
            if progress["root"] is not None:
                progress["root"].after(0, progress["root"].destroy)
        except Exception:
            pass

    # Import queue here (it is stdlib but we keep imports close to
    # use sites in this long module).
    import queue

    worker = threading.Thread(target=_install_worker, daemon=True, name="cuda-install")
    worker.start()

    # Pump the tk main loop while the worker runs so the progress
    # dialog can update.  We use a small Tk root just for this
    # purpose so the dialog and the mainloop share an event loop.
    pump_root = _tk.Tk()
    pump_root.withdraw()

    def _pump_until_done() -> None:
        if progress["done"]:
            try:
                pump_root.quit()
            except Exception:
                pass
            return
        try:
            pump_root.after(100, _pump_until_done)
        except Exception:
            pass

    pump_root.after(100, _pump_until_done)
    try:
        pump_root.mainloop()
    except Exception:
        pass
    try:
        pump_root.destroy()
    except Exception:
        pass

    worker.join(timeout=5)

    if not progress["result"]:
        logger.error("CUDA torch install did not complete in time. Falling back to Moonshine.")
        _switch_to_moonshine()
        return "moonshine"

    ok, summary = progress["result"]
    if not ok:
        logger.error(
            "CUDA torch install failed: %s. Falling back to Moonshine.", summary
        )
        _show_install_failure_dialog(summary)
        _switch_to_moonshine()
        return "moonshine"

    logger.info("CUDA torch installed successfully. Relaunching app silently...")
    _relaunch_after_install()
    # _relaunch_after_install calls os._exit(0) on success.
    return "install"


def _show_install_failure_dialog(summary: str) -> None:
    """Pop a modal dialog explaining that the pip install failed.

    The user can then decide what to do (retry, switch to Moonshine,
    or just close the dialog). We always fall back to Moonshine after
    showing this, so the dialog is informational, not a decision point.
    """
    try:
        import tkinter as _tk
        from tkinter import ttk
        root = _tk.Tk()
        root.title("CUDA install failed")
        root.attributes("-topmost", True)
        root.resizable(True, True)
        frm = ttk.Frame(root, padding=20)
        frm.pack(fill=_tk.BOTH, expand=True)
        ttk.Label(
            frm,
            text="Could not install CUDA torch automatically.",
            font=("", 11, "bold"),
        ).pack(anchor=_tk.W)
        ttk.Label(
            frm,
            text=(
                "VoxNote will start with Moonshine instead.\n"
                "You can install the CUDA wheel later by running, from a\n"
                "terminal in the project folder:\n\n"
                "  python -m pip install --force-reinstall torch torchaudio \\\n"
                "      --index-url https://download.pytorch.org/whl/cu124\n\n"
                "Then restart the app and Parakeet will work.\n\n"
                "Details:\n"
            ),
            justify=_tk.LEFT,
        ).pack(anchor=_tk.W, pady=(8, 8))
        txt = _tk.Text(frm, width=80, height=12, wrap=_tk.WORD)
        txt.insert("1.0", summary)
        txt.config(state=_tk.DISABLED)
        txt.pack(fill=_tk.BOTH, expand=True)
        ttk.Button(frm, text="OK", command=root.destroy).pack(anchor=_tk.E, pady=(12, 0))
        root.mainloop()
    except Exception:
        pass


def _relaunch_after_install() -> None:
    """Spawn a fresh VoxNote process and exit.

    The relaunch uses ``CREATE_NO_WINDOW`` (Windows) so no transient
    console appears, AND uses the same pythonw.exe that the current
    process is running under, so the new process also has no
    console attached. On non-Windows we fall back to the current
    sys.executable.

    The new process gets the same command line the current process
    had (minus --in-process and --background) so the relaunch
    inherits everything else: debug mode, API host, etc.
    """
    import subprocess

    # Pick a silent Python.  On Windows, prefer the pythonw.exe
    # next to the current executable if it exists.  The user's
    # .lnk shortcut and the new pythonw.exe both have no console
    # attached, so the relaunch is also silent.
    if sys.platform == "win32":
        exe = Path(sys.executable).resolve()
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists() and candidate != exe:
            # Only switch to pythonw when it is a DIFFERENT file than the
            # one we are already running (i.e. we are under python.exe and
            # there is a sibling pythonw.exe in the SAME directory).  This
            # avoids the old bug where with_name() resolved to the *system*
            # Python's pythonw.exe (a different directory), spawning a
            # second run.py under system Python that broke parakeet.
            target_exe = str(candidate)
        else:
            # Already running under pythonw, or no sibling pythonw in our
            # own directory; reuse the exact interpreter we are running
            # under so the relaunch stays inside the venv.
            target_exe = str(exe)
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        target_exe = sys.executable
        creationflags = 0

    # Build the argv: target launcher script + the user's args
    # (minus the internal --in-process / --background flags).
    filtered_args = [a for a in sys.argv[1:] if a not in {"--in-process", "--background"}]
    cmd = [target_exe, str(Path(__file__).resolve())] + filtered_args

    logging.getLogger("run").info("Relaunching: %s", cmd)

    try:
        subprocess.Popen(
            cmd,
            creationflags=creationflags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(PROJECT_ROOT),
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("run").error(
            "Failed to relaunch after CUDA install: %s. "
            "Please restart the app manually.", exc,
        )
        return  # do not os._exit so the user gets a chance to see the error

    # Give the new process a moment to acquire .run.lock before
    # we exit.  Without this sleep the new process can race with
    # the old one over the lock and fail to start.
    import time as _time
    _time.sleep(0.5)

    # Exit the current process so the new one can take the
    # .run.lock. ``os._exit`` bypasses any registered atexit
    # handlers so we don't double-unlock.
    os._exit(0)


def _switch_to_moonshine() -> None:
    """Persist Moonshine as the active model so the next startup uses it.

    Writes ``.selected_model`` in the project root (the same file the
    Application reads via ``_load_persisted`` in main.py). Also tries
    to update ``user_prefs.json`` if one exists, so a user who picks
    Moonshine keeps the preference across sessions.
    """
    import json as _json

    # 1. .selected_model (the file _load_persisted reads first)
    try:
        (PROJECT_ROOT / ".selected_model").write_text(
            "moonshine", encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("run").warning(
            "Could not write .selected_model: %s", exc
        )

    # 2. user_prefs.json (best-effort; only if the file exists so we
    # never create a stray empty prefs file)
    import os as _os
    if sys.platform == "win32":
        base = Path(_os.environ.get("APPDATA", str(Path.home())))
    else:
        base = Path(_os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    prefs_path = base / "speechrecognition" / "user_prefs.json"
    if prefs_path.exists():
        try:
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = _json.load(f)
            if isinstance(prefs, dict):
                session = prefs.get("session", {})
                if isinstance(session, dict):
                    session["active_model"] = "moonshine"
                    prefs["session"] = session
                    with open(
                        prefs_path, "w", encoding="utf-8"
                    ) as f:
                        _json.dump(prefs, f, indent=2)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("run").debug(
                "Could not update user_prefs.json: %s", exc
            )

    logging.getLogger("run").info(
        "Switched active model to moonshine. Parakeet is unavailable on this "
        "machine until CUDA torch is installed."
    )


RUN_LOCK_PATH = PROJECT_ROOT / ".run.lock"
# A separate advisory PID file that records the launcher process's PID.
# The lock file itself must stay exactly one byte (the byte that
# msvcrt.locking() / fcntl.flock() lock) so the OS-level locking
# primitives keep working unchanged. The PID file lets a future launch
# detect a stale .run.lock whose holder has crashed without releasing
# the lock.
RUN_LOCK_PID_PATH = PROJECT_ROOT / ".run.pid"
_RUN_LOCK_HANDLE = None


def _gui_python(gui: bool = False) -> Path:
    # Always respawn the SAME interpreter that is currently running.  A
    # previous implementation did ``sys.executable.with_name("pythonw.exe")``
    # which, under some venv layouts / the Windows Python launcher, resolved
    # to the *system* Python (e.g. ...\Python312\pythonw.exe) instead of the
    # venv interpreter.  That spawned a second run.py under system Python --
    # with the broken numpy 2.5 / no-CUDA torch -- which fought the venv
    # instance over the model and tray, and kept failing parakeet.  Using
    # sys.executable verbatim keeps us in the venv; when launched via the
    # .lnk (pythonw.exe) it is already consoleless, so no window flashes.
    exe = Path(sys.executable).resolve()
    if os.name == "nt" and gui and exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return exe

def _background_log_files():
    logs_dir = PROJECT_ROOT / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stdout = open(logs_dir / "run.stdout.log", "a", encoding="utf-8")
    stderr = open(logs_dir / "run.stderr.log", "a", encoding="utf-8")
    return stdout, stderr


def _runner_candidates():
    """Return live SRS processes, excluding this process and its ancestors.

    The old app may be running under ``launch.pyw`` (the normal shortcut),
    whose command line does not contain ``run.py``. Matching only
    ``run.py`` made an update handoff invisible when ``.run.pid`` was
    being released, so the new instance could start and then immediately
    quit on the still-held single-instance mutex.
    """
    try:
        import psutil
    except ImportError:
        return []

    root = str(PROJECT_ROOT).lower()
    my_pid = os.getpid()
    ancestors: set[int] = set()
    try:
        ancestors = {p.pid for p in psutil.Process(my_pid).parents()}
    except Exception:
        ancestors = set()

    candidates = []
    for proc in psutil.process_iter(["pid", "cmdline", "cwd", "status"]):
        info = proc.info or {}
        try:
            pid = info.get("pid")
            if not pid or pid == my_pid or pid in ancestors:
                continue
            cmdline = " ".join(info.get("cmdline") or []).lower()
            if "--background" in cmdline:
                continue
            if "run.py" not in cmdline and "launch.pyw" not in cmdline:
                continue
            cwd = (info.get("cwd") or "").lower()
            if root not in cwd and root not in cmdline:
                continue
            if not proc.is_running():
                continue
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
            candidates.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            continue
    return candidates


def _existing_runner_process():
    """Return the first live SRS process, or None."""
    candidates = _runner_candidates()
    return candidates[0] if candidates else None


def _pid_belongs_to_this_app(pid: int) -> bool:
    """Return True only if ``pid`` is a live Python process running this app.

    Windows (and POSIX after wraparound) reuse PIDs. Checking only
    ``pid_exists(pid)`` lets an unrelated process that inherited the
    dead launcher's PID keep a stale ``.run.lock`` looking "held"
    forever -- e.g. ``parsecd.exe`` grabbed PID 15116 and every launch
    printed "already running". Verify the candidate's image name and
    command line / working directory against this project.
    """
    try:
        import psutil
    except ImportError:
        # Without psutil we can't inspect the process; stay conservative
        # and treat the PID as a real holder rather than stomping a lock.
        return True

    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        try:
            name = (proc.name() or "").lower()
        except psutil.AccessDenied:
            return True
        if not name.startswith(("python", "py.exe", "pyw.exe")):
            return False
        try:
            cmdline = " ".join(proc.cmdline() or []).lower()
            cwd = (proc.cwd() or "").lower()
        except psutil.AccessDenied:
            # A Python process we can't inspect -> assume it could be ours.
            return True
        root = str(PROJECT_ROOT).lower()
        if root and (root in cmdline or root in cwd):
            return True
        if "run.py" in cmdline or "launch.pyw" in cmdline:
            return True
        return False
    except (psutil.NoSuchProcess,):
        return False
    except psutil.AccessDenied:
        return True
    except Exception:
        return True


def _lock_pid_alive() -> bool:
    """Return True if the process holding ``.run.lock`` is still alive.

    The launcher writes its PID to ``.run.pid`` (a sibling file).
    ``.run.lock`` itself stays exactly one byte so the OS-level
    locking primitives (``msvcrt.locking``, ``fcntl.flock``) keep
    working.

    If the lock file exists but the PID file is missing, or the PID
    file references a dead process, or the PID was recycled by an
    unrelated program, the lock is stale and must be recovered.
    """
    if not RUN_LOCK_PATH.exists():
        return False
    if not RUN_LOCK_PID_PATH.exists():
        # Legacy lock without PID file. The previous launch either
        # crashed before writing the PID, or was started by an older
        # version that didn't maintain .run.pid. Defer to the psutil
        # project-process scan: if we find a live run.py process, the
        # lock is genuinely held. If we don't, it's stale and the
        # caller will recover by deleting .run.lock.
        return _existing_runner_process() is not None

    try:
        pid_text = RUN_LOCK_PID_PATH.read_text(encoding="ascii").strip()
        pid = int(pid_text)
    except (OSError, ValueError):
        # Couldn't read or parse. Defer to psutil scan.
        return True

    if pid == os.getpid():
        # We are the holder -- but this branch shouldn't be reachable
        # because the launcher releases the lock in a finally block.
        return True

    return _pid_belongs_to_this_app(pid)


def _recover_stale_lock() -> None:
    """If ``.run.lock`` is on disk but its holder PID is dead, delete it.

    Without this, a hard crash (e.g. a torch DLL initialization failure
    that takes down the whole process before ``finally: _release_run_lock()``
    runs) leaves the lock behind, and the next launch refuses to start.
    """
    if not RUN_LOCK_PATH.exists():
        return
    if _lock_pid_alive():
        return
    try:
        RUN_LOCK_PATH.unlink()
    except OSError:
        return
    try:
        RUN_LOCK_PID_PATH.unlink()
    except OSError:
        pass
    # Best-effort log; the launcher logger isn't set up yet so we
    # print to stderr which the user's terminal / log captures.
    print(
        f"Removed stale {RUN_LOCK_PATH} "
        "(previous launch's process is no longer running).",
        file=sys.stderr,
    )


def _kill_existing_runner(reason: str = "replaced by new launch") -> bool:
    """Terminate every live SRS instance except this process.

    The PID file is preferred, but during an update handoff the old
    process may already have removed it while still holding the
    single-instance mutex. The ``launch.pyw`` scan closes that window.
    Killing *all* matching processes (launcher + interpreter child)
    guarantees the mutex is released.
    """
    try:
        import psutil
    except ImportError:
        psutil = None

    root = str(PROJECT_ROOT).lower()
    candidates = _runner_candidates()
    pids: set[int] = set()
    for proc in candidates:
        try:
            pids.add(int(proc.pid))
        except Exception:
            continue

    if RUN_LOCK_PID_PATH.exists():
        try:
            holder_pid = int(
                RUN_LOCK_PID_PATH.read_text(encoding="ascii").strip()
            )
        except (OSError, ValueError):
            holder_pid = None
        if holder_pid and holder_pid not in pids and psutil is not None:
            # Never taskkill a reused PID blindly. Only accept it when the
            # command line/cwd still looks like this app.
            try:
                proc = psutil.Process(holder_pid)
                cmdline = " ".join(proc.cmdline()).lower()
                cwd = (proc.cwd() or "").lower()
                if (
                    root in cmdline
                    or root in cwd
                    or "launch.pyw" in cmdline
                    or "run.py" in cmdline
                ):
                    pids.add(holder_pid)
            except Exception:
                pass

    ancestors: set[int] = set()
    if psutil is not None:
        try:
            ancestors = {
                p.pid for p in psutil.Process(os.getpid()).parents()
            }
        except Exception:
            ancestors = set()
    pids.discard(os.getpid())
    pids -= ancestors
    if not pids:
        return False

    logging.getLogger("run").info(
        "Killing existing SRS process(es) %s (%s)",
        sorted(pids),
        reason,
    )

    killed = False
    if os.name == "nt":
        for pid in sorted(pids):
            try:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    capture_output=True,
                    check=False,
                    creationflags=getattr(
                        subprocess, "CREATE_NO_WINDOW", 0
                    ),
                )
                killed = True
            except Exception:
                continue
    else:
        for pid in sorted(pids):
            try:
                if psutil is not None:
                    proc = psutil.Process(pid)
                    proc.terminate()
                    try:
                        proc.wait(timeout=5.0)
                    except psutil.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3.0)
                else:
                    os.kill(pid, 15)
                killed = True
            except Exception:
                continue

    # Always remove the lock files so the new launch acquires them
    # cleanly. _release_run_lock only runs from inside the holder, so a
    # replacement has to clean up after the old one itself.
    for path in (RUN_LOCK_PATH, RUN_LOCK_PID_PATH):
        try:
            path.unlink()
        except (OSError, FileNotFoundError):
            pass

    # Give Windows a moment to release the named mutex/file locks.
    if killed:
        time.sleep(0.25)

    return killed


def _acquire_run_lock() -> bool:
    global _RUN_LOCK_HANDLE
    if _RUN_LOCK_HANDLE is not None:
        return True

    handle = None
    try:
        # Use r+b (not a+b): append mode ignores seek() and appends the
        # byte written below, leaving a stale NUL byte in front and a
        # 2-byte lock file. The lock primitive only locks byte 0.
        if RUN_LOCK_PATH.exists():
            handle = RUN_LOCK_PATH.open("r+b")
        else:
            handle = RUN_LOCK_PATH.open("w+b")
        handle.seek(0)
        handle.truncate(0)
        handle.write(b"x")
        handle.flush()
        handle.seek(0)

        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if handle is not None:
            handle.close()
        return False

    _RUN_LOCK_HANDLE = handle

    # Best-effort write of the PID so a future launch can detect a
    # stale lock after the holder crashes without releasing it. The
    # PID file is advisory only; if the write fails (permissions,
    # disk full), the lock is still valid.
    try:
        RUN_LOCK_PID_PATH.write_text(
            str(os.getpid()), encoding="ascii"
        )
    except OSError:
        pass

    return True


def _release_run_lock() -> None:
    global _RUN_LOCK_HANDLE
    if _RUN_LOCK_HANDLE is None:
        return

    handle = _RUN_LOCK_HANDLE
    _RUN_LOCK_HANDLE = None
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()

    # Best-effort: remove the PID file so a future stale-lock scan
    # can't accidentally compare against our now-dead PID.
    try:
        RUN_LOCK_PID_PATH.unlink()
    except OSError:
        pass


def _handoff_holder_pid():
    """PID of the previous process we are waiting for, if known."""
    raw = os.environ.get("SRS_RESTART_PARENT_PID", "").strip()
    if raw.isdigit():
        return int(raw)
    try:
        return int(RUN_LOCK_PID_PATH.read_text(encoding="ascii").strip())
    except Exception:
        return None


def _wait_for_handoff_lock(timeout: float = 60.0) -> None:
    """Wait for the previous process to release .run.lock after an update.

    ``_restart_to_apply_update`` spawns the successor before the old
    process shuts down. Without this wait the successor runs
    ``_fail_if_already_running`` while the parent still holds the lock and
    exits immediately, which made the tray action only close the app on
    many machines (classic startup race). Only active for the restart
    child (``SRS_RESTART_HANDOFF=1``); normal launches fail immediately as
    before.

    Uses the parent PID passed by the restart spawn (and `.run.pid` as a
    fallback) instead of ``_existing_runner_process``, because that helper
    deliberately excludes our own ancestors: if `.run.pid` was missing,
    the old wait thought the lock was free while the parent still held it.
    """
    if os.environ.get("SRS_RESTART_HANDOFF") != "1":
        return
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        pid = _handoff_holder_pid()
        if pid is not None:
            if not _pid_belongs_to_this_app(pid):
                return
        elif not _lock_pid_alive():
            return
        time.sleep(0.2)


def _fail_if_already_running() -> bool:
    # Source of truth: the .run.lock + .run.pid files. If .run.pid
    # exists and references a live process, another instance is
    # genuinely running. The PID file is updated atomically by
    # _acquire_run_lock() so a stale PID never survives a successful
    # launch.
    #
    # We deliberately do NOT use psutil.process_iter as the primary
    # detection mechanism. On Windows, ``EnumProcesses`` can surface
    # crashed-but-not-yet-reaped processes that ``OpenProcess`` then
    # reports as "still running" for a brief window. That race
    # produced false "already running" errors that blocked relaunches
    # after a hard crash. The PID file is authoritative -- if it
    # exists, the launcher wrote it; if the PID it references is
    # alive, the holder is genuinely our process.
    if _lock_pid_alive():
        try:
            pid_text = RUN_LOCK_PID_PATH.read_text(
                encoding="ascii"
            ).strip()
            pid_hint = f" (PID {pid_text})"
        except Exception:
            pid_hint = ""
        print(
            "VoxNote is already running"
            f"{pid_hint}. Close it before launching again.",
            file=sys.stderr,
        )
        print(
            "If the process is hung, close it manually before retrying. "
            "Only remove .run.lock after confirming no VoxNote process is active.",
            file=sys.stderr,
        )
        return False

    # No live holder found. The lock file may be stale (its holder
    # crashed without releasing it) -- try to remove it before
    # declaring failure.
    _recover_stale_lock()

    if not _acquire_run_lock():
        print(
            "VoxNote could not acquire .run.lock. "
            "Another instance may still be running.",
            file=sys.stderr,
        )
        print(
            "No run.py process was found; if this lock is stale, "
            "delete .run.lock only after confirming no app process is active.",
            file=sys.stderr,
        )
        return False
    return True


def _should_hide_console(*, debug: bool, foreground: bool, api: bool) -> bool:
    """True when a normal tray launch may hide its own console window.

    ``--debug`` / ``--foreground`` mean the user explicitly wants a
    terminal; ``--api`` is a server process whose logs belong on the
    console. Everything else is the tray app, which never needs one.
    """
    return not (debug or foreground or api)


def _hide_own_console() -> bool:
    """Hide the console window created for this process, if it is ours.

    Returns True if a console was hidden/detached, False otherwise.

    When the app is started via the console interpreter (double-clicked
    ``run.py``, a ``python.exe`` shortcut, or a console-based boot
    entry), Windows creates a console window just for us. The tray app
    has no use for it, so we hide it instead of leaving a stray
    terminal on screen for the whole session.

    Safety: we only touch a console whose process list contains
    nothing but ourselves (``GetConsoleProcessList`` via ctypes, no
    third-party dependency). If the user launched us from their own
    terminal, the shell (cmd / PowerShell / Windows Terminal) is also
    attached, and we leave the console alone so their shell keeps
    working normally. Under ``pythonw.exe`` there is no console at
    all and this is a no-op. Never runs under pytest / CI so test
    output capture is unaffected.
    """
    if os.name != "nt":
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CI"):
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return False  # consoleless already (pythonw / detached)
        attached = (ctypes.c_uint * 8)()
        count = kernel32.GetConsoleProcessList(attached, 8)
        if count != 1:
            # Shared terminal (the user's shell is attached too, or
            # the query failed with 0) — not ours to hide.
            return False
        try:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        except Exception:
            pass
        try:
            kernel32.FreeConsole()
        except Exception:
            pass
        # The console handles are gone; point the streams at devnull
        # so later prints/log writes cannot raise on dead handles.
        for _name in ("stdout", "stderr"):
            try:
                setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
            except OSError:
                pass
        return True
    except Exception:
        return False


def _spawn_background(argv: list[str], *, api_mode: bool) -> None:
    env = os.environ.copy()
    env[BACKGROUND_CHILD_ENV] = "1"
    # Forward --ready-marker into the child env (if the caller passed
    # one) so the child can write the marker when the app is up.
    if "--ready-marker" in argv:
        try:
            idx = argv.index("--ready-marker")
            if idx + 1 < len(argv) and not argv[idx + 1].startswith("-"):
                env["SRS_READY_MARKER"] = argv[idx + 1]
        except (ValueError, IndexError):
            pass
    python = _gui_python(gui=(os.name == "nt" and not api_mode))
    command = [str(python), str(Path(__file__).resolve()), *argv]
    stdout, stderr = _background_log_files()

    kwargs = {
        "cwd": str(PROJECT_ROOT),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout,
        "stderr": stderr,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            # GUI child (pythonw) has no console anyway, but the flag
            # also covers the --api background child, which runs under
            # the console interpreter and must not flash a terminal.
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(command, **kwargs)
    finally:
        stdout.close()
        stderr.close()


def _is_loopback(host: str) -> bool:
    normalized = (host or "").strip().lower().strip("[]")
    return normalized in {"localhost", "::1"} or normalized.startswith("127.")


def _run_desktop() -> None:
    """Launch the desktop app.

    Imports torch / NeMo / etc. through ``from src.main import main``.
    If we're already running under ``pythonw.exe`` this is fine. If we
    were somehow launched under ``python.exe`` (which can segfault
    importing torch on some Windows configurations), re-exec ourselves
    under ``pythonw.exe`` so the heavy imports land in a process that
    reliably loads the Visual C++ runtime DLLs.
    """
    # Re-exec into pythonw.exe when running on Windows + console Python.
    # This is the safety net for users who double-click a shortcut that
    # points at python.exe, or who run "py -3.12 run.py" directly from a
    # console and would otherwise get no tray / segfault on torch import.
    #
    # We only re-exec when we actually HAVE a console (sys.stdout is not
    # None).  When launched via pythonw.exe (including through a redirect
    # venv whose sys.executable reports "...\python.exe" but is really a
    # GUI process), sys.stdout is None -- re-execing there just spawns a
    # SECOND full app instance (two tray icons, the child often hosted
    # under the system Python), which is the duplicate-tray glitch.  So
    # the stdout check is what prevents the double-spawn in the normal
    # shortcut case.  The SRS_RELAUNCHED_FOR_GUI env guard is a backstop
    # so the re-execed child never re-execs again.
    if (
        os.name == "nt"
        and sys.executable.lower().endswith("python.exe")
        and sys.stdout is not None
        and os.environ.get("SRS_LAUNCHED_VIA_PYW") != "1"
        and os.environ.get("SRS_RELAUNCHED_FOR_GUI") != "1"
        and os.environ.get(BACKGROUND_CHILD_ENV) != "1"
        and not _args_have("--api")
    ):
        # Prefer the project venv's pythonw.exe.  The sibling pythonw.exe
        # of a *system* interpreter would re-launch us under the system
        # Python, whose numpy 2.5 breaks numba -> librosa -> NeMo's
        # AudioToMelSpectrogramPreprocessor, so parakeet can never load.
        # The venv is the only environment with the pinned working stack.
        venv_pythonw = PROJECT_ROOT / "venv" / "Scripts" / "pythonw.exe"
        pythonw = (
            venv_pythonw
            if venv_pythonw.exists()
            else Path(sys.executable).with_name("pythonw.exe")
        )
        if pythonw.exists():
            env = os.environ.copy()
            env["SRS_RELAUNCHED_FOR_GUI"] = "1"
            try:
                os.execv(
                    str(pythonw),
                    [str(pythonw), str(Path(__file__).resolve()), *sys.argv[1:]],
                )
                # On Windows os.execv returns (it spawned a child).  The
                # child is now the real app; this parent must not also run
                # the desktop app, or we get a duplicate tray.  Exit hard.
                os._exit(0)
            except OSError:
                # If exec fails (e.g. permission), fall through and try
                # anyway -- we have nothing better to do.
                pass

    from src.main import main

    main()


def _args_have(flag: str) -> bool:
    return any(a == flag for a in sys.argv[1:])


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _should_prompt_autoupdate() -> bool:
    """Return True if the first-run autoupdate prompt should be shown.

    Default behavior (dev + CI friendly):

    - If the env var ``SRS_AUTO_UPDATE_PROMPT`` is set to "1", always prompt
      (useful for testing the prompt locally).
    - If ``SRS_AUTO_UPDATE_PROMPT`` is set to "0", never prompt.
    - Otherwise, prompt only if there is no display available, never --
      we never want to block a headless / CI run.
    """
    flag = os.environ.get("SRS_AUTO_UPDATE_PROMPT", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    if flag in {"0", "false", "no", "off"}:
        return False

    # CI / headless: never prompt.
    if os.environ.get("CI") or os.environ.get("PYTEST_CURRENT_TEST"):
        return False

    # Default: never block startup with a modal in headless environments.
    # End-user installs on a desktop will set SRS_AUTO_UPDATE_PROMPT=1
    # before their first run, or the prompt can be surfaced later from
    # the tray Settings submenu.
    return False


def _prompt_autoupdate_first_run(prefs: UserPrefs) -> UserPrefs:
    """Show a tkinter modal asking whether to enable autoupdate.

    Blocks until the user clicks Enable / Not now (or the 2-second hard
    timeout fires).  Always returns the prefs object with
    ``autoupdate_asked = True`` set so we never prompt again.
    """
    import tkinter as tk
    from tkinter import ttk

    result = {"enabled": False}

    root = tk.Tk()
    root.title("VoxNote")
    root.attributes("-topmost", True)
    try:
        root.lift()
        root.focus_force()
    except Exception:
        pass

    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)

    ttk.Label(
        frame,
        text="Enable automatic updates?",
        font=("", 12, "bold"),
    ).pack(anchor="w")

    ttk.Label(
        frame,
        text=(
            "VoxNote can check GitHub for new releases and\n"
            "pull them automatically when you launch the app. You can\n"
            "change this any time from the tray menu (Settings > Auto-update)."
        ),
        wraplength=420,
        justify="left",
    ).pack(anchor="w", pady=(8, 16))

    button_row = ttk.Frame(frame)
    button_row.pack(fill="x")

    def _choose(enabled: bool) -> None:
        result["enabled"] = enabled
        try:
            root.destroy()
        except Exception:
            pass

    # Default focus: "Not now" (safer; explicit opt-in required).
    not_now = ttk.Button(button_row, text="Not now", command=lambda: _choose(False))
    not_now.pack(side="right", padx=(8, 0))

    enable = ttk.Button(button_row, text="Enable", command=lambda: _choose(True))
    enable.pack(side="right")

    not_now.focus_set()
    root.bind("<Return>", lambda _e: _choose(False))
    root.bind("<Escape>", lambda _e: _choose(False))

    # Hard timeout so we never block startup for more than 2s.
    root.after(2000, root.destroy)

    try:
        root.mainloop()
    except Exception:
        # Headless / no display: tkinter raises on mainloop. Treat as
        # "Not now" so we never block startup.
        try:
            root.destroy()
        except Exception:
            pass

    prefs.autoupdate_enabled = bool(result["enabled"])
    prefs.autoupdate_asked = True
    prefs.autoupdate_asked_at = _now_iso()
    return prefs


def _run_autoupdate() -> None:
    """Check for updates, gated by user prefs and the first-run prompt."""
    log = logging.getLogger("run")

    try:
        prefs = load_user_prefs()
    except Exception:
        log.exception("Failed to load user prefs; skipping autoupdate")
        return

    # First-run prompt (dev-gated; never blocks headless / CI).
    if not prefs.autoupdate_asked and _should_prompt_autoupdate():
        try:
            prefs = _prompt_autoupdate_first_run(prefs)
            save_user_prefs(prefs)
        except Exception:
            log.exception("Autoupdate first-run prompt failed")
            # Don't block startup; treat as "Not now".
            prefs.autoupdate_asked = True
            save_user_prefs(prefs)

    enabled = bool(prefs.autoupdate_enabled)

    # One-time warning if config.yaml disagrees with user prefs.  After
    # this run, config.yaml::app.autoupdate is ignored at runtime.
    try:
        config = load_config()
        cfg_flag = bool(config.app.autoupdate)
        if cfg_flag != enabled:
            log.warning(
                "config.yaml::app.autoupdate=%s is ignored at runtime; "
                "user prefs autoupdate_enabled=%s is now the source of truth. "
                "Update via tray Settings > Auto-update.",
                cfg_flag,
                enabled,
            )
    except Exception:
        # config.yaml missing or unreadable is fine here.
        pass

    if not enabled:
        log.debug("Autoupdate disabled by user prefs, skipping.")
        return

    if not (PROJECT_ROOT / ".git").exists():
        log.info(
            "Installed build (no .git): automatic updates are managed by the "
            "installer; skipping."
        )
        return

    log.info("Autoupdate is enabled by user prefs, checking for updates...")

    # We don't want the gui dialog flow re-entering tkinter while we're
    # already inside the launcher. check_and_update is pure subprocess +
    # logging, so it's safe to call inline.
    result = check_and_update(True)

    # Normalize typed UpdateResult or a legacy bool mock.
    status = getattr(result, "status", None)
    if not isinstance(status, str):
        status = "updated" if result else "up_to_date"
    detail = getattr(result, "detail", "") or ""

    # Only failure statuses warn; updated / up_to_date / disabled are normal.
    if status in {
        "head_unknown",
        "fetch_failed",
        "pull_failed",
        "error",
    }:
        log.warning("Autoupdate failed (%s): %s", status, detail or "no details")

    # Always bump last_check_at; only bump last_update_at if the pull
    # actually succeeded.
    now_iso = _now_iso()
    if status == "updated":
        update_pref(autoupdate_last_check_at=now_iso,
                    autoupdate_last_update_at=now_iso)
    else:
        update_pref(autoupdate_last_check_at=now_iso)


def _run_api(host: str, port: int) -> None:
    if not _is_loopback(host) and not os.environ.get("API_KEY"):
        print(
            "API_KEY is required when binding the API server to a non-loopback host. "
            "Use --host 127.0.0.1 for local-only mode or set API_KEY first.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        import uvicorn
    except ImportError as exc:
        print(
            "API mode requires FastAPI/Uvicorn. Install with: "
            "pip install -r requirements-api.txt",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    # Standalone --api serves the combined app (public + admin routers) on a
    # single HTTPS port. NOTE: because both routers share this port, the
    # admin routes (/pair/start, /pair/session/*, /pair/devices,
    # /model/switch) rely on ApiServer's _is_admin_request gate (loopback or
    # API_KEY) instead of a separate loopback-only admin port. This deviation
    # is documented in the pairing v3 contract; the tray-hosted deployment
    # keeps admin on loopback HTTP.
    try:
        import inspect
        import ssl

        from src.host_identity import HostIdentityError, get_identity
    except ImportError as exc:
        print(
            "API mode requires the core 'cryptography' dependency. Install "
            "with: pip install -r requirements.txt",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    try:
        config_params = inspect.signature(uvicorn.Config).parameters
    except (TypeError, ValueError):
        config_params = {}
    if (
        "ssl_certfile" not in config_params
        or "ssl_keyfile" not in config_params
    ):
        print(
            "The installed uvicorn does not support ssl_certfile/ssl_keyfile; "
            "refusing to serve the API over plain HTTP.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        identity = get_identity()
    except HostIdentityError as exc:
        print(
            f"Host identity/TLS error: {exc}. Restore or reset the host "
            f"identity file before starting the HTTPS API.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    run_kwargs = {
        "host": host,
        "port": port,
        "log_level": "info",
        "access_log": False,
        "ssl_certfile": None,
        "ssl_keyfile": None,
    }
    if "ssl_version" in config_params:
        run_kwargs["ssl_version"] = ssl.PROTOCOL_TLS_SERVER
    with identity.materialize_ssl_files() as (certfile, keyfile):
        run_kwargs["ssl_certfile"] = certfile
        run_kwargs["ssl_keyfile"] = keyfile
        uvicorn.run("src.api_server:app", **run_kwargs)


def main(argv: list[str] | None = None) -> None:
    argv = list(argv or [])

    parser = argparse.ArgumentParser(description="Launch VoxNote")
    parser.add_argument(
        "--api",
        action="store_true",
        help="run the standalone HTTPS API instead of the desktop tray app",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTPS API bind host for --api mode (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9000,
        help="HTTPS API bind port for --api mode (default: 9000)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="run in the foreground with console output for troubleshooting",
    )
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="alias for --debug; run in the foreground instead of background mode",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="start in the background and return immediately",
    )
    parser.add_argument(
        "--in-process",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: launch.pyw runs in-process
                                 # and defers autoupdate onto a daemon
                                 # thread spawned by Application.run()
                                 # after the tray icon is up. Keeps the
                                 # fast-path launch fast: the user sees
                                 # the tray icon before ``git fetch`` /
                                 # ``git pull --ff-only`` runs.
    )
    parser.add_argument(
        "--ready-marker",
        default=None,
        help=argparse.SUPPRESS,  # internal: path the launcher writes once
                                 # the app is up; ``start.bat`` uses it for
                                 # launch-readiness polling so it can fail
                                 # fast if the app didn't come up cleanly.
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help=(
            "if another VoxNote instance is already "
            "running, terminate it and take over (kill the old PID and "
            "acquire .run.lock). Without this flag, a second launch "
            "exits with 'already running' so the user's existing tray "
            "app is never silently destroyed."
        ),
    )
    parser.add_argument(
        "--install-cuda",
        action="store_true",
        help=(
            "install the CUDA-enabled PyTorch wheel (cu124) into the "
            "current Python interpreter and exit. Use this once if the "
            "automatic prompt was dismissed and Parakeet is needed. "
            "After this completes, restart the app normally."
        ),
    )
    args = parser.parse_args(argv)

    foreground_requested = args.debug or args.foreground
    if args.background and foreground_requested:
        mode_flags = []
        if args.debug:
            mode_flags.append("--debug")
        if args.foreground:
            mode_flags.append("--foreground")
        parser.error(
            f"{' and '.join(mode_flags)} cannot be combined with --background"
        )

    if args.in_process and args.background:
        parser.error(
            "--in-process cannot be combined with --background "
            "(--in-process is the in-process fast-path used by launch.pyw; "
            "it always runs in the foreground of the current Python interpreter)"
        )

    # Native-dependency guard. Refuses to start on a known-crashing
    # pyarrow version so the user gets a clear error in the console
    # instead of a silent ACCESS_VIOLATION inside arrow.dll.
    if not _check_native_dependencies():
        parser.exit(1)

    # --install-cuda: one-shot install of the CUDA torch wheel.
    # Useful when the interactive prompt was dismissed or when the
    # user wants to install from a terminal. Runs the install in
    # the foreground (so the user sees the pip output) and exits.
    if args.install_cuda:
        from src.utils.native_deps import install_cuda_torch as _install

        print(
            "Installing CUDA-enabled PyTorch (cu124) into the current "
            "Python interpreter. This downloads ~800 MB and takes a "
            "few minutes depending on network speed..."
        )
        ok, summary = _install(
            cu_tag="cu124",
            logger_to_use=logging.getLogger("run"),
        )
        if ok:
            print("\nSUCCESS:", summary)
            print("Restart the app to use Parakeet on your GPU.")
            return
        print("\nFAILED:", summary)
        print(
            "You can retry manually with: python -m pip install "
            "--force-reinstall torch torchaudio --index-url "
            "https://download.pytorch.org/whl/cu124"
        )
        parser.exit(2)

    # CPU-torch-on-GPU-host warning. Not a hard block: the app still
    # works on CPU (just slowly, and Parakeet TDT inference is more
    # likely to crash on CPU). Print the remediation so the user can
    # install the CUDA wheel if they want. Silence the warning when
    # running --background / detached: the remediation block is for
    # humans at a console, not for unattended daemons.
    if not getattr(args, "background", False):
        _warn_cpu_torch_on_gpu_host()

    # Proactive CUDA install prompt. If we detect CPU-only torch on
    # a GPU-equipped host AND the user has not already declined,
    # show a 3-button dialog asking whether to install the CUDA
    # torch wheel automatically. On yes, run pip install cu124 and
    # relaunch the process. On "Switch to Moonshine", change the
    # active model so parakeet (which would crash) is not loaded.
    # On "Don't ask again", write a permanent skip marker.
    # Skipped for --background / detached and update-restart handoffs:
    # this is interactive and must never block a silent relaunch.
    if (
        not getattr(args, "background", False)
        and os.environ.get("SRS_RESTART_HANDOFF") != "1"
    ):
        _offer_cuda_install()

    # Check for updates. Driven by user prefs (per-user JSON outside the
    # tracked repo), not config.yaml, so a `git pull --ff-only` can never
    # wipe the user's opt-in state.
    #
    # In --in-process mode (the launch.pyw fast path) the synchronous
    # check is deferred to a daemon thread spawned by Application.run()
    # right after tray.start() returns. This trades "autoupdate may have
    # completed before the tray icon appears" for "the tray icon
    # appears immediately, even when git fetch would take many seconds".
    # The deferred check still runs to completion before the user
    # actually starts dictating, and --background invocations still pay
    # the synchronous cost (legacy behavior, unchanged).
    if args.in_process:
        os.environ["SRS_DEFERRED_AUTOUPDATE"] = "1"
    else:
        _run_autoupdate()

    # Always enforce a single instance.  Previously only ``--replace``
    # killed a prior holder; a normal tray/shortcut launch could then
    # coexist with a stale run.py started under a *different* Python
    # (e.g. system Python312) whose PID was no longer in .run.pid.  Two
    # run.py processes then fough over the model/tray and the
    # system-Python one (with broken numpy) kept failing parakeet.
    # Killing every other run.py up front makes every launch a true
    # single instance regardless of which interpreter hosts the old one.
    # Done OUTSIDE the lock check so we don't race with the holder's own
    # finally-block releasing the lock -- the kill waits for the process
    # to actually exit before returning.
    _kill_existing_runner(reason="single-instance enforcement on launch")
    if getattr(args, "replace", False):
        # --replace already covered by the unconditional kill above; kept
        # for explicit intent / logging parity with prior behaviour.
        _kill_existing_runner(reason="--replace requested by new launch")

    # Update-restart handoff: the parent spawned us before shutting down,
    # so wait for it to release .run.lock instead of exiting "already running".
    _wait_for_handoff_lock()

    if not _fail_if_already_running():
        return

    try:
        if args.background and os.environ.get(BACKGROUND_CHILD_ENV) != "1":
            child_args = [arg for arg in argv if arg != "--background"]
            _spawn_background(child_args, api_mode=args.api)
            print("VoxNote started in the background.")
            return

        # Foreground path (or we ARE the background child): propagate
        # --ready-marker into the environment so Application.run()
        # can signal the .vbs / start.bat wrapper that the app is up.
        if args.ready_marker:
            os.environ["SRS_READY_MARKER"] = args.ready_marker

        # Normal tray launch that ended up under a console interpreter
        # (double-clicked run.py, a python.exe shortcut, or a
        # console-based boot entry): hide the stray terminal — the tray
        # app never needs one. Placed here, after all startup checks /
        # prompts / prints, so diagnostics still reach a real console;
        # --debug / --foreground / --api keep theirs on purpose.
        if _should_hide_console(
            debug=args.debug, foreground=args.foreground, api=args.api
        ):
            _hide_own_console()

        if args.api:
            _run_api(args.host, args.port)
        else:
            _run_desktop()
    finally:
        _release_run_lock()


if __name__ == "__main__":
    main(sys.argv[1:])
