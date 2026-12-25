#!/usr/bin/env python3
"""Build VoxNote release artifacts from a clean git commit.

Subcommands:
    portable  dist/VoxNote-<version>-portable.zip
    deb       dist/voxnote_<version>_all.deb
    exe       dist/VoxNote-Setup-<version>.exe (PyInstaller one-file installer)
    macos     dist/VoxNote-<version>-macos-source.zip (Apple Silicon source zip)
    all       portable + deb + exe + macos (+ optional APK) + dist/SHA256SUMS.txt

Only tracked files at HEAD are packaged; the working tree must be clean.
Outputs go to dist/ and temporary files to build/ (both gitignored).
This script itself uses only the Python standard library. PyInstaller runs
in its own build/pyinstaller-venv and is never installed into the project
venv.

Examples:
    venv\\Scripts\\python.exe scripts\\build_release.py all
    venv\\Scripts\\python.exe scripts\\build_release.py all --include-apk android_app\\app\\build\\outputs\\apk\\release\\app-release.apk
"""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

PACKAGE_NAME = "VoxNote"
MAINTAINER = "Rosti-dev <79024699+Rosti-dev@users.noreply.github.com>"
HOMEPAGE = "https://github.com/Rosti-dev/Speech-to-text-dictation"
DESCRIPTION_SHORT = "VoxNote local speech-to-text dictation (headless API server)"
COPYRIGHT_URL = "https://polyformproject.org/licenses/noncommercial/1.0.0"

# Tracked files at HEAD matching these rules are the only files packaged.
ALLOWED_TOP_LEVEL_FILES = frozenset({
    "launch.pyw",
    "run.py",
    "start.bat",
    "start.sh",
    "install.ps1",
    "install.sh",
    "install_macos.sh",
    "start.command",
    "requirements-macos.txt",
    "install.bat",
    "uninstall.ps1",
    "fix-shortcut.ps1",
    "download_models.bat",
    "config.example.yaml",
    "requirements.txt",
    "requirements-api.txt",
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "set_hf_token.py",
})
ALLOWED_DIRS = ("src/", "scripts/", "assets/", "docs/")
EXCLUDED_PREFIXES = ("assets/.Archive/",)
REQUIRED_PAYLOAD_FILES = frozenset({
    "launch.pyw",
    "run.py",
    "requirements.txt",
    "src/__init__.py",
})

VERSION_ASSIGN_RE = re.compile(
    r"""^\s*__version__\s*(?::\s*[^=]+)?=\s*["']([^"']+)["']""",
    re.MULTILINE,
)
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


class PackagingError(RuntimeError):
    """A release packaging failure with a user-facing message."""


# ---------------------------------------------------------------------------
# Version parsing
# ---------------------------------------------------------------------------
def _validate_version(value: str) -> str:
    version = value.strip()
    if not SEMVER_RE.match(version):
        raise PackagingError(
            f"unsupported __version__ value {value!r}; expected numeric X.Y.Z"
        )
    return version


def parse_version_from_source(text: str) -> str:
    """Parse __version__ from src/__init__.py source text without importing it."""
    tree: ast.Module | None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None

    if tree is not None:
        for node in tree.body:
            value_node = None
            if isinstance(node, ast.Assign):
                if any(
                    isinstance(target, ast.Name) and target.id == "__version__"
                    for target in node.targets
                ):
                    value_node = node.value
            elif isinstance(node, ast.AnnAssign):
                if (
                    isinstance(node.target, ast.Name)
                    and node.target.id == "__version__"
                    and node.value is not None
                ):
                    value_node = node.value
            if value_node is not None:
                if isinstance(value_node, ast.Constant) and isinstance(
                    value_node.value, str
                ):
                    return _validate_version(value_node.value)
                raise PackagingError(
                    "__version__ in src/__init__.py must be a string literal"
                )
        raise PackagingError("src/__init__.py does not define __version__")

    match = VERSION_ASSIGN_RE.search(text)
    if not match:
        raise PackagingError("src/__init__.py does not define __version__")
    return _validate_version(match.group(1))


