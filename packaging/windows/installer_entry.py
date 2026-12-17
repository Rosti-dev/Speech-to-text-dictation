#!/usr/bin/env python3
"""VoxNote Windows installer entry point for the PyInstaller one-file exe.

The PyInstaller bundle embeds build/payload.zip (added with
--add-data "build\\payload.zip;."). On launch this module extracts the
payload into a target folder (default %LOCALAPPDATA%\\Programs\\VoxNote),
then hand off to install.ps1 to create the venv, install dependencies,
download core models and register the uninstall entry.

Only the standard library is used: the exe builder does not need the
project's runtime dependencies.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PAYLOAD_NAME = "payload.zip"


class InstallerError(RuntimeError):
    """A user-facing installer failure."""


def default_install_dir() -> Path:
    """Return the default per-user install folder."""
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        base = Path(localappdata)
    else:
        base = Path.home() / "AppData" / "Local"
    return base / "Programs" / "VoxNote"


def bundled_payload_path() -> Path:
    """Return the path to the payload.zip bundled by PyInstaller."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / PAYLOAD_NAME


def safe_member_parts(name: str) -> list[str]:
    """Split a zip member name and reject absolute or traversal paths."""
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise InstallerError(f"Refusing to extract absolute path: {name}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise InstallerError(f"Refusing to extract path with '..': {name}")
    return parts


def extract_payload(payload_zip: Path, target_dir: Path) -> int:
    """Extract payload.zip into target_dir, overwriting code files only.

    Files not present in the payload (config.yaml, venv/, models/, runtime
    state) are never touched. Returns the number of extracted files.
    """
    payload_zip = Path(payload_zip)
    target_dir = Path(target_dir)
    if not payload_zip.is_file():
        raise InstallerError(f"Embedded payload not found: {payload_zip}")

    target_dir.mkdir(parents=True, exist_ok=True)
    root = target_dir.resolve()
    extracted = 0

    with zipfile.ZipFile(payload_zip, "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = safe_member_parts(info.filename)
            if not parts:
                continue
            dest = root.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest.parent.resolve().relative_to(root)
            except ValueError as exc:
                raise InstallerError(
                    f"Refusing to extract outside target directory: {info.filename}"
                ) from exc

            if dest.is_symlink():
                # Replace a pre-existing symlink instead of writing through it.
                try:
                    dest.unlink()
                except OSError:
                    pass

            with archive.open(info, "r") as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)

            mode = (info.external_attr >> 16) & 0o777
            try:
                if mode:
                    os.chmod(dest, mode)
                elif dest.suffix == ".sh":
                    os.chmod(dest, 0o755)
            except OSError:
                pass
            extracted += 1

    return extracted


def find_powershell() -> str | None:
    """Locate Windows PowerShell (preferred) or PowerShell 7."""
    for name in ("powershell", "pwsh"):
        path = shutil.which(name)
        if path:
            return path
    return None


def build_install_command(
    powershell: str, target_dir: Path, args: argparse.Namespace
) -> list[str]:
    """Build the install.ps1 command line for the forwarded installer flags."""
    cmd = [
        powershell,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(Path(target_dir) / "install.ps1"),
        "-ProjectRoot",
        str(Path(target_dir)),
    ]
    if args.skip_models:
        cmd.append("-SkipModels")
    if args.cpu:
        cmd.append("-Cpu")
    if args.skip_shortcut:
        cmd.append("-SkipShortcut")
    if args.start_menu:
        cmd.append("-StartMenu")
    if args.portable:
        cmd.append("-Portable")
    if args.no_pause:
        cmd.append("-NoPause")
    return cmd


def pause_if_interactive() -> None:
    """Pause before closing only when attached to an interactive console."""
    try:
        if sys.stdin.isatty() and sys.stdout.isatty():
            input("Press Enter to close...")
    except (EOFError, KeyboardInterrupt, OSError):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="VoxNote-Setup",
        description="VoxNote installer: extracts the bundled payload and runs install.ps1.",
    )
    parser.add_argument(
        "--dir",
        dest="target_dir",
        metavar="PATH",
        default=None,
        help="Install folder (default: %%LOCALAPPDATA%%\\Programs\\VoxNote)",
    )
    parser.add_argument(
        "--extract-only",
        dest="extract_only",
        metavar="DIR",
        default=None,
        help="Only extract the bundled payload into DIR and exit",
    )
    parser.add_argument(
        "--cpu",
        action="store_true",
        help="CPU-only setup (skip CUDA PyTorch)",
    )
    parser.add_argument(
        "--skip-models",
        action="store_true",
        help="Skip downloading the core models",
    )
    parser.add_argument(
        "--skip-shortcut",
        action="store_true",
        help="Do not create shortcuts",
    )
    parser.add_argument(
        "--start-menu",
        action="store_true",
        help="Also create a Start Menu shortcut",
    )
    parser.add_argument(
        "--portable",
        action="store_true",
        help="Portable mode: no install marker or uninstall registry entry",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Do not pause at the end",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    payload = bundled_payload_path()

    if args.extract_only:
        target = Path(os.path.expandvars(args.extract_only)).expanduser()
        try:
            target = target.resolve()
            count = extract_payload(payload, target)
        except (InstallerError, OSError, zipfile.BadZipFile) as exc:
            print(f"VoxNote Setup: ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Extracted {count} file(s) to {target}")
        return 0

    target_raw = args.target_dir if args.target_dir else str(default_install_dir())
    target = Path(os.path.expandvars(target_raw)).expanduser()
    try:
        target = target.resolve()
        count = extract_payload(payload, target)
    except (InstallerError, OSError, zipfile.BadZipFile) as exc:
        print(f"VoxNote Setup: ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Extracted {count} file(s) to {target}")

    install_script = target / "install.ps1"
    if not install_script.is_file():
        print(
            f"VoxNote Setup: ERROR: install.ps1 not found in the extracted payload ({install_script}).",
            file=sys.stderr,
        )
        return 1

    powershell = find_powershell()
    if not powershell:
        print(
            "VoxNote Setup: ERROR: PowerShell was not found on PATH. "
            "Windows PowerShell 5.1 or PowerShell 7 is required.",
            file=sys.stderr,
        )
        return 1

    cmd = build_install_command(powershell, target, args)
    print("Running VoxNote installer...")
    try:
        result = subprocess.run(cmd, cwd=str(target))
    except OSError as exc:
        print(f"VoxNote Setup: ERROR: could not start PowerShell: {exc}", file=sys.stderr)
        return 1

    if result.returncode != 0 and not args.no_pause:
        pause_if_interactive()
    return int(result.returncode)


if __name__ == "__main__":
    sys.exit(main())
