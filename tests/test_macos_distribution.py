"""Static checks for the macOS install/build/docs path.

These tests run on any platform (including the Windows dev box) and only
inspect script text, workflow YAML and packaging helpers. They never run
install_macos.sh or touch the network.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_build_release():
    path = ROOT / "scripts" / "build_release.py"
    spec = importlib.util.spec_from_file_location(
        "voxnote_build_release_macos", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build_release = _load_build_release()

INSTALL = (ROOT / "install_macos.sh").read_text(encoding="utf-8")
START = (ROOT / "start.command").read_text(encoding="utf-8")
REQ_MACOS = (ROOT / "requirements-macos.txt").read_text(encoding="utf-8")
REQ_CORE = (ROOT / "requirements.txt").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "macos-smoke.yml").read_text(
    encoding="utf-8"
)
README = (ROOT / "README.md").read_text(encoding="utf-8")
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# install_macos.sh
# ---------------------------------------------------------------------------
def test_install_macos_platform_and_arm64_gate():
    assert "set -euo pipefail" in INSTALL
    assert "uname -s" in INSTALL
    assert '"Darwin"' in INSTALL
    assert "uname -m" in INSTALL
    assert '"arm64"' in INSTALL
    assert (
        "Apple Silicon (arm64) required: torch>=2.6 has no macOS Intel wheels"
        in INSTALL
    )
    # Non-Darwin and non-arm64 exits happen before any installation.
    assert INSTALL.index("uname -s") < INSTALL.index("uname -m")
    assert INSTALL.index("uname -m") < INSTALL.index("requirements-macos.txt")


def test_install_macos_python_tk_and_ffmpeg_checks():
    assert "python3.12" in INSTALL
    assert "python3.11" in INSTALL
    assert "python3.10" in INSTALL
    assert "python3" in INSTALL
    assert "brew install python@3.12 python-tk@3.12" in INSTALL
    assert "import tkinter" in INSTALL
    assert "brew install python-tk@$PY_VER" in INSTALL
    assert "command -v ffmpeg" in INSTALL
    assert "/opt/homebrew/bin/ffmpeg" in INSTALL
    assert "/usr/local/bin/ffmpeg" in INSTALL
    assert "brew install ffmpeg" in INSTALL


def test_install_macos_venv_pip_and_models():
    assert "venv" in INSTALL
    assert "pip install --upgrade pip" in INSTALL
    assert "requirements-macos.txt" in INSTALL
    assert "requirements-api.txt" in INSTALL
    assert "scripts/download_models.py" in INSTALL
    assert "--models qwen" in INSTALL
    assert "downloads on first use" in INSTALL


def test_install_macos_parakeet_option():
    assert "--with-parakeet" in INSTALL
    assert "nemo_toolkit[asr]>=2.0,<3.0" in INSTALL
    assert (
        "Parakeet/NeMo failed to install; using Qwen (transformers) instead"
        in INSTALL
    )


def test_install_macos_app_bundle_layout_and_plist():
    assert 'APP_DIR="$HOME/Applications/VoxNote.app"' in INSTALL
    assert 'mkdir -p "$HOME/Applications"' in INSTALL
    assert "Contents/Info.plist" in INSTALL
    assert "Contents/MacOS/VoxNote" in INSTALL
    assert "chmod +x" in INSTALL

    plist_keys = [
        ("CFBundleName", "VoxNote"),
        ("CFBundleDisplayName", "VoxNote"),
        ("CFBundleIdentifier", "com.voxnote.desktop"),
        ("CFBundleExecutable", "VoxNote"),
        ("CFBundlePackageType", "APPL"),
        ("CFBundleShortVersionString", None),
        ("CFBundleVersion", None),
        ("LSMinimumSystemVersion", "12.0"),
        ("NSHighResolutionCapable", None),
        ("NSMicrophoneUsageDescription", None),
        ("NSLocalNetworkUsageDescription", None),
        ("NSAppleEventsUsageDescription", None),
        (
            "LSApplicationCategoryType",
            "public.app-category.productivity",
        ),
    ]
    for key, value in plist_keys:
        assert f"<key>{key}</key>" in INSTALL, key
        if value is not None:
            assert f"<string>{value}</string>" in INSTALL, (key, value)
    assert (
        "Connecting to the VoxNote host on your local network" in INSTALL
    )
    assert "<true/>" in INSTALL
    # Version comes from src/__init__.py.
    assert "src/__init__.py" in INSTALL
    assert "__version__" in INSTALL


def test_install_macos_app_stub_executes_project_venv():
    assert '#!/bin/bash' in INSTALL
    assert 'export PATH="/opt/homebrew/bin:/usr/local/bin:\\$PATH"' in INSTALL
    assert "cd $REPO_Q" in INSTALL
    assert "exec $VENV_PY_Q $LAUNCH_Q" in INSTALL
    assert "launch.pyw" in INSTALL
    assert "shell_quote" in INSTALL


def test_install_macos_final_permission_guidance():
    assert "Microphone" in INSTALL
    assert "Accessibility" in INSTALL
    assert "Input Monitoring" in INSTALL
    assert "BlackHole" in INSTALL
    assert "Tailscale" in INSTALL
    assert "open ~/Applications/VoxNote.app" in INSTALL


def test_install_macos_is_bash32_compatible_subset():
    # Bash 3.2 on macOS has no associative arrays or mapfile.
    for forbidden in ("declare -A", "mapfile", "readarray", "local -n"):
        assert forbidden not in INSTALL, forbidden


# ---------------------------------------------------------------------------
# start.command
# ---------------------------------------------------------------------------
def test_start_command_executes_venv_python():
    assert "#!/bin/bash" in START
    assert 'DIR="$(cd "$(dirname "$0")" && pwd)"' in START
    assert (
        'exec "$DIR/venv/bin/python" "$DIR/launch.pyw" "$@"' in START
    )
    assert "venv not found" in START
    assert "install_macos.sh" in START


# ---------------------------------------------------------------------------
# requirements-macos.txt
# ---------------------------------------------------------------------------
def test_requirements_macos_omits_nemo_and_keeps_core_pins():
    assert "nemo_toolkit" not in REQ_MACOS

    def deps(text: str) -> list[str]:
        return [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    core = [line for line in deps(REQ_CORE) if not line.startswith("nemo_toolkit")]
    macos = deps(REQ_MACOS)
    for line in core:
        assert line in macos, f"missing pinned core dependency: {line}"

    for expected in (
        "torch>=",
        "sounddevice>=",
        "pystray>=",
        "pynput>=",
        "transformers>=",
    ):
        assert any(line.startswith(expected) for line in macos), expected


def test_requirements_macos_has_pyobjc_and_header():
    for package in (
        "pyobjc-framework-Cocoa",
        "pyobjc-framework-Quartz",
        "pyobjc-framework-ApplicationServices",
    ):
        line = next(
            (ln for ln in REQ_MACOS.splitlines() if ln.startswith(package)),
            None,
        )
        assert line is not None, package
        assert ">=" in line and "<" not in line

    assert "Apple Silicon" in REQ_MACOS
    assert "torch>=2.6 has no macOS x86_64" in REQ_MACOS
    assert "--with-parakeet" in REQ_MACOS
    assert "Qwen" in REQ_MACOS
    assert "transformers" in REQ_MACOS


# ---------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------
def test_macos_smoke_workflow():
    assert "name: macos-smoke" in WORKFLOW
    assert "workflow_dispatch:" in WORKFLOW
    assert "runs-on: macos-14" in WORKFLOW
    assert "actions/checkout@v4" in WORKFLOW
    assert "actions/setup-python@v5" in WORKFLOW
    assert 'python-version: "3.12"' in WORKFLOW
    assert 'import tkinter, sys; print(sys.version)' in WORKFLOW
    assert (
        "python -m pip install -r requirements-macos.txt "
        "-r requirements-api.txt -r requirements-dev.txt"
    ) in WORKFLOW
    assert "import pystray, AppKit, Quartz, pynput, src.main" in WORKFLOW
    for test_file in (
        "tests/test_hotkey_darwin.py",
        "tests/test_tray_darwin.py",
        "tests/test_platform_macos.py",
        "tests/test_capture_macos.py",
        "tests/test_native_deps_macos.py",
        "tests/test_main_macos.py",
    ):
        assert test_file in WORKFLOW, test_file
    lowered = WORKFLOW.lower()
    assert "notar" not in lowered
    assert "codesign" not in lowered
    assert "signing" not in lowered


# ---------------------------------------------------------------------------
# build_release.py allowlist and macOS helpers
# ---------------------------------------------------------------------------
def test_build_release_allowlist_includes_macos_files():
    for name in (
        "install_macos.sh",
        "start.command",
        "requirements-macos.txt",
    ):
        assert name in build_release.ALLOWED_TOP_LEVEL_FILES


def test_build_release_macos_names_readme_and_modes():
    assert (
        build_release.macos_zip_name("1.0.0")
        == "VoxNote-1.0.0-macos-source.zip"
    )
    assert build_release.macos_top_name("1.0.0") == "VoxNote-1.0.0-macos"

    readme = build_release.macos_readme_text("1.0.0")
    for expected in (
        "Apple Silicon",
        "Intel",
        "macOS 12",
        "./install_macos.sh",
        "--with-parakeet",
        "./start.command",
        "Qwen",
        "BlackHole",
        "Tailscale",
        "~/Applications/VoxNote.app",
        "Accessibility",
        "Input Monitoring",
        "API_KEY",
    ):
        assert expected in readme, expected

    assert build_release._posix_zip_mode("install_macos.sh", 0) == 0o755
    assert build_release._posix_zip_mode("start.command", 0) == 0o755
    assert build_release._posix_zip_mode("launch.pyw", 0) == 0o644
    assert build_release._posix_zip_mode("tools/bin", 0o755) == 0o755


# ---------------------------------------------------------------------------
# Docs
# ---------------------------------------------------------------------------
def test_readme_macos_section_and_status():
    assert "### macOS (Apple Silicon)" in README
    assert "install_macos.sh" in README
    assert "start.command" in README
    assert "requirements-macos.txt" in README
    assert "Qwen" in README
    assert "BlackHole" in README
    assert "Tailscale" in README
    assert "Intel Macs are not supported" in README
    assert "no signed or notarized `.app`" in README
    assert "VoxNote-1.0.0-macos-source.zip" in README
    assert "ctrl+alt+f9" in README
    assert "Input Monitoring" in README
    assert "API_KEY=your-strong-token venv/bin/python run.py --api --host 0.0.0.0 --port 9000" in README
    # The old "Linux/macOS headless only" wording must be gone.
    assert "One-command setup (Linux/macOS)" not in README


def test_changelog_has_macos_entry():
    assert "## [Unreleased]" in CHANGELOG
    unreleased = CHANGELOG.split("## [1.0.0]", 1)[0]
    assert "macOS" in unreleased
    assert "install_macos.sh" in unreleased
    assert "requirements-macos.txt" in unreleased


# ---------------------------------------------------------------------------
# No em dashes in the new prose/scripts
# ---------------------------------------------------------------------------
def test_new_files_avoid_em_dashes():
    for name, text in (
        ("install_macos.sh", INSTALL),
        ("start.command", START),
        ("requirements-macos.txt", REQ_MACOS),
        ("macos-smoke.yml", WORKFLOW),
        ("README-MACOS.txt", build_release.macos_readme_text("1.0.0")),
    ):
        assert "\u2014" not in text, name


# ---------------------------------------------------------------------------
# Optional bash -n syntax check when bash is available
# ---------------------------------------------------------------------------
def _find_bash() -> str | None:
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(candidate).is_file():
                return candidate
        # Avoid the WSL stub in System32; it cannot parse a Windows path.
        return None
    return shutil.which("bash")


@pytest.mark.parametrize("script", ["install_macos.sh", "start.command"])
def test_shell_scripts_parse_with_bash_n(script):
    bash = _find_bash()
    if not bash:
        pytest.skip("bash not available")
    result = subprocess.run(
        [bash, "-n", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