def read_version(repo_root: Path = REPO_ROOT) -> str:
    init_file = Path(repo_root) / "src" / "__init__.py"
    if not init_file.is_file():
        raise PackagingError(f"missing source file: {init_file}")
    return parse_version_from_source(init_file.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Git helpers and payload selection
# ---------------------------------------------------------------------------
def run_git(args: Sequence[str], repo_root: Path = REPO_ROOT) -> str:
    cmd = ["git"] + list(args)
    try:
        result = subprocess.run(
            cmd,
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise PackagingError(f"could not run git: {exc}") from exc
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise PackagingError(f"git {' '.join(args)} failed: {message}")
    return result.stdout


def list_tracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    raw = run_git(["ls-tree", "-r", "--name-only", "-z", "HEAD"], repo_root)
    return [name for name in raw.split("\0") if name]


def select_payload_paths(tracked_files: Iterable[str]) -> list[str]:
    """Filter tracked file paths to the release payload allowlist."""
    selected: set[str] = set()
    for raw in tracked_files:
        if not raw:
            continue
        path = raw.strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        if path == "assets/.Archive" or any(
            path.startswith(prefix) for prefix in EXCLUDED_PREFIXES
        ):
            continue
        allowed = path in ALLOWED_TOP_LEVEL_FILES or any(
            path.startswith(directory) for directory in ALLOWED_DIRS
        )
        if not allowed:
            continue
        selected.add(path)

    missing = sorted(REQUIRED_PAYLOAD_FILES - selected)
    if missing:
        raise PackagingError(
            "required payload file(s) missing from HEAD: " + ", ".join(missing)
        )
    return sorted(selected)


def ensure_clean_repo(repo_root: Path = REPO_ROOT) -> tuple[str, str]:
    """Verify clean tree and repo-root cwd; return (version, head_sha)."""
    repo_root = Path(repo_root).resolve()
    cwd = Path.cwd().resolve()
    if cwd != repo_root:
        raise PackagingError(
            f"run this script from the repository root ({repo_root}); current directory is {cwd}"
        )
    status = run_git(["status", "--porcelain"], repo_root)
    if status.strip():
        raise PackagingError(
            "commit changes before building (git status --porcelain is not empty)"
        )
    head_sha = run_git(["rev-parse", "HEAD"], repo_root).strip()
    version = read_version(repo_root)
    return version, head_sha


def build_payload_zip(repo_root: Path, out_path: Path) -> Path:
    """Create payload.zip from tracked HEAD files only via git archive."""
    repo_root = Path(repo_root)
    out_path = Path(out_path)
    tracked = list_tracked_files(repo_root)
    payload_paths = select_payload_paths(tracked)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    cmd = [
        "git",
        "archive",
        "--format=zip",
        "-o",
        str(out_path),
        "HEAD",
        "--",
    ] + payload_paths
    try:
        result = subprocess.run(
            cmd,
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise PackagingError(f"could not run git archive: {exc}") from exc
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise PackagingError(f"git archive failed: {message}")
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise PackagingError(f"git archive did not produce {out_path}")

    with zipfile.ZipFile(out_path, "r") as zf:
        names = {info.filename for info in zf.infolist() if not info.is_dir()}
    missing = sorted(REQUIRED_PAYLOAD_FILES - names)
    if missing:
        raise PackagingError(
            "payload zip is missing required file(s): " + ", ".join(missing)
        )
    return out_path


# ---------------------------------------------------------------------------
# Payload zip reading and portable zip
# ---------------------------------------------------------------------------
def _safe_zip_parts(name: str) -> list[str]:
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or (
        len(normalized) >= 2 and normalized[1] == ":"
    ):
        raise PackagingError(f"unsafe path in payload: {name}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise PackagingError(f"unsafe path in payload: {name}")
    return parts


def read_payload_entries(payload_zip: Path) -> list[tuple[str, bytes, int]]:
    """Return sorted (relative_path, data, unix_mode) for payload zip files."""
    entries: list[tuple[str, bytes, int]] = []
    with zipfile.ZipFile(payload_zip, "r") as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename.endswith("/"):
                continue
            parts = _safe_zip_parts(info.filename)
            if not parts:
                continue
            rel = "/".join(parts)
            mode = (info.external_attr >> 16) & 0o777
            entries.append((rel, zf.read(info), mode))
    entries.sort(key=lambda item: item[0])
    return entries


EXECUTABLE_SUFFIXES = (".sh", ".command")


def _posix_zip_mode(rel: str, mode: int) -> int:
    """Force 0755 for shell scripts (.sh/.command) and preserved exec bits."""
    if rel.endswith(EXECUTABLE_SUFFIXES) or (mode & 0o111):
        return 0o755
    return 0o644


def portable_top_name(version: str) -> str:
    return f"VoxNote-{version}-portable"


def portable_zip_name(version: str) -> str:
    return f"VoxNote-{version}-portable.zip"


INSTALL_PORTABLE_BAT = """@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -Portable %*
if errorlevel 1 (
    echo.
    echo VoxNote portable setup failed. See the messages above.
    pause
)
endlocal
"""


def portable_readme_text(version: str) -> str:
    return f"""VoxNote {version} - Portable Package
====================================

Extract this folder anywhere you like, then set up and launch VoxNote.

1. Windows quick start
   - Double-click install-portable.bat (portable mode; same as
     install.bat -Portable, or from PowerShell: .\\install.ps1 -Portable).
     This creates a local venv and installs dependencies and the core
     models. It does NOT write an uninstall registry entry or marker.
   - Start VoxNote with start.bat or launch.pyw.
   - Optional: run .\\fix-shortcut.ps1 to create a Desktop shortcut
     (add -CreateInStartMenu for a Start Menu shortcut too).

2. Linux / macOS (headless API host)
   - Run ./install.sh (Python 3.10-3.12 required; creates venv and
     installs dependencies; downloads core models unless --skip-models).
   - Start the headless API server:
       venv/bin/python run.py --api --host 127.0.0.1 --port 9000
   - The desktop tray UI is Windows-first; on Linux/macOS use the API.

Requirements and notes
----------------------
- Python 3.10, 3.11 or 3.12 is required. On Windows, install.bat can
  install Python 3.12 automatically if no supported version is found.
- Internet access and roughly 8 GB of free disk space are recommended
  for the CUDA PyTorch wheel and the core models (~1.7 GB).
- Downloading every optional model takes about 12 GB; Cohere Transcribe
  is gated and needs a Hugging Face token (--token).
- Models download automatically on first use if you skip them during
  setup (or if a download fails).
"""


def write_portable_zip(
    payload_zip: Path, out_zip: Path, version: str
) -> Path:
    """Wrap payload.zip contents in a top-level VoxNote-<v>-portable/ folder."""
    top = portable_top_name(version)
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    payload_entries = read_payload_entries(payload_zip)
    fixed_date = (2020, 1, 1, 0, 0, 0)

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        dir_info = zipfile.ZipInfo(top + "/")
        dir_info.date_time = fixed_date
        dir_info.external_attr = (0o40755 << 16) | 0x10
        zf.writestr(dir_info, b"")

        for rel, data, mode in payload_entries:
            info = zipfile.ZipInfo(f"{top}/{rel}")
            info.date_time = fixed_date
            info.compress_type = zipfile.ZIP_DEFLATED
            unix_mode = _posix_zip_mode(rel, mode)
            info.external_attr = (0o100000 | unix_mode) << 16
            zf.writestr(info, data)

        readme_info = zipfile.ZipInfo(f"{top}/README-PORTABLE.txt")
        readme_info.date_time = fixed_date
        readme_info.compress_type = zipfile.ZIP_DEFLATED
        readme_info.external_attr = 0o100644 << 16
        zf.writestr(readme_info, portable_readme_text(version).encode("utf-8"))

        bat_info = zipfile.ZipInfo(f"{top}/install-portable.bat")
        bat_info.date_time = fixed_date
        bat_info.compress_type = zipfile.ZIP_DEFLATED
        bat_info.external_attr = 0o100644 << 16
        zf.writestr(
            bat_info,
            INSTALL_PORTABLE_BAT.replace("\n", "\r\n").encode("utf-8"),
        )

    return out_zip


def validate_portable_zip(zip_path: Path, version: str) -> list[str]:
    """Verify portable zip top-level layout and required files."""
    top = portable_top_name(version)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        files = [name for name in names if not name.endswith("/")]
        if not files:
            raise PackagingError("portable zip is empty")
        for name in files:
            if not name.startswith(top + "/"):
                raise PackagingError(
                    f"portable zip entry outside top-level folder: {name}"
                )
        if f"{top}/README-PORTABLE.txt" not in files:
            raise PackagingError("portable zip is missing README-PORTABLE.txt")
        if f"{top}/install-portable.bat" not in files:
            raise PackagingError("portable zip is missing install-portable.bat")
        if f"{top}/launch.pyw" not in files:
            raise PackagingError("portable zip is missing launch.pyw")
    return files


def build_portable_artifact(
    payload_zip: Path, version: str, dist_dir: Path
) -> Path:
    out = Path(dist_dir) / portable_zip_name(version)
    write_portable_zip(payload_zip, out, version)
    validate_portable_zip(out, version)
    return out


# ---------------------------------------------------------------------------
# macOS (Apple Silicon) source zip
# ---------------------------------------------------------------------------
def macos_top_name(version: str) -> str:
    return f"VoxNote-{version}-macos"


def macos_zip_name(version: str) -> str:
    return f"VoxNote-{version}-macos-source.zip"


def macos_readme_text(version: str) -> str:
    return f"""VoxNote {version} - macOS (Apple Silicon) Source Package
=========================================================

Apple Silicon (arm64) only. macOS 12 or newer is required. Intel Macs are
not supported: torch>=2.6 has no macOS x86_64 wheels.

Quick start
-----------
1. Unzip this folder anywhere you like (for example your home folder).
2. Open Terminal in the extracted VoxNote-{version}-macos folder and run:
       chmod +x install_macos.sh start.command
       ./install_macos.sh
   Optional experimental Parakeet/NeMo stack:
       ./install_macos.sh --with-parakeet
   Qwen (transformers, CPU) is the default working model on macOS; if
   NeMo fails to install, setup continues with Qwen.
3. Start the app with:
       open ~/Applications/VoxNote.app
   Or, without the app wrapper (from this source folder):
       ./start.command

What install_macos.sh does
--------------------------
- Checks for Apple Silicon (arm64), macOS, Python 3.10-3.12 and Tkinter.
  With Homebrew: brew install python@3.12 python-tk@3.12
  ffmpeg is optional (brew install ffmpeg) for media-file transcription.
- Creates venv/ and installs requirements-macos.txt and requirements-api.txt.
- Downloads the Qwen model (it downloads on first use if this fails).
- Creates ~/Applications/VoxNote.app (Info.plist + executable stub).

First run and permissions
-------------------------
- Grant Microphone access when prompted (dictation).
- Grant Accessibility and Input Monitoring in System Settings >
  Privacy & Security so global hotkeys and paste work.
- Allow the Local Network / firewall prompt if macOS asks.

Using the app
-------------
- Default hotkey is ctrl+alt+f9; Command and Option combinations are
  supported, and the Hotkeys dialog captures keys you press.
- System audio capture needs a virtual loopback device such as BlackHole
  (or Loopback) installed; select it as the system-audio input in the menu.
- Default model: Qwen (transformers, CPU). Parakeet needs the optional
  NeMo install (experimental on macOS).
- The app lives at ~/Applications/VoxNote.app.

LAN / Tailscale host
--------------------
- Start VoxNote, enable Host API Server in the menu, choose
  Pair New Device..., and enter the Mac's LAN address or Tailscale
  100.x address on the phone.
- Headless host from this source folder (non-loopback hosts require API_KEY):
      API_KEY=your-strong-token venv/bin/python run.py --api --host 0.0.0.0 --port 9000

Status
------
- Source install path; needs first-run verification on a real Mac.
- No signed/notarized .app is provided.
"""


def write_macos_zip(
    payload_zip: Path, out_zip: Path, version: str
) -> Path:
    """Wrap payload.zip contents in a top-level VoxNote-<v>-macos/ folder."""
    top = macos_top_name(version)
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    payload_entries = read_payload_entries(payload_zip)
    fixed_date = (2020, 1, 1, 0, 0, 0)

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        dir_info = zipfile.ZipInfo(top + "/")
        dir_info.date_time = fixed_date
        dir_info.external_attr = (0o40755 << 16) | 0x10
        zf.writestr(dir_info, b"")

        for rel, data, mode in payload_entries:
            if rel == "README-MACOS.txt":
                continue
            info = zipfile.ZipInfo(f"{top}/{rel}")
            info.date_time = fixed_date
            info.compress_type = zipfile.ZIP_DEFLATED
            unix_mode = _posix_zip_mode(rel, mode)
            info.external_attr = (0o100000 | unix_mode) << 16
            zf.writestr(info, data)

        readme_info = zipfile.ZipInfo(f"{top}/README-MACOS.txt")
        readme_info.date_time = fixed_date
        readme_info.compress_type = zipfile.ZIP_DEFLATED
        readme_info.external_attr = 0o100644 << 16
        zf.writestr(readme_info, macos_readme_text(version).encode("utf-8"))

    return out_zip


def validate_macos_zip(zip_path: Path, version: str) -> list[str]:
    """Verify macOS source zip top-level layout and required files."""
    top = macos_top_name(version)
    required = (
        "README-MACOS.txt",
        "install_macos.sh",
        "start.command",
        "requirements-macos.txt",
        "launch.pyw",
    )
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        files = [name for name in names if not name.endswith("/")]
        if not files:
            raise PackagingError("macOS zip is empty")
        for name in files:
            if not name.startswith(top + "/"):
                raise PackagingError(
                    f"macOS zip entry outside top-level folder: {name}"
                )
        for rel in required:
            if f"{top}/{rel}" not in files:
                raise PackagingError(f"macOS zip is missing {rel}")
        for rel in ("install_macos.sh", "start.command"):
            info = zf.getinfo(f"{top}/{rel}")
            mode = (info.external_attr >> 16) & 0o777
            if (mode & 0o111) != 0o111:
                raise PackagingError(
                    f"macOS zip entry {rel} must be executable (mode 0755)"
                )
    return files


def build_macos_artifact(
    payload_zip: Path, version: str, dist_dir: Path
) -> Path:
    out = Path(dist_dir) / macos_zip_name(version)
    write_macos_zip(payload_zip, out, version)
    validate_macos_zip(out, version)
    return out


# ---------------------------------------------------------------------------
# Debian package (.deb) writer and validator
# ---------------------------------------------------------------------------
VOXNOTE_SETUP_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

APP=/usr/lib/voxnote/app
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/voxnote"
mkdir -p "$DATA"
rm -rf "$DATA/app"
cp -a "$APP" "$DATA/app"
bash "$DATA/app/install.sh" "$@"
touch "$DATA/.voxnote-installed"
echo "VoxNote setup complete. Start the API server with: voxnote --host 127.0.0.1 --port 9000"
"""

VOXNOTE_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

DATA="${XDG_DATA_HOME:-$HOME/.local/share}/voxnote"
if [ ! -x "$DATA/app/venv/bin/python" ]; then
    echo "Run 'voxnote-setup' once to finish setup." >&2
    exit 1
fi
exec "$DATA/app/venv/bin/python" "$DATA/app/run.py" --api "$@"
"""


def deb_name(version: str) -> str:
    return f"voxnote_{version}_all.deb"


def make_control_text(version: str, installed_size_kb: int) -> str:
    if len(DESCRIPTION_SHORT) > 80:
        raise PackagingError("control Description short line exceeds 80 characters")
    return (
        "Package: voxnote\n"
        f"Version: {version}\n"
        "Architecture: all\n"
        f"Maintainer: {MAINTAINER}\n"
        "Section: sound\n"
        "Priority: optional\n"
        "Depends: python3 (>= 3.10), python3-venv, python3-pip, git, ffmpeg\n"
        f"Installed-Size: {installed_size_kb}\n"
        f"Homepage: {HOMEPAGE}\n"
        f"Description: {DESCRIPTION_SHORT}\n"
        " VoxNote runs a local speech-to-text API server for the VoxNote\n"
        " Android and iOS clients. The desktop tray UI is Windows-first; on\n"
        " Linux this package provides the headless API host.\n"
    )


def make_copyright_text() -> str:
    return (
        "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n"
        "Upstream-Name: VoxNote\n"
        f"Source: {HOMEPAGE}\n"
        "\n"
        "Files: *\n"
        "Copyright: Rosti-dev\n"
        "License: Polyform-Noncommercial-1.0.0\n"
        " VoxNote is licensed under the Polyform NonCommercial License 1.0.0.\n"
        " .\n"
        f" License home: {COPYRIGHT_URL}\n"
        " The complete license text ships in /usr/lib/voxnote/app/LICENSE.\n"
    )


def parse_control_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current_key: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_key, current_lines
        if current_key is not None:
            fields[current_key] = "\n".join(current_lines)
        current_key = None
        current_lines = []

    for raw_line in text.splitlines():
        if not raw_line.strip():
            flush()
            continue
        if raw_line[0] in (" ", "\t"):
            if current_key is None:
                raise PackagingError(
                    "malformed control file: continuation line without field"
                )
            current_lines.append(raw_line[1:])
            continue
        flush()
        if ":" not in raw_line:
            raise PackagingError(f"malformed control file line: {raw_line!r}")
        key, _, value = raw_line.partition(":")
        current_key = key.strip()
        current_lines = [value.strip()]
    flush()
    return fields


def _tarinfo(
    path: str, type_flag: bytes, size: int, mode: int, mtime: int
) -> tarfile.TarInfo:
    info = tarfile.TarInfo(path)
    info.type = type_flag
    info.size = size
    info.mode = mode
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    return info


def build_tar_gz(
    files: Sequence[tuple[str, bytes, int]], mtime: int = 0
) -> bytes:
    """Build a deterministic-ish .tar.gz from (./path, bytes, mode) files."""
    normalized: list[tuple[str, bytes, int]] = []
    dir_names = {"./"}
    for path, data, mode in files:
        if not path.startswith("./"):
            raise PackagingError(f"tar entry must start with './': {path}")
        rel = path[2:]
        if (
            not rel
            or rel.endswith("/")
            or "\\" in rel
            or ".." in rel.split("/")
        ):
            raise PackagingError(f"invalid tar entry path: {path}")
        normalized.append((path, data, mode))
        parts = rel.split("/")
        for index in range(1, len(parts)):
            dir_names.add("./" + "/".join(parts[:index]) + "/")

    buffer = io.BytesIO()
    with tarfile.open(
        fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT
    ) as tar:
        for dir_name in sorted(dir_names):
            tar.addfile(_tarinfo(dir_name, tarfile.DIRTYPE, 0, 0o755, mtime))
        for path, data, mode in sorted(normalized, key=lambda item: item[0]):
            tar.addfile(
                _tarinfo(path, tarfile.REGTYPE, len(data), mode, mtime),
                io.BytesIO(data),
            )
    return gzip.compress(buffer.getvalue(), compresslevel=9, mtime=mtime)


def _ar_member(name: str, data: bytes, mtime: int = 0) -> bytes:
    if not name or len(name) > 16 or "/" in name:
        raise PackagingError(f"invalid ar member name: {name!r}")
    header = (
        f"{name:<16}"
        f"{mtime:<12d}"
        f"{0:<6d}"
        f"{0:<6d}"
        + f"{0o100644:o}".ljust(8)
        + f"{len(data):<10d}"
        + "`\n"
    ).encode("ascii")
    if len(header) != 60:
        raise PackagingError("internal error: ar header must be 60 bytes")
    chunk = header + data
    if len(data) % 2:
        chunk += b"\n"
    return chunk


def build_ar_archive(
    members: Sequence[tuple[str, bytes]], mtime: int = 0
) -> bytes:
    chunks = [b"!<arch>\n"]
    for name, data in members:
        chunks.append(_ar_member(name, data, mtime))
    return b"".join(chunks)


def parse_ar_archive(data: bytes) -> list[tuple[str, bytes]]:
    if not data.startswith(b"!<arch>\n"):
        raise PackagingError("not an ar archive")
    offset = 8
    members: list[tuple[str, bytes]] = []
    while offset < len(data):
        if offset + 60 > len(data):
            raise PackagingError("truncated ar header")
        header = data[offset:offset + 60]
        if header[58:60] != b"`\n":
            raise PackagingError("invalid ar header terminator")
        name = header[0:16].decode("ascii", "replace").strip().rstrip("/")
        try:
            size = int(header[48:58].decode("ascii").strip())
        except ValueError as exc:
            raise PackagingError("invalid ar member size") from exc
        if size < 0:
            raise PackagingError("invalid ar member size")
        offset += 60
        if offset + size > len(data):
            raise PackagingError(f"truncated ar member {name}")
        members.append((name, data[offset:offset + size]))
        offset += size
        if size % 2:
            offset += 1
    return members


def write_deb(
    version: str,
    app_files: Sequence[tuple[str, bytes, int]],
    out_path: Path,
    readme_bytes: bytes | None = None,
    mtime: int = 0,
) -> Path:
    """Write a .deb containing app_files under /usr/lib/voxnote/app."""
    app_list = list(app_files)
    if readme_bytes is None:
        lookup = {rel: data for rel, data, _mode in app_list}
        if "README.md" not in lookup:
            raise PackagingError("deb payload is missing README.md")
        readme_bytes = lookup["README.md"]

    data_files: list[tuple[str, bytes, int]] = []
    for rel, data, _mode in sorted(app_list, key=lambda item: item[0]):
        if rel.startswith("/") or "\\" in rel or ".." in rel.split("/"):
            raise PackagingError(f"unsafe app file path: {rel}")
        file_mode = 0o755 if rel.endswith(".sh") else 0o644
        data_files.append((f"./usr/lib/voxnote/app/{rel}", data, file_mode))

    data_files.extend([
        ("./usr/bin/voxnote-setup", VOXNOTE_SETUP_SCRIPT.encode("utf-8"), 0o755),
        ("./usr/bin/voxnote", VOXNOTE_SCRIPT.encode("utf-8"), 0o755),
        ("./usr/share/doc/voxnote/README.md", readme_bytes, 0o644),
        (
            "./usr/share/doc/voxnote/copyright",
            make_copyright_text().encode("utf-8"),
            0o644,
        ),
    ])
    data_files.sort(key=lambda item: item[0])

    installed_size_kb = max(
        1, (sum(len(data) for _path, data, _mode in data_files) + 1023) // 1024
    )
    control_text = make_control_text(version, installed_size_kb)
    control_gz = build_tar_gz(
        [("./control", control_text.encode("utf-8"), 0o644)], mtime=mtime
    )
    data_gz = build_tar_gz(data_files, mtime=mtime)
    ar_bytes = build_ar_archive(
        [
            ("debian-binary", b"2.0\n"),
            ("control.tar.gz", control_gz),
            ("data.tar.gz", data_gz),
        ],
        mtime=mtime,
    )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(ar_bytes)
    validate_deb(out_path, expected_version=version)
    return out_path


def build_deb(payload_zip: Path, version: str, out_deb: Path) -> Path:
    entries = read_payload_entries(payload_zip)
    app_files = [
        (rel, data, 0o755 if rel.endswith(".sh") else 0o644)
        for rel, data, _mode in entries
    ]
    lookup = {rel: data for rel, data, _mode in entries}
    if "README.md" not in lookup:
        raise PackagingError("payload is missing README.md required for the deb docs")
    return write_deb(
        version, app_files, out_deb, readme_bytes=lookup["README.md"]
    )


def _read_tar_gz_members(data: bytes) -> dict[str, dict[str, object]]:
    members: dict[str, dict[str, object]] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for info in tar.getmembers():
            name = info.name
            if name.startswith("./"):
                name = name[2:]
            name = name.rstrip("/")
            if not name:
                continue
            if name.startswith("/") or ".." in name.split("/"):
                raise PackagingError(f"unsafe tar member path: {info.name}")
            if info.isdir():
                members[name] = {
                    "data": b"",
                    "mode": info.mode,
                    "uid": info.uid,
                    "gid": info.gid,
                    "dir": True,
                }
                continue
            if not info.isfile():
                raise PackagingError(f"unexpected tar member type: {info.name}")
            stream = tar.extractfile(info)
            content = stream.read() if stream is not None else b""
            members[name] = {
                "data": content,
                "mode": info.mode,
                "uid": info.uid,
                "gid": info.gid,
                "dir": False,
            }
    return members


def validate_deb(
    deb_path: Path, expected_version: str | None = None
) -> dict[str, object]:
    raw = Path(deb_path).read_bytes()
    members = parse_ar_archive(raw)
    member_map = dict(members)
    names = [name for name, _payload in members]
    if names != ["debian-binary", "control.tar.gz", "data.tar.gz"]:
        raise PackagingError(f"unexpected ar members in deb: {names}")
    if member_map["debian-binary"] != b"2.0\n":
        raise PackagingError("debian-binary must be exactly '2.0\\n'")

    control_members = _read_tar_gz_members(member_map["control.tar.gz"])
    if "control" not in control_members:
        raise PackagingError("control.tar.gz is missing ./control")
    control_text = str(control_members["control"]["data"].decode("utf-8"))
    fields = parse_control_fields(control_text)
    required_fields = (
        "Package",
        "Version",
        "Architecture",
        "Maintainer",
        "Section",
        "Priority",
        "Depends",
        "Installed-Size",
        "Homepage",
        "Description",
    )
    missing = [key for key in required_fields if not fields.get(key)]
    if missing:
        raise PackagingError("control file missing field(s): " + ", ".join(missing))
    if fields["Package"] != "voxnote":
        raise PackagingError(f"unexpected Package: {fields['Package']}")
    if expected_version is not None and fields["Version"] != expected_version:
        raise PackagingError(
            f"package version {fields['Version']} does not match {expected_version}"
        )
    if fields["Architecture"] != "all":
        raise PackagingError(f"unexpected Architecture: {fields['Architecture']}")
    try:
        installed_kb = int(fields["Installed-Size"])
    except ValueError as exc:
        raise PackagingError("Installed-Size is not an integer") from exc
    if installed_kb <= 0:
        raise PackagingError("Installed-Size must be positive")
    short_desc = fields["Description"].splitlines()[0]
    if len(short_desc) > 80:
        raise PackagingError("control Description short line exceeds 80 characters")

    data_members = _read_tar_gz_members(member_map["data.tar.gz"])
    for name, info in data_members.items():
        if info["uid"] != 0 or info["gid"] != 0:
            raise PackagingError(f"tar member not owned by root: {name}")

    required_paths = {
        "usr/bin/voxnote": True,
        "usr/bin/voxnote-setup": True,
        "usr/share/doc/voxnote/README.md": False,
        "usr/share/doc/voxnote/copyright": False,
    }
    for path, must_exec in required_paths.items():
        if path not in data_members:
            raise PackagingError(f"data.tar.gz is missing ./{path}")
        info = data_members[path]
        if info["dir"]:
            raise PackagingError(f"./{path} should be a regular file")
        if must_exec and (int(info["mode"]) & 0o111) != 0o111:
            raise PackagingError(f"./{path} must be executable (mode 0755)")

    for path, info in data_members.items():
        if (
            path.startswith("usr/lib/voxnote/app/")
            and path.endswith(".sh")
            and not info["dir"]
            and (int(info["mode"]) & 0o111) != 0o111
        ):
            raise PackagingError(f"./{path} must be executable (mode 0755)")

    return {
        "members": names,
        "control": fields,
        "installed_size_kb": installed_kb,
        "data_files": sorted(
            name for name, info in data_members.items() if not info["dir"]
        ),
    }


def build_deb_artifact(
    payload_zip: Path, version: str, dist_dir: Path
) -> Path:
    out = Path(dist_dir) / deb_name(version)
    build_deb(payload_zip, version, out)
    validate_deb(out, expected_version=version)
    return out


# ---------------------------------------------------------------------------
# PyInstaller setup exe
# ---------------------------------------------------------------------------
def exe_name(version: str) -> str:
    return f"{PACKAGE_NAME}-Setup-{version}.exe"


def make_version_info_text(version: str) -> str:
    parts = [int(part) for part in version.split(".")]
    while len(parts) < 4:
        parts.append(0)
    filevers = tuple(parts[:4])
    return f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={filevers},
    prodvers={filevers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
    ),
  kids=[
    StringFileInfo(
      [
      StringTable(
        '040904B0',
        [StringStruct('CompanyName', 'Rosti-dev'),
        StringStruct('FileDescription', 'VoxNote Setup'),
        StringStruct('FileVersion', '{version}'),
        StringStruct('InternalName', 'VoxNote-Setup'),
        StringStruct('OriginalFilename', 'VoxNote-Setup-{version}.exe'),
        StringStruct('ProductName', 'VoxNote'),
        StringStruct('ProductVersion', '{version}')])
      ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def venv_python(venv_dir: Path) -> Path:
    windows_python = Path(venv_dir) / "Scripts" / "python.exe"
    posix_python = Path(venv_dir) / "bin" / "python"
    if windows_python.is_file():
        return windows_python
    if posix_python.is_file():
        return posix_python
    return windows_python if os.name == "nt" else posix_python


def run_command(
    cmd: Sequence[str], cwd: Path = REPO_ROOT, description: str | None = None
) -> None:
    display = " ".join(str(part) for part in cmd)
    print(f"[build_release] $ {display}")
    try:
        result = subprocess.run(list(cmd), cwd=str(cwd))
    except OSError as exc:
        raise PackagingError(
            f"failed to start {description or cmd[0]}: {exc}"
        ) from exc
    if result.returncode != 0:
        raise PackagingError(
            f"{description or 'command'} failed with exit code {result.returncode}"
        )


def build_exe(
    payload_zip: Path, version: str, repo_root: Path = REPO_ROOT
) -> Path:
    """Build dist/VoxNote-Setup-<version>.exe with PyInstaller in build/venv."""
    repo_root = Path(repo_root)
    build_dir = repo_root / "build"
    dist_dir = repo_root / "dist"
    build_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)

    payload_zip = Path(payload_zip)
    if not payload_zip.is_file():
        raise PackagingError(f"payload zip not found: {payload_zip}")
    entry_script = repo_root / "packaging" / "windows" / "installer_entry.py"
    if not entry_script.is_file():
        raise PackagingError(f"installer entry script not found: {entry_script}")
    icon_path = repo_root / "assets" / "srs.ico"
    if not icon_path.is_file():
        raise PackagingError(f"icon not found: {icon_path}")

    pyinstaller_venv = build_dir / "pyinstaller-venv"
    pyinstaller_python = venv_python(pyinstaller_venv)
    if not pyinstaller_python.is_file():
        if pyinstaller_venv.exists():
            shutil.rmtree(pyinstaller_venv, ignore_errors=True)
        run_command(
            [sys.executable, "-m", "venv", str(pyinstaller_venv)],
            cwd=repo_root,
            description="creating PyInstaller venv",
        )
        pyinstaller_python = venv_python(pyinstaller_venv)
        if not pyinstaller_python.is_file():
            raise PackagingError(
                f"PyInstaller venv python not found at {pyinstaller_python}"
            )
        run_command(
            [
                str(pyinstaller_python),
                "-m",
                "pip",
                "install",
                "--upgrade",
                "pip",
                "--disable-pip-version-check",
            ],
            cwd=repo_root,
            description="upgrading pip in PyInstaller venv",
        )
        run_command(
            [
                str(pyinstaller_python),
                "-m",
                "pip",
                "install",
                "pyinstaller>=6.0,<7.0",
            ],
            cwd=repo_root,
            description="installing PyInstaller",
        )
    else:
        check = subprocess.run(
            [str(pyinstaller_python), "-c", "import PyInstaller"],
            cwd=str(repo_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if check.returncode != 0:
            run_command(
                [
                    str(pyinstaller_python),
                    "-m",
                    "pip",
                    "install",
                    "pyinstaller>=6.0,<7.0",
                ],
                cwd=repo_root,
                description="installing PyInstaller",
            )

    version_file = build_dir / "version_info.txt"
    version_file.write_text(
        make_version_info_text(version), encoding="utf-8", newline="\n"
    )

    exe_stem = f"{PACKAGE_NAME}-Setup-{version}"
    add_data = f"{payload_zip}{os.pathsep}."
    cmd = [
        str(pyinstaller_python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        exe_stem,
        "--icon",
        str(icon_path),
        "--version-file",
        str(version_file),
        "--add-data",
        add_data,
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir / "pyinstaller-work"),
        "--specpath",
        str(build_dir),
        str(entry_script),
    ]
    run_command(cmd, cwd=repo_root, description="PyInstaller build")

    suffix = ".exe" if os.name == "nt" else ""
    expected = dist_dir / f"{exe_stem}{suffix}"
    if not expected.is_file():
        raise PackagingError(f"PyInstaller did not produce {expected}")
    return expected


def build_exe_artifact(
    payload_zip: Path, version: str, repo_root: Path
) -> Path:
    return build_exe(payload_zip, version, repo_root)


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def format_sha256sums(dist_dir: Path, filenames: Sequence[str]) -> str:
    dist_dir = Path(dist_dir)
    lines: list[str] = []
    for name in sorted(set(filenames)):
        file_path = dist_dir / name
        if not file_path.is_file():
            raise PackagingError(f"cannot checksum missing file: {file_path}")
        lines.append(f"{sha256_file(file_path)}  {name}")
    return "\n".join(lines) + ("\n" if lines else "")


def write_sha256sums(dist_dir: Path, filenames: Sequence[str]) -> Path:
    out_path = Path(dist_dir) / "SHA256SUMS.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        format_sha256sums(dist_dir, filenames), encoding="utf-8", newline="\n"
    )
    return out_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build VoxNote release artifacts from a clean git commit.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  venv\\Scripts\\python.exe scripts\\build_release.py all\n"
            "  venv\\Scripts\\python.exe scripts\\build_release.py macos\n"
            "  venv\\Scripts\\python.exe scripts\\build_release.py all "
            "--include-apk path\\to\\VoxNote-1.0.apk\n"
        ),
    )
    parser.add_argument(
        "command",
        choices=["portable", "deb", "exe", "macos", "all"],
        help="artifact(s) to build",
    )
    parser.add_argument(
        "--include-apk",
        metavar="PATH",
        default=None,
        help="APK file to copy into dist/ and include in SHA256SUMS.txt (with 'all')",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    repo_root = REPO_ROOT
    try:
        version, head_sha = ensure_clean_repo(repo_root)
        apk_src: Path | None = None
        if args.include_apk:
            if args.command != "all":
                raise PackagingError(
                    "--include-apk is only supported with the 'all' command"
                )
            apk_src = Path(args.include_apk).expanduser()
            if not apk_src.is_file():
                raise PackagingError(f"APK not found: {apk_src}")

        dist_dir = repo_root / "dist"
        build_dir = repo_root / "build"
        dist_dir.mkdir(parents=True, exist_ok=True)
        build_dir.mkdir(parents=True, exist_ok=True)
        payload_zip = build_dir / "payload.zip"

        print(f"[build_release] VoxNote {version} (HEAD {head_sha})")
        print(f"[build_release] Creating payload from tracked HEAD files -> {payload_zip}")
        build_payload_zip(repo_root, payload_zip)

        built: list[Path] = []
        if args.command in ("portable", "all"):
            out = build_portable_artifact(payload_zip, version, dist_dir)
            print(f"[build_release] Built {out.name} ({out.stat().st_size} bytes)")
            built.append(out)
        if args.command in ("deb", "all"):
            out = build_deb_artifact(payload_zip, version, dist_dir)
            info = validate_deb(out, expected_version=version)
            print(
                f"[build_release] Built {out.name} ({out.stat().st_size} bytes; "
                f"Installed-Size {info['installed_size_kb']} KB; "
                f"{len(info['data_files'])} data files)"
            )
            built.append(out)
        if args.command in ("exe", "all"):
            out = build_exe_artifact(payload_zip, version, repo_root)
            print(f"[build_release] Built {out.name} ({out.stat().st_size} bytes)")
            built.append(out)
        if args.command in ("macos", "all"):
            out = build_macos_artifact(payload_zip, version, dist_dir)
            print(f"[build_release] Built {out.name} ({out.stat().st_size} bytes)")
            built.append(out)

        if args.command == "all":
            filenames = [path.name for path in built]
            if apk_src is not None:
                apk_dest = dist_dir / apk_src.name
                if apk_src.resolve() != apk_dest.resolve():
                    shutil.copy2(apk_src, apk_dest)
                filenames.append(apk_dest.name)
                print(f"[build_release] Copied APK -> {apk_dest}")
            sums_path = write_sha256sums(dist_dir, filenames)
            print(f"[build_release] Wrote {sums_path.name}:")
            for line in format_sha256sums(dist_dir, filenames).splitlines():
                print(f"  {line}")

        print(f"[build_release] Done. HEAD {head_sha}")
        return 0
    except PackagingError as exc:
        print(f"[build_release] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
