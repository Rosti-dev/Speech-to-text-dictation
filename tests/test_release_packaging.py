"""Fast unit tests for VoxNote release packaging helpers.

These tests never build the real .exe and never create release artifacts in
the repository dist/ folder; all outputs go to pytest's tmp_path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, relpath: str):
    path = ROOT / relpath
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


build_release = _load_module("voxnote_build_release", "scripts/build_release.py")
installer_entry = _load_module(
    "voxnote_installer_entry", "packaging/windows/installer_entry.py"
)


# ---------------------------------------------------------------------------
# Version parsing
# ---------------------------------------------------------------------------
def test_parse_version_from_source_text():
    assert build_release.parse_version_from_source(
        '"""VoxNote host."""\n\n__version__ = "1.0.0"\n'
    ) == "1.0.0"
    assert build_release.parse_version_from_source(
        "__version__: str = '2.3.4'\n"
    ) == "2.3.4"
    # Regex fallback for source that is not parseable Python.
    assert build_release.parse_version_from_source(
        "this is not python !!!\n__version__ = '3.4.5'\n"
    ) == "3.4.5"


def test_parse_version_rejects_missing_or_invalid():
    with pytest.raises(build_release.PackagingError):
        build_release.parse_version_from_source('"""No version here."""\n')
    with pytest.raises(build_release.PackagingError):
        build_release.parse_version_from_source('__version__ = "1.0"\n')
    with pytest.raises(build_release.PackagingError):
        build_release.parse_version_from_source("__version__ = 100\n")


# ---------------------------------------------------------------------------
# Payload allowlist filtering
# ---------------------------------------------------------------------------
def test_select_payload_paths_filters_to_allowlist():
    tracked = [
        ".gitignore",
        "launch.pyw",
        "run.py",
        "install.ps1",
        "install.sh",
        "install_macos.sh",
        "start.command",
        "install.bat",
        "uninstall.ps1",
        "requirements.txt",
        "requirements-macos.txt",
        "requirements-api.txt",
        "requirements-dev.txt",
        "config.example.yaml",
        "config.yaml",
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "src/__init__.py",
        "src/app.py",
        "scripts/download_models.py",
        "assets/srs.ico",
        "assets/.Archive/old-icon.png",
        "docs/guide.md",
        "android_app/app/build.gradle.kts",
        "ios/README.md",
        "tests/test_release_packaging.py",
        "venv/pyvenv.cfg",
        "models/parakeet/weights.bin",
        "packaging/windows/installer_entry.py",
    ]

    paths = build_release.select_payload_paths(tracked)

    included = {
        "launch.pyw",
        "run.py",
        "install.ps1",
        "install.sh",
        "install_macos.sh",
        "start.command",
        "install.bat",
        "uninstall.ps1",
        "requirements.txt",
        "requirements-macos.txt",
        "requirements-api.txt",
        "config.example.yaml",
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "src/__init__.py",
        "src/app.py",
        "scripts/download_models.py",
        "assets/srs.ico",
        "docs/guide.md",
    }
    assert set(paths) == included
    assert paths == sorted(paths)

    for excluded in (
        "android_app/app/build.gradle.kts",
        "ios/README.md",
        "tests/test_release_packaging.py",
        "venv/pyvenv.cfg",
        "models/parakeet/weights.bin",
        "config.yaml",
        "requirements-dev.txt",
        "assets/.Archive/old-icon.png",
        ".gitignore",
        "packaging/windows/installer_entry.py",
    ):
        assert excluded not in paths


def test_select_payload_paths_requires_key_files():
    with pytest.raises(build_release.PackagingError):
        build_release.select_payload_paths(["run.py", "requirements.txt", "src/__init__.py"])
    with pytest.raises(build_release.PackagingError):
        build_release.select_payload_paths(["launch.pyw", "requirements.txt"])


# ---------------------------------------------------------------------------
# Portable zip
# ---------------------------------------------------------------------------
def test_write_portable_zip_layout_and_modes(tmp_path):
    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        info = zipfile.ZipInfo("launch.pyw")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "print('launch')\n")

        info = zipfile.ZipInfo("install.sh")
        info.external_attr = 0o100755 << 16
        zf.writestr(info, "#!/usr/bin/env bash\necho hi\n")

        info = zipfile.ZipInfo("scripts/download_models.py")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "# downloader\n")

        # Missing external_attr must still become executable for .sh.
        zf.writestr(zipfile.ZipInfo("start.sh"), "#!/usr/bin/env bash\n")

        # .command files are forced executable too (macOS double-click launcher).
        zf.writestr(zipfile.ZipInfo("start.command"), "#!/bin/bash\n")

    out_zip = tmp_path / "VoxNote-1.0.0-portable.zip"
    build_release.write_portable_zip(payload, out_zip, "1.0.0")
    top = "VoxNote-1.0.0-portable"

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        files = [name for name in names if not name.endswith("/")]
        assert all(name == top + "/" or name.startswith(top + "/") for name in names)
        assert f"{top}/README-PORTABLE.txt" in files
        assert f"{top}/install-portable.bat" in files
        assert f"{top}/launch.pyw" in files
        assert f"{top}/install.sh" in files
        assert f"{top}/start.command" in files
        assert f"{top}/scripts/download_models.py" in files
        assert zf.read(f"{top}/launch.pyw") == b"print('launch')\n"

        readme = zf.read(f"{top}/README-PORTABLE.txt").decode("utf-8")
        assert "install-portable.bat" in readme
        assert "install.bat -Portable" in readme
        assert "launch.pyw" in readme
        assert "./install.sh" in readme
        assert "venv/bin/python run.py --api --host 127.0.0.1 --port 9000" in readme
        assert "Python 3.10" in readme
        assert "Cohere" in readme

        modes = {
            info.filename: (info.external_attr >> 16) & 0o777
            for info in zf.infolist()
            if not info.filename.endswith("/")
        }
        assert modes[f"{top}/install.sh"] & 0o111 == 0o111
        assert modes[f"{top}/start.sh"] & 0o111 == 0o111
        assert modes[f"{top}/start.command"] & 0o111 == 0o111
        assert modes[f"{top}/launch.pyw"] & 0o111 == 0
        assert modes[f"{top}/README-PORTABLE.txt"] & 0o111 == 0
        assert modes[f"{top}/install-portable.bat"] & 0o111 == 0

    file_list = build_release.validate_portable_zip(out_zip, "1.0.0")
    assert f"{top}/README-PORTABLE.txt" in file_list
    assert f"{top}/install-portable.bat" in file_list
    assert f"{top}/launch.pyw" in file_list


# ---------------------------------------------------------------------------
# macOS source zip
# ---------------------------------------------------------------------------
def test_write_macos_zip_layout_modes_and_readme(tmp_path):
    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        info = zipfile.ZipInfo("launch.pyw")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "print('launch')\n")

        # Missing external_attr must still become executable for .sh/.command.
        zf.writestr(zipfile.ZipInfo("install_macos.sh"), "#!/bin/bash\necho install\n")
        zf.writestr(zipfile.ZipInfo("start.command"), "#!/bin/bash\necho start\n")

        info = zipfile.ZipInfo("requirements-macos.txt")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "torch>=2.6.0,<3.0\n")

        info = zipfile.ZipInfo("scripts/download_models.py")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "# downloader\n")

    out_zip = tmp_path / "VoxNote-1.0.0-macos-source.zip"
    build_release.write_macos_zip(payload, out_zip, "1.0.0")
    top = "VoxNote-1.0.0-macos"

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        files = [name for name in names if not name.endswith("/")]
        assert all(name == top + "/" or name.startswith(top + "/") for name in names)
        assert f"{top}/README-MACOS.txt" in files
        assert f"{top}/install_macos.sh" in files
        assert f"{top}/start.command" in files
        assert f"{top}/requirements-macos.txt" in files
        assert f"{top}/launch.pyw" in files
        assert f"{top}/scripts/download_models.py" in files
        assert zf.read(f"{top}/launch.pyw") == b"print('launch')\n"

        readme = zf.read(f"{top}/README-MACOS.txt").decode("utf-8")
        assert "Apple Silicon" in readme
        assert "Intel" in readme
        assert "./install_macos.sh" in readme
        assert "--with-parakeet" in readme
        assert "./start.command" in readme
        assert "Qwen" in readme
        assert "BlackHole" in readme
        assert "Tailscale" in readme
        assert "~/Applications/VoxNote.app" in readme
        assert "Accessibility" in readme
        assert "Input Monitoring" in readme

        modes = {
            info.filename: (info.external_attr >> 16) & 0o777
            for info in zf.infolist()
            if not info.filename.endswith("/")
        }
        assert modes[f"{top}/install_macos.sh"] & 0o111 == 0o111
        assert modes[f"{top}/start.command"] & 0o111 == 0o111
        assert modes[f"{top}/launch.pyw"] & 0o111 == 0
        assert modes[f"{top}/requirements-macos.txt"] & 0o111 == 0
        assert modes[f"{top}/README-MACOS.txt"] & 0o111 == 0

    file_list = build_release.validate_macos_zip(out_zip, "1.0.0")
    assert f"{top}/README-MACOS.txt" in file_list
    assert f"{top}/install_macos.sh" in file_list
    assert f"{top}/start.command" in file_list
    assert f"{top}/requirements-macos.txt" in file_list


def test_validate_macos_zip_rejects_bad_layout(tmp_path):
    top = "VoxNote-1.0.0-macos"

    missing = tmp_path / "missing.zip"
    with zipfile.ZipFile(missing, "w") as zf:
        zf.writestr(f"{top}/README-MACOS.txt", "readme\n")
        zf.writestr(f"{top}/install_macos.sh", "#!/bin/bash\n")
        zf.writestr(f"{top}/requirements-macos.txt", "torch\n")
        zf.writestr(f"{top}/launch.pyw", "print('x')\n")
    with pytest.raises(build_release.PackagingError):
        build_release.validate_macos_zip(missing, "1.0.0")

    non_exec = tmp_path / "non-exec.zip"
    with zipfile.ZipFile(non_exec, "w") as zf:
        zf.writestr(f"{top}/README-MACOS.txt", "readme\n")
        info = zipfile.ZipInfo(f"{top}/install_macos.sh")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "#!/bin/bash\n")
        info = zipfile.ZipInfo(f"{top}/start.command")
        info.external_attr = 0o100644 << 16
        zf.writestr(info, "#!/bin/bash\n")
        zf.writestr(f"{top}/requirements-macos.txt", "torch\n")
        zf.writestr(f"{top}/launch.pyw", "print('x')\n")
    with pytest.raises(build_release.PackagingError):
        build_release.validate_macos_zip(non_exec, "1.0.0")

    outside = tmp_path / "outside.zip"
    with zipfile.ZipFile(outside, "w") as zf:
        zf.writestr("elsewhere/README-MACOS.txt", "readme\n")
        zf.writestr("elsewhere/install_macos.sh", "#!/bin/bash\n")
        zf.writestr("elsewhere/start.command", "#!/bin/bash\n")
        zf.writestr("elsewhere/requirements-macos.txt", "torch\n")
        zf.writestr("elsewhere/launch.pyw", "print('x')\n")
    with pytest.raises(build_release.PackagingError):
        build_release.validate_macos_zip(outside, "1.0.0")


def test_build_macos_artifact_and_sha256sums(tmp_path):
    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr("launch.pyw", "print('launch')\n")
        zf.writestr("install_macos.sh", "#!/bin/bash\necho install\n")
        zf.writestr("start.command", "#!/bin/bash\necho start\n")
        zf.writestr("requirements-macos.txt", "torch>=2.6.0,<3.0\n")

    dist = tmp_path / "dist"
    out = build_release.build_macos_artifact(payload, "1.0.0", dist)
    assert out.name == "VoxNote-1.0.0-macos-source.zip"
    assert out.is_file()

    portable = dist / "VoxNote-1.0.0-portable.zip"
    portable.write_bytes(b"portable-placeholder")
    names = [out.name, portable.name]
    sums = build_release.write_sha256sums(dist, names)
    lines = sums.read_text(encoding="utf-8").splitlines()
    assert lines == [
        f"{build_release.sha256_file(out)}  {out.name}",
        f"{hashlib.sha256(portable.read_bytes()).hexdigest()}  {portable.name}",
    ]


def test_build_parser_accepts_macos():
    args = build_release.build_parser().parse_args(["macos"])
    assert args.command == "macos"
    assert "macos" in build_release.build_parser().format_help()
    all_args = build_release.build_parser().parse_args(["all"])
    assert all_args.command == "all"


# ---------------------------------------------------------------------------
# Debian package writer / validator
# ---------------------------------------------------------------------------
def test_write_deb_structure_control_and_validation(tmp_path):
    app_files = [
        ("README.md", b"# VoxNote\n", 0o644),
        ("install.sh", b"#!/usr/bin/env bash\necho setup\n", 0o644),
        ("launch.pyw", b"# launch\n", 0o644),
        ("run.py", b"# run\n", 0o644),
    ]
    out_deb = tmp_path / "voxnote_1.0.0_all.deb"
    build_release.write_deb("1.0.0", app_files, out_deb, mtime=0)

    raw = out_deb.read_bytes()
    assert raw.startswith(b"!<arch>\n")
    members = build_release.parse_ar_archive(raw)
    assert [name for name, _data in members] == [
        "debian-binary",
        "control.tar.gz",
        "data.tar.gz",
    ]
    member_map = dict(members)
    assert member_map["debian-binary"] == b"2.0\n"

    control_members = build_release._read_tar_gz_members(
        member_map["control.tar.gz"]
    )
    assert "control" in control_members
    control_text = control_members["control"]["data"].decode("utf-8")
    fields = build_release.parse_control_fields(control_text)
    assert fields["Package"] == "voxnote"
    assert fields["Version"] == "1.0.0"
    assert fields["Architecture"] == "all"
    assert fields["Maintainer"] == (
        "Rosti-dev <79024699+Rosti-dev@users.noreply.github.com>"
    )
    assert fields["Section"] == "sound"
    assert fields["Priority"] == "optional"
    assert fields["Depends"] == (
        "python3 (>= 3.10), python3-venv, python3-pip, git, ffmpeg"
    )
    assert int(fields["Installed-Size"]) > 0
    assert fields["Homepage"] == (
        "https://github.com/Rosti-dev/Speech-to-text-dictation"
    )
    short_description = fields["Description"].splitlines()[0]
    assert short_description == (
        "VoxNote local speech-to-text dictation (headless API server)"
    )
    assert len(short_description) <= 80
    assert "@" not in fields["Maintainer"].replace(
        "79024699+Rosti-dev@users.noreply.github.com", ""
    )

    data_members = build_release._read_tar_gz_members(
        member_map["data.tar.gz"]
    )
    for name, info in data_members.items():
        assert info["uid"] == 0, name
        assert info["gid"] == 0, name

    app_prefix = "usr/lib/voxnote/app/"
    assert data_members[app_prefix + "install.sh"]["mode"] == 0o755
    assert data_members[app_prefix + "launch.pyw"]["mode"] == 0o644
    assert data_members[app_prefix + "README.md"]["data"] == b"# VoxNote\n"
    assert data_members["usr/bin/voxnote"]["mode"] == 0o755
    assert data_members["usr/bin/voxnote-setup"]["mode"] == 0o755

    setup_script = data_members["usr/bin/voxnote-setup"]["data"].decode("utf-8")
    assert "set -euo pipefail" in setup_script
    assert "voxnote --host 127.0.0.1 --port 9000" in setup_script
    assert '.voxnote-installed' in setup_script

    launcher_script = data_members["usr/bin/voxnote"]["data"].decode("utf-8")
    assert "Run 'voxnote-setup' once to finish setup." in launcher_script
    assert '--api "$@"' in launcher_script

    doc_readme = data_members["usr/share/doc/voxnote/README.md"]["data"]
    assert doc_readme == b"# VoxNote\n"
    copyright_text = data_members["usr/share/doc/voxnote/copyright"]["data"].decode(
        "utf-8"
    )
    assert "Polyform NonCommercial" in copyright_text
    assert "https://polyformproject.org/licenses/noncommercial/1.0.0" in copyright_text
    assert "https://github.com/Rosti-dev/Speech-to-text-dictation" in copyright_text

    summary = build_release.validate_deb(out_deb, expected_version="1.0.0")
    assert summary["control"]["Package"] == "voxnote"
    assert summary["installed_size_kb"] > 0
    assert "usr/bin/voxnote" in summary["data_files"]
    assert "usr/share/doc/voxnote/README.md" in summary["data_files"]


def test_validate_deb_rejects_wrong_version(tmp_path):
    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr("README.md", "# VoxNote\n")
        zf.writestr("install.sh", "#!/usr/bin/env bash\n")
    out_deb = tmp_path / "voxnote_1.0.0_all.deb"
    build_release.build_deb(payload, "1.0.0", out_deb)
    with pytest.raises(build_release.PackagingError):
        build_release.validate_deb(out_deb, expected_version="9.9.9")


# ---------------------------------------------------------------------------
# SHA256SUMS
# ---------------------------------------------------------------------------
def test_write_sha256sums_format_and_sorting(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "b.bin").write_bytes(b"beta")
    (dist / "a.txt").write_bytes(b"alpha")

    sums_path = build_release.write_sha256sums(dist, ["b.bin", "a.txt"])
    assert sums_path.name == "SHA256SUMS.txt"
    text = sums_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines == [
        f"{hashlib.sha256(b'alpha').hexdigest()}  a.txt",
        f"{hashlib.sha256(b'beta').hexdigest()}  b.bin",
    ]
    assert text.endswith("\n")

    with pytest.raises(build_release.PackagingError):
        build_release.write_sha256sums(dist, ["missing.bin"])


# ---------------------------------------------------------------------------
# installer_entry.py
# ---------------------------------------------------------------------------
def test_installer_entry_extract_only_preserves_existing_files(tmp_path):
    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr("launch.pyw", "print('launch')\n")
        zf.writestr("src/__init__.py", '"""VoxNote"""\n__version__ = "1.0.0"\n')
        info = zipfile.ZipInfo("install.sh")
        info.external_attr = 0o100755 << 16
        zf.writestr(info, "#!/usr/bin/env bash\necho ok\n")
        zf.writestr("scripts/download_models.py", "# models\n")

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    shutil.copy2(
        ROOT / "packaging" / "windows" / "installer_entry.py",
        bundle_dir / "installer_entry.py",
    )
    shutil.copy2(payload, bundle_dir / "payload.zip")

    target = tmp_path / "install-target"
    target.mkdir()
    (target / "config.yaml").write_text("user config\n", encoding="utf-8")
    (target / "launch.pyw").write_text("old launch\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(bundle_dir / "installer_entry.py"),
            "--extract-only",
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Extracted" in result.stdout
    assert (target / "launch.pyw").read_text(encoding="utf-8") == "print('launch')\n"
    assert (target / "src" / "__init__.py").is_file()
    assert (target / "install.sh").is_file()
    assert (target / "scripts" / "download_models.py").is_file()
    # Files not in the payload are never touched.
    assert (target / "config.yaml").read_text(encoding="utf-8") == "user config\n"


def test_installer_entry_rejects_path_traversal(tmp_path):
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escaped.txt", "nope")
    target = tmp_path / "out"
    with pytest.raises(installer_entry.InstallerError):
        installer_entry.extract_payload(evil, target)
    assert not (tmp_path / "escaped.txt").exists()


def test_installer_entry_flag_mapping(tmp_path):
    parser = installer_entry.build_parser()
    args = parser.parse_args(
        [
            "--skip-models",
            "--cpu",
            "--skip-shortcut",
            "--start-menu",
            "--portable",
            "--no-pause",
        ]
    )
    cmd = installer_entry.build_install_command("powershell.exe", tmp_path, args)
    assert cmd[:7] == [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(tmp_path / "install.ps1"),
        "-ProjectRoot",
    ]
    assert cmd[7] == str(tmp_path)
    assert cmd[8:] == [
        "-SkipModels",
        "-Cpu",
        "-SkipShortcut",
        "-StartMenu",
        "-Portable",
        "-NoPause",
    ]
