"""Detect incompatible native-dependency versions before they can crash.

The SpeechRecognitionSystem desktop app pulls in a heavy Python
data-science stack (PyTorch, NeMo, HuggingFace Datasets, PyArrow,
tokenizers, etc.).  Some version combinations crash at import time
with opaque errors; the user sees a generic ``/asr`` 500 or a
silent background-model-load failure instead of an actionable message.

The guard we need today is on **pyarrow < 21** when paired with
**datasets >= 5.0**:

- ``datasets 5.x`` calls ``pa.json_()`` at import time (in
  ``features.py``).  ``pa.json_()`` does not exist in pyarrow < 19
  and was only stabilised in pyarrow >= 21.
- ``nemo_toolkit`` transitively depends on ``datasets`` (no version
  pin), so ``pip install nemo_toolkit[asr]`` may pull in
  ``datasets 5.0.0`` which requires ``pyarrow >= 21``.
- ``requirements.txt`` pins ``pyarrow >= 21, < 25`` and
  ``datasets >= 3.6, < 6`` so a fresh checkout resolves correctly,
  but a pre-existing environment or a manual ``pip install`` can
  still produce a broken combination.

Historical note (kept for future maintainers):

  An earlier version of this module blocked ``pyarrow >= 19`` on the
  assumption that pyarrow's Windows wheels shipped an ``arrow.dll``
  whose ABI mismatched NeMo 2.x and caused ``ACCESS_VIOLATION
  (0xc0000005)`` inside model load.  That assumption was wrong: the
  real Windows DLL issue was an **MSVC C++ runtime conflict**
  (apache/arrow#44855) where pyarrow bundled an outdated
  ``msvcp140.dll`` that clashed with newer MSVC runtimes used by
  other packages.  This was **fixed in pyarrow 19.0.0** via
  delvewheel name-mangling of ``msvcp140.dll`` (PR #35323).
  pyarrow >= 21 is safe on Windows with NeMo 2.x.

This module is intentionally tiny: pure version lookup, no
native-code calls, returns ``(ok, message)`` so both the startup
``run.py`` and the lazy-load path inside ``service.py`` can call it
and decide what to do (block startup, raise a clean ``RuntimeError``
so the API returns 500 with the real cause, etc.).

References:
- https://github.com/apache/arrow/issues/44855  (MSVC runtime crash, fixed in 19.0.0)
- https://github.com/apache/arrow/pull/35323    (delvewheel name-mangling fix)
- https://github.com/huggingface/datasets       (requires pyarrow >= 21 in 5.x)
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger("native_deps")

# Minimum pyarrow version that has ``pa.json_()`` and is compatible
# with ``datasets >= 5.0``.  pyarrow 21.0.0 is the first release that
# datasets 5.x officially supports.
MIN_OK_PYARROW: Tuple[int, ...] = (21, 0, 0)

# Minimum datasets version known to require pyarrow >= 21.
# datasets < 5.0 only requires pyarrow >= 15.
DATASETS_REQ_PYARROW_21: Tuple[int, ...] = (5, 0, 0)

# Minimum datasets version supported by this project (from requirements.txt).
MIN_OK_DATASETS: Tuple[int, ...] = (3, 6, 0)


def _parse_version(v: str) -> Tuple[int, ...]:
    """Return ``(major, minor, patch...)`` from a PEP 440-style version.

    Falls back to ``(0,)`` for junk input so the caller treats the
    result as "safe to start" -- we'd rather launch and hit a real
    ImportError at model load than silently block startup for a
    version string we couldn't parse.
    """
    parts: list[int] = []
    for piece in v.split("."):
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            parts.append(int(digits))
    return tuple(parts) or (0,)


def _has_nvidia_gpu() -> bool:
    """Return True if an NVIDIA GPU is visible to ``nvidia-smi``.

    Uses the subprocess ``nvidia-smi`` binary rather than importing
    torch (which may not even be importable at the point this check
    runs, or may have already crashed trying to initialise CUDA).
    Returns ``False`` on any error or if ``nvidia-smi`` is missing.
    """
    smi = shutil.which("nvidia-smi")
    if not smi:
        return False
    try:
        # CREATE_NO_WINDOW on Windows: the app normally runs under
        # pythonw.exe (no console), and without this flag every check
        # flashes a console window on the user's desktop (observed on
        # client laptops as "a terminal keeps popping up").
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [smi, "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            return False
        # Output looks like "NVIDIA GeForce RTX 2070 SUPER\n".
        # Any non-empty first line means a GPU is present.
        for line in proc.stdout.splitlines():
            if line.strip():
                return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _is_torch_cpu_only() -> bool:
    """Return True if the installed torch wheel does not have CUDA support.

    Pure metadata check (no native imports): reads
    ``torch.__version__`` via ``importlib.metadata`` and looks for the
    ``+cpu`` suffix or a ``None`` ``torch.version.cuda``.  Only
    imports torch as a fallback when the metadata suffix is ambiguous.

    Mirrors the detection logic in :func:`check_torch_cuda_compatible`
    but is callable independently and returns a single bool rather
    than a (ok, message) tuple.
    """
    torch_version = _safe_version("torch")
    if torch_version is None:
        # No torch installed; cannot say either way.
        return False
    if "+cpu" in torch_version:
        return True
    if "+cu" in torch_version:
        return False
    return _torch_version_cuda_is_none()


def check_cpu_only_parakeet_compatible(
    *, model_name: str, emit_to_stderr: bool = True,
    logger_to_use: Optional[logging.Logger] = None,
) -> Tuple[bool, Optional[str]]:
    """Block parakeet loading on a CPU-only torch + no-GPU host.

    NVIDIA Parakeet TDT 0.6B v3 in NeMo 2.7.x is known to crash with
    a Windows ACCESS_VIOLATION during post-inference cleanup when run
    on a CPU-only torch wheel (NeMo issues #15423, #15757; the
    upstream ``disable_cuda_graphs()`` workaround does NOT cover the
    CPU path).  The app's only path to a usable Parakeet on this
    machine is a CUDA-enabled torch wheel; a CPU-only install with
    no NVIDIA GPU means Parakeet cannot work.

    The check is conservative: it flags the bad combination and
    suggests the user either (a) install CUDA torch with
    ``pip install torch torchaudio --index-url
    https://download.pytorch.org/whl/cu124`` (host has NVIDIA), or
    (b) switch the active model to ``moonshine``, which is CPU-safe.

    Returns ``(ok, message)``:
    - ``ok=True``: parakeet can load, OR the model isn't parakeet, OR
      the environment has CUDA available. ``message`` is None.
    - ``ok=False``: parakeet is requested on CPU-only torch AND no
      NVIDIA GPU. ``message`` is the remediation block.

    Mirrors the API shape of
    :func:`check_native_dependencies` and
    :func:`check_torch_cuda_compatible` so the same pattern of
    ``service.py`` lazy-load guard plus ``run.py`` startup check can
    use it.
    """
    log = logger_to_use if logger_to_use is not None else logger

    if model_name != "parakeet":
        return True, None

    if sys.platform != "win32":
        # The CPU-only Parakeet crash (NeMo #15423 / #15757) is a
        # Windows/MSVC ACCESS_VIOLATION. On macOS/Linux CPU-only torch
        # (every Mac) is supported, so never block Parakeet there.
        return True, None

    has_gpu = False
    try:
        has_gpu = _has_nvidia_gpu()
    except Exception:  # noqa: BLE001
        has_gpu = False
    if has_gpu:
        # User has NVIDIA hardware. They may still need to install the
        # CUDA torch wheel (handled by check_torch_cuda_compatible),
        # but Parakeet itself is not the blocker.
        return True, None

    if not _is_torch_cpu_only():
        # Either torch has CUDA (host has no GPU visible but torch can
        # still run CUDA on cloud/remote devices) or torch is not
        # installed. Defer the actual test to the import path.
        return True, None

    # The bad combination: parakeet requested, CPU-only torch, no GPU.
    # The fix has two prongs -- the user picks the one they have
    # hardware for.
    message = (
        "\n"
        "=========================================================\n"
        "Cannot load Parakeet on this machine: no CUDA and CPU-only\n"
        "torch. NeMo 2.7.x Parakeet TDT inference on CPU deterministically\n"
        "crashes with a Windows ACCESS_VIOLATION (NeMo #15423 / #15757)\n"
        "and the upstream workaround does not cover the CPU path.\n"
        "\n"
        "  Pick one of the following fixes:\n"
        "\n"
        "  Option A -- Install CUDA torch (host with NVIDIA GPU):\n"
        "      pip install --force-reinstall torch torchaudio \\\n"
        "          --index-url https://download.pytorch.org/whl/cu124\n"
        "      then restart the app.\n"
        "\n"
        "  Option B -- Switch to a CPU-friendly local model:\n"
        "      Right-click the tray icon and pick 'Moonshine' from the\n"
        "      model menu. Moonshine is designed to run on CPU.\n"
        "\n"
        "  This host was detected as CPU-only because the installed\n"
        "  torch wheel has no CUDA build. The model name in\n"
        "  config.yaml is currently '" + model_name + "'.\n"
        "=========================================================\n"
    )
    log.error(
        "Refusing to load Parakeet on CPU-only torch with no GPU. "
        "Install CUDA torch or switch to moonshine."
    )
    if emit_to_stderr:
        _print_block(message)
    return False, message


def check_torch_cuda_compatible(
    *, emit_to_stderr: bool = True, logger_to_use: Optional[logging.Logger] = None
) -> Tuple[bool, Optional[str]]:
    """Detect a CPU-only torch wheel installed on a GPU-equipped host.

    Returns ``(ok, message)``:
    - ``ok=True``: either torch is the CUDA build, or there's no GPU
      on this host, or torch is not importable (defer to import).
    - ``ok=False`` with ``message=...``: torch is the CPU-only wheel
      AND an NVIDIA GPU is present. The user gets the exact pip command
      to install the CUDA build.

    The check never imports torch. It reads the installed wheel
    metadata via ``importlib.metadata.version`` (which only reads
    wheel METADATA, never touches native code) and the local tag from
    ``torch.__version__`` -- but only AFTER checking
    ``importlib.metadata``. If torch is not installed, ``ok=True`` is
    returned and we defer to the import-time error that will follow.

    Parameters mirror
    :func:`check_native_dependencies`; see that function for the
    semantics of ``emit_to_stderr`` and ``logger_to_use``.
    """
    log = logger_to_use if logger_to_use is not None else logger

    torch_version = _safe_version("torch")
    if torch_version is None:
        # torch not installed; defer to import-time error.
        return True, None

    # PyTorch wheel distribution metadata. ``torch 2.6.0`` on PyPI is
    # the CPU-only wheel. ``torch 2.6.0+cu121`` (and similar) come from
    # the PyTorch index URL. ``importlib.metadata`` returns the LOCAL
    # version (e.g. ``2.12.1+cpu``) or the canonical version. We can't
    # depend on the metadata having a ``+cpu`` suffix because some
    # packagings strip it; fall back to importing torch only if the
    # version string has neither ``+cpu`` nor ``+cuXXX``.
    has_cpu_suffix = "+cpu" in torch_version
    has_cu_suffix = "+cu" in torch_version

    # Decide if torch looks CPU-only by metadata alone. If neither suffix
    # is present we cannot tell from metadata -- the safest fall-through
    # is to import torch and ask it whether CUDA is available. (The
    # import is deferred so it only happens when we genuinely don't
    # know; on a correctly-installed host the suffix tells us what we
    # need without touching native code.)
    looks_cpu_only = has_cpu_suffix or (not has_cu_suffix and _torch_version_cuda_is_none())

    if not looks_cpu_only:
        return True, None

    # The installed torch build is CPU-only. Is there a GPU on this
    # host? If not, the user's environment is consistent -- just
    # slower -- and we should not raise a false alarm.  We catch
    # any exception from the GPU probe and treat it as "no GPU"
    # rather than block startup: a broken nvidia-smi path is not
    # our concern.
    try:
        has_gpu = _has_nvidia_gpu()
    except Exception:  # noqa: BLE001
        has_gpu = False
    if not has_gpu:
        return True, None

    # CPU torch + GPU present: environment is misconfigured. Tell the
    # user exactly how to fix it. Recommend CUDA 12.4 because it works
    # with the most recent NVIDIA drivers (525+) and matches the
    # wheel index URL we advertise.
    cu_tag = "cu124"
    fmt_idx = "https://download.pytorch.org/whl/cu124"
    message = (
        "\n"
        "=========================================================\n"
        "torch is installed as the CPU-only build, but this host has\n"
        "an NVIDIA GPU.\n"
        "\n"
        f"  Installed torch version: {torch_version}\n"
        "\n"
        "VoxNote on this host is currently running\n"
        "Parakeet/Canary on the CPU, which is pathologically slow\n"
        "and may crash inside NeMo during inference. Installing the\n"
        "CUDA-enabled torch wheel typically fixes both issues and\n"
        "the model load completes in seconds instead of minutes.\n"
        "\n"
        "  Fix with (Windows / pip):\n"
        "\n"
        f"    pip install --force-reinstall torch torchaudio --index-url {fmt_idx}\n"
        "\n"
        f"  (cu124 is the CUDA 12.4 wheel; see\n"
        "   https://pytorch.org/get-started/locally/ for the wheel\n"
        "   matching your CUDA driver.)\n"
        "\n"
        "  Then restart the app.\n"
        "=========================================================\n"
    )
    log.error(
        "torch %s is the CPU-only build, but an NVIDIA GPU is "
        "present. Install torch with --index-url %s to fix.",
        torch_version,
        fmt_idx,
    )
    if emit_to_stderr:
        _print_block(message)
    return False, message


def _torch_version_cuda_is_none() -> bool:
    """Return ``True`` if ``torch.version.cuda is None``.

    Imports torch -- so this is only called as a fallback when the
    installed wheel version string has neither ``+cpu`` nor ``+cuXXX``
    suffix (which is rare; most official wheels do have the suffix).

    Catches ALL exceptions so a broken torch install never blocks
    startup; we defer to the actual import-time error path in that
    case.
    """
    try:
        import torch  # noqa: WPS433 -- intentional local import
        return getattr(torch.version, "cuda", None) is None
    except Exception:  # noqa: BLE001
        return False


def check_native_dependencies(
    *, emit_to_stderr: bool = True, logger_to_use: Optional[logging.Logger] = None
) -> Tuple[bool, Optional[str]]:
    """Return ``(ok, message)`` for the desktop app's native deps.

    ``ok=True`` means it is safe to import torch / nemo / datasets /
    pyarrow; ``ok=False`` means the installed pyarrow or datasets
    version is in the unsafe range and the user must fix the
    installation before model load will succeed.  ``message`` is the
    user-facing remediation string (``None`` when ``ok`` is ``True``).

    The check never imports pyarrow or datasets.  Loading pyarrow's
    native extension before torch is imported has been observed to
    cause WinError 1114 (``DLL init failed``) on some Windows machines,
    so we use ``importlib.metadata.version`` (which only reads wheel
    METADATA, never touches native code) to look up the version.

    Parameters
    ----------
    emit_to_stderr
        When ``True`` (default) and the check fails, print a
        remediation block to ``sys.stderr``.  ``run.py`` keeps this
        on so a user running the launcher from a console sees the
        fix without opening the log file; the lazy-load call site
        inside ``service.py`` passes ``False`` because the
        remediation is already on its way into the 500 response body
        and a stray console print would be confusing when the app
        is launched silently under ``pythonw.exe``.
    logger_to_use
        Override the logger that records the failure.  Defaults to
        the module-level ``native_deps`` logger; ``run.py`` may pass
        its own ``run`` logger so the existing ``run.*`` log
        records keep their expected name in the user's logs.
    """
    log = logger_to_use if logger_to_use is not None else logger

    pyarrow_version = _safe_version("pyarrow")
    datasets_version = _safe_version("datasets")

    # -- pyarrow not installed --------------------------------------
    if pyarrow_version is None:
        # pyarrow is not installed; the model load path will surface a
        # real ImportError later.  Defer to that.
        return True, None

    current = _parse_version(pyarrow_version)
    if current == (0,):
        # Unparseable version string – defer to model load.
        return True, None

    # -- pyarrow too old -------------------------------------------
    # pyarrow < 21 crashes with datasets 5.x (pa.json_() missing)
    # and also had the MSVC runtime bug fixed in 19.0.0.
    too_old = current < MIN_OK_PYARROW
    if not too_old:
        return True, None  # pyarrow >= 21, all good

    # -- determine the reason ---------------------------------------
    # If datasets >= 5.0 is installed, the mismatch is actionable.
    datasets_too_new = False
    if datasets_version is not None:
        ds_ver = _parse_version(datasets_version)
        if ds_ver != (0,) and ds_ver >= DATASETS_REQ_PYARROW_21:
            datasets_too_new = True

    message = _remediation_message(
        pyarrow_version,
        datasets_version,
        too_old=True,
        datasets_too_new=datasets_too_new,
    )
    if datasets_too_new:
        log.error(
            "Incompatible: pyarrow %s is too old for datasets %s. "
            "datasets >= %s requires pyarrow >= %s. "
            "Install 'pyarrow>=%d' to fix.",
            pyarrow_version,
            datasets_version,
            ".".join(str(p) for p in DATASETS_REQ_PYARROW_21),
            ".".join(str(p) for p in MIN_OK_PYARROW),
            MIN_OK_PYARROW[0],
        )
    else:
        log.error(
            "pyarrow %s is older than the supported minimum (%s). "
            "Install 'pyarrow>=%d' before loading models.",
            pyarrow_version,
            ".".join(str(p) for p in MIN_OK_PYARROW),
            MIN_OK_PYARROW[0],
        )

    if emit_to_stderr:
        _print_block(message)
    return False, message


def _safe_version(pkg: str) -> Optional[str]:
    """Return the installed version of *pkg* or ``None``.

    Catches all exceptions (not just PackageNotFoundError) because
    a corrupted dist-info directory can raise ``ValueError`` or
    ``FileNotFoundError`` — in all cases we want to defer to the
    real import rather than block startup.
    """
    try:
        return _pkg_version(pkg)
    except Exception:  # noqa: BLE001
        return None


def _remediation_message(
    pyarrow_version: str,
    datasets_version: Optional[str],
    *,
    too_old: bool,
    datasets_too_new: bool,
) -> str:
    if datasets_too_new:
        cause = (
            f"pyarrow {pyarrow_version} is too old for "
            f"datasets {datasets_version}.\n"
            f"  datasets >= {'.'.join(str(p) for p in DATASETS_REQ_PYARROW_21)} "
            f"requires pyarrow >= {'.'.join(str(p) for p in MIN_OK_PYARROW)}.\n"
            f"  pyarrow < {MIN_OK_PYARROW[0]} also lacks pa.json_() which "
            f"  datasets 5.x calls at import time.\n"
        )
        fix = (
            f"    pip install 'pyarrow>={MIN_OK_PYARROW[0]},<25'\n"
            f"    # or downgrade datasets: pip install 'datasets<5.0'\n"
        )
    else:
        cause = (
            f"pyarrow {pyarrow_version} is older than the supported "
            f"minimum ({'.'.join(str(p) for p in MIN_OK_PYARROW)}).\n"
        )
        fix = f"    pip install 'pyarrow>={MIN_OK_PYARROW[0]},<25'\n"

    return (
        "\n"
        "=========================================================\n"
        f"{cause}\n"
        "  Fix with:\n"
        "\n"
        f"{fix}"
        "\n"
        "  Then restart. The pin is already in requirements.txt for\n"
        "  fresh installs.\n"
        "=========================================================\n"
    )


def _print_block(message: str) -> None:
    """Emit the remediation block without crashing on a None stderr."""
    try:
        stream = sys.stderr
    except Exception:
        return
    if stream is None:
        return
    try:
        stream.write(message)
        stream.flush()
    except Exception:
        # Under pythonw.exe on Windows, sys.stderr can be a closed
        # file. Never let logging crash startup over a debug print.
        pass


# ---------------------------------------------------------------------
# Auto-install CUDA torch
# ---------------------------------------------------------------------

# Marker file paths live in the per-user speechrecognition data dir so
# they survive `git pull`, `pip install -r requirements.txt`, and
# .lnk-based launches. They are NEVER committed to the repo.
CUDA_INSTALL_STATE_FILE = "torch-cuda-install.state"
# Possible values written to the marker file:
CUDA_INSTALL_STATE_SKIPPED = "skipped"  # user said "don't ask again"
CUDA_INSTALL_STATE_PENDING = "pending"  # install started, not yet verified
CUDA_INSTALL_STATE_DONE = "done"  # CUDA torch installed and verified


def get_cuda_install_marker_path() -> "Path":
    """Return the absolute path of the CUDA install marker file.

    Lives next to the log directory in
    ``%LOCALAPPDATA%\\speechrecognition\\`` (or the XDG equivalent on
    Linux). The marker tracks whether the user has already been
    asked to install CUDA torch, has accepted and we are in the
    middle of an install, or has opted out permanently.
    """
    import os as _os
    from pathlib import Path as _P

    if sys.platform == "win32":
        base = _P(_os.environ.get("LOCALAPPDATA", str(_P.home())))
    else:
        base = _P(_os.environ.get("XDG_DATA_HOME", str(_P.home() / ".local" / "share")))
    return base / "speechrecognition" / CUDA_INSTALL_STATE_FILE


def read_cuda_install_state() -> Optional[str]:
    """Return the current marker state, or ``None`` if no marker exists."""
    marker = get_cuda_install_marker_path()
    try:
        return marker.read_text(encoding="utf-8").strip() or None
    except (OSError, FileNotFoundError):
        return None


def write_cuda_install_state(state: str) -> None:
    """Persist the install state. Best-effort: never raises."""
    marker = get_cuda_install_marker_path()
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(state, encoding="utf-8")
    except Exception:  # noqa: BLE001
        # If we cannot write the marker, the worst case is the user
        # gets re-prompted on the next launch -- acceptable.
        pass


def clear_cuda_install_state() -> None:
    """Remove the marker (e.g. after a successful install + restart)."""
    marker = get_cuda_install_marker_path()
    try:
        marker.unlink()
    except (OSError, FileNotFoundError):
        pass


def should_offer_cuda_install() -> bool:
    """Return True if we should ask the user to install CUDA torch.

    The gate is "have an NVIDIA GPU AND torch is CPU-only AND the
    user has not previously opted out or completed the install". If
    any of those is false, the prompt is suppressed.
    """
    if read_cuda_install_state() in (CUDA_INSTALL_STATE_SKIPPED, CUDA_INSTALL_STATE_DONE):
        return False
    try:
        if not _has_nvidia_gpu():
            return False
    except Exception:  # noqa: BLE001
        return False
    return _is_torch_cpu_only()


def install_cuda_torch(
    *,
    cu_tag: str = "cu124",
    timeout_seconds: int = 600,
    logger_to_use: Optional[logging.Logger] = None,
    status_callback: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """Run ``pip install --force-reinstall torch torchaudio --index-url ...``.

    Blocking call: streams ``pip`` output to the log and waits for
    completion. Designed to be called from a background thread so
    the tray stays responsive; the dialog that asks the user
    for consent lives in main.py so it can show a tkinter window
    on the main thread.

    Parameters
    ----------
    cu_tag
        CUDA wheel tag. ``cu124`` works for NVIDIA driver >= 525
        (May 2022) which covers essentially every NVIDIA driver
        shipped in the last 3 years; ``cu118`` covers older
        hardware. The default is the right choice for this host's
        RTX 2070 SUPER on driver 591.74.
    timeout_seconds
        Hard cap on the install. Default 10 minutes is generous
        for a fresh install on a normal SSD; older disks or slow
        networks may take 15-20 minutes.
    logger_to_use
        Logger for the streamed pip output. Defaults to the module
        ``native_deps`` logger.
    status_callback
        Optional callable invoked with one string per pip output
        line, so a progress dialog can display live status without
        having to tail the log file. The callback is invoked from
        the install thread; the caller is responsible for any
        thread-safety (we use it via Tk ``after``).

    Returns ``(ok, summary)``:
    - ``ok=True, summary=...``: pip exit 0 and CUDA torch installed.
    - ``ok=False, summary=...``: pip failed (network, permissions,
      disk full, incompatible package) or timed out.

    Implementation notes
    ---------------------
    We launch pip via ``sys.executable -m pip`` so the install uses
    the *same* Python interpreter the app is running under. Hard-coding
    ``pip`` on PATH would silently use a different interpreter
    (the one on PATH) and install into the wrong site-packages.

    On Windows the subprocess is spawned with ``CREATE_NO_WINDOW``
    so no transient console flashes when the install runs from
    inside the silent (pythonw.exe) parent process.
    """
    import os as _os
    import subprocess as _subprocess
    import sys as _sys

    log = logger_to_use if logger_to_use is not None else logger

    def _status(msg: str) -> None:
        if status_callback is not None:
            try:
                status_callback(msg)
            except Exception:  # noqa: BLE001
                pass

    fmt_idx = f"https://download.pytorch.org/whl/{cu_tag}"
    cmd = [
        _sys.executable,
        "-m",
        "pip",
        "install",
        "--force-reinstall",
        "--no-warn-script-location",
        "torch",
        "torchaudio",
        "--index-url",
        fmt_idx,
    ]
    log.info("Running CUDA torch install: %s", " ".join(cmd))
    _status(f"Running: pip install torch torchaudio ({cu_tag})")
    write_cuda_install_state(CUDA_INSTALL_STATE_PENDING)

    # On Windows, prevent the pip subprocess from spawning a
    # transient console window.  We MUST pass this through Popen
    # (not run, which doesn't support creationflags) and we must
    # stream output ourselves (no capture_output) so we can
    # forward lines to the status callback as they arrive.
    creationflags = 0
    if _sys.platform == "win32":
        creationflags = (
            getattr(_subprocess, "CREATE_NO_WINDOW", 0)
        )

    try:
        proc = _subprocess.Popen(
            cmd,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=creationflags,
            env=_os.environ.copy(),
        )
    except (OSError, ValueError) as exc:
        log.error("CUDA torch install failed to launch: %s", exc)
        return False, f"Could not launch pip: {exc}"

    # Stream pip's output line by line, log it, and forward to
    # the status callback.
    assert proc.stdout is not None
    last_lines: "list[str]" = []
    try:
        import select as _select
        import threading as _threading
        import queue as _queue

        line_queue: "_queue.Queue[str]" = _queue.Queue()
        eof_token = object()

        def _reader() -> None:
            try:
                for line in iter(proc.stdout.readline, ""):
                    line_queue.put(line.rstrip("\n"))
            except Exception:  # noqa: BLE001
                pass
            line_queue.put(eof_token)  # type: ignore[arg-type]

        reader_thread = _threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        # Read from the queue with a timeout.  We loop until we
        # see the EOF token or hit the overall timeout.
        import time as _time
        deadline = _time.time() + timeout_seconds
        while True:
            remaining = deadline - _time.time()
            if remaining <= 0:
                try:
                    proc.kill()
                except Exception:
                    pass
                log.error("CUDA torch install timed out after %ds", timeout_seconds)
                _status(f"Timed out after {timeout_seconds}s")
                return False, f"pip install timed out after {timeout_seconds}s"
            try:
                item = line_queue.get(timeout=min(1.0, remaining))
            except _queue.Empty:
                # Check if the process is still alive; if not, drain
                # and exit the loop.
                if proc.poll() is not None:
                    # Drain remaining output
                    try:
                        while True:
                            item = line_queue.get_nowait()
                            if item is eof_token:
                                break
                            log.info("pip: %s", item)
                            last_lines.append(item)
                            if len(last_lines) > 200:
                                last_lines = last_lines[-200:]
                    except _queue.Empty:
                        pass
                    break
                continue
            if item is eof_token:
                break
            log.info("pip: %s", item)
            last_lines.append(item)
            if len(last_lines) > 200:
                last_lines = last_lines[-200:]
            _status(item)

        reader_thread.join(timeout=2)
        returncode = proc.wait()
    except Exception as exc:  # noqa: BLE001
        log.error("CUDA torch install crashed: %s", exc)
        try:
            proc.kill()
        except Exception:
            pass
        return False, f"pip install crashed: {exc}"

    if returncode != 0:
        tail = "\n".join(last_lines)[-4000:]
        log.error(
            "pip install failed (exit %d). Tail of output:\n%s",
            returncode, tail,
        )
        _status(f"pip failed (exit {returncode}). See log for details.")
        return False, (
            f"pip install exited with code {returncode}.\n\n"
            f"Last output:\n{tail}"
        )

    log.info("pip install succeeded. Verifying torch now sees CUDA...")
    _status("pip install succeeded. Verifying CUDA visibility...")
    if _verify_torch_sees_cuda():
        write_cuda_install_state(CUDA_INSTALL_STATE_DONE)
        return True, "CUDA torch installed and verified"
    log.error(
        "pip install reported success but torch still does not see CUDA. "
        "The wheel may not be compatible with this driver."
    )
    return False, "pip install succeeded but torch still does not see CUDA"


def _verify_torch_sees_cuda() -> bool:
    """Return True if the just-installed torch can see CUDA.

    The pip install can complete (returncode 0) but leave a broken
    state if the wheel is incompatible with the NVIDIA driver.
    Verifying via ``torch.cuda.is_available()`` catches that early
    so we can report a useful error to the user.
    """
    try:
        import torch  # noqa: WPS433 -- intentional local import
    except Exception:  # noqa: BLE001
        return False
    try:
        return bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001
        return False

