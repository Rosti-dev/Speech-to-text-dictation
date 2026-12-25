"""Small cross-platform helpers (stdlib only, importable everywhere).

These helpers keep OS-specific details (opening paths in the desktop's
default application, finding ffmpeg/ffprobe when a Finder-launched macOS
``.app`` inherits a minimal ``PATH``, default UI font) in one light module
so heavier modules never have to import platform frameworks themselves.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

_DEFAULT_EXTRA_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def is_macos() -> bool:
    """True when running on macOS."""
    return sys.platform == "darwin"


def open_path(path: object) -> bool:
    """Open ``path`` with the OS default application.

    Returns ``True`` when the opener was launched, ``False`` on failure.
    Never raises.
    """
    target = str(path)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", target])
        elif sys.platform.startswith("win"):
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception:
        logger.warning("Failed to open path %s", target, exc_info=True)
        return False


def _is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        # On Windows os.access(..., X_OK) is not meaningful; is_file() is
        # the executable-ish check there (PATHEXT resolution is handled by
        # shutil.which before this fallback).
        return os.name == "nt" or os.access(str(path), os.X_OK)
    except OSError:
        return False


def find_executable(
    name: str,
    extra_dirs: Iterable[str] = _DEFAULT_EXTRA_DIRS,
) -> Optional[str]:
    """Locate ``name`` on PATH, then in ``extra_dirs``.

    ``shutil.which`` runs first so tests that monkeypatch it keep working
    and normal PATH lookup is unchanged. The extra directories cover
    Homebrew installs when a Finder-launched ``.app`` has a minimal PATH.
    """
    found = shutil.which(name)
    if found:
        return found
    if not name or os.path.isabs(name):
        return None
    for directory in extra_dirs:
        candidate = Path(directory) / name
        if _is_executable_file(candidate):
            return str(candidate)
    return None


def ffmpeg_path() -> Optional[str]:
    """Absolute path of the ``ffmpeg`` executable, or ``None``."""
    return find_executable("ffmpeg")


def ffprobe_path() -> Optional[str]:
    """Absolute path of the ``ffprobe`` executable, or ``None``."""
    return find_executable("ffprobe")


def default_monospace_font() -> str:
    """Monospace UI font family for the current platform."""
    return "Menlo" if is_macos() else "Consolas"
