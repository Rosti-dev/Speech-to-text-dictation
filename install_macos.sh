#!/bin/bash
# VoxNote macOS (Apple Silicon) setup helper.
#
# Creates venv/ with a supported Python (3.10-3.12), installs the macOS
# Python dependencies (Qwen/transformers by default, optional NeMo via
# --with-parakeet), downloads the default Qwen model, and creates a
# double-clickable ~/Applications/VoxNote.app wrapper.
#
# Apple Silicon (arm64) only: torch>=2.6 has no macOS Intel (x86_64) wheels.
#
# Usage:
#   ./install_macos.sh [--with-parakeet]
#   ./install_macos.sh --help

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"
WITH_PARAKEET=0

usage() {
    cat <<'EOF'
VoxNote macOS (Apple Silicon) setup

Usage: ./install_macos.sh [options]

Options:
  --with-parakeet   Also install the optional NeMo/Parakeet stack
                    (experimental on macOS; Qwen via transformers is the
                    default working model and is used if NeMo fails).
  -h, --help        Show this help text

Requires macOS 12+ on Apple Silicon (arm64) with Python 3.10-3.12 and
Tkinter (for example: brew install python@3.12 python-tk@3.12).
EOF
}

if [ "$#" -gt 0 ]; then
    for arg in "$@"; do
        case "$arg" in
            --with-parakeet)
                WITH_PARAKEET=1
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                echo "[VoxNote] ERROR: unknown option: $arg" >&2
                usage >&2
                exit 2
                ;;
        esac
    done
fi

if [ "$(uname -s)" != "Darwin" ]; then
    echo "[VoxNote] ERROR: install_macos.sh is for macOS (Darwin) only." >&2
    exit 1
fi

if [ "$(uname -m)" != "arm64" ]; then
    echo "[VoxNote] ERROR: Apple Silicon (arm64) required: torch>=2.6 has no macOS Intel wheels." >&2
    exit 1
fi

if [ -z "${HOME:-}" ]; then
    echo "[VoxNote] ERROR: HOME is not set." >&2
    exit 1
fi

if [ ! -f "$PROJECT_ROOT/requirements-macos.txt" ]; then
    echo "[VoxNote] ERROR: $PROJECT_ROOT/requirements-macos.txt not found; run this script from the VoxNote source folder." >&2
    exit 1
fi

echo ""
echo "============================================================"
echo " VoxNote macOS Setup (Apple Silicon)"
echo "============================================================"
echo "Project folder: $PROJECT_ROOT"
echo ""

# --- Python 3.10-3.12 ------------------------------------------------------
PY=""
for cand in python3.12 python3.11 python3.10; do
    if command -v "$cand" >/dev/null 2>&1; then
        PY="$(command -v "$cand")"
        break
    fi
done
if [ -z "$PY" ] && command -v python3 >/dev/null 2>&1; then
    PY="$(command -v python3)"
fi

if [ -z "$PY" ]; then
    echo "[VoxNote] ERROR: Python 3.10, 3.11 or 3.12 was not found on PATH." >&2
    echo "[VoxNote] Install it with Homebrew, then re-run ./install_macos.sh:" >&2
    echo "    brew install python@3.12 python-tk@3.12" >&2
    exit 1
fi

PY_VER="$("$PY" -c 'import sys; print("%d.%d" % (sys.version_info[0], sys.version_info[1]))')"
case "$PY_VER" in
    3.10|3.11|3.12)
        ;;
    *)
        echo "[VoxNote] ERROR: unsupported Python version $PY_VER ($PY); Python 3.10-3.12 is required." >&2
        echo "[VoxNote] Install Python 3.12 with Homebrew, then re-run ./install_macos.sh:" >&2
        echo "    brew install python@3.12 python-tk@3.12" >&2
        exit 1
        ;;
esac
echo "[VoxNote] Using Python $PY_VER at $PY"

# Tk is required for the desktop dialogs (settings, hotkeys, pairing).
if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "[VoxNote] ERROR: Tkinter is not available for Python $PY_VER." >&2
    echo "[VoxNote] Install it with Homebrew, then re-run ./install_macos.sh:" >&2
    echo "    brew install python-tk@$PY_VER" >&2
    exit 1
fi

# --- ffmpeg (optional) -----------------------------------------------------
FFMPEG_FOUND=0
if command -v ffmpeg >/dev/null 2>&1; then
    FFMPEG_FOUND=1
elif [ -x /opt/homebrew/bin/ffmpeg ] || [ -x /usr/local/bin/ffmpeg ]; then
    FFMPEG_FOUND=1
fi
if [ "$FFMPEG_FOUND" -ne 1 ]; then
    echo "[VoxNote] WARNING: ffmpeg was not found. Transcribing media files needs it:" >&2
    echo "    brew install ffmpeg" >&2
    echo "[VoxNote] Continuing without ffmpeg." >&2
fi

# --- Virtual environment and dependencies ----------------------------------
VENV_DIR="$PROJECT_ROOT/venv"
VENV_PY="$VENV_DIR/bin/python"
if [ ! -x "$VENV_PY" ]; then
    echo "[VoxNote] Creating virtual environment at $VENV_DIR"
    "$PY" -m venv "$VENV_DIR"
fi
if [ ! -x "$VENV_PY" ]; then
    echo "[VoxNote] ERROR: virtual environment python not found at $VENV_PY" >&2
    exit 1
fi

echo "[VoxNote] Upgrading pip..."
"$VENV_PY" -m pip install --upgrade pip

echo "[VoxNote] Installing macOS dependencies (Qwen/transformers default)..."
"$VENV_PY" -m pip install -r "$PROJECT_ROOT/requirements-macos.txt" -r "$PROJECT_ROOT/requirements-api.txt"

if [ "$WITH_PARAKEET" -eq 1 ]; then
    echo "[VoxNote] Installing optional NeMo/Parakeet dependencies (experimental on macOS)..."
    if ! "$VENV_PY" -m pip install 'nemo_toolkit[asr]>=2.0,<3.0'; then
        echo "[VoxNote] WARNING: Parakeet/NeMo failed to install; using Qwen (transformers) instead" >&2
    fi
fi

# --- Default model (Qwen) --------------------------------------------------
echo "[VoxNote] Downloading the default Qwen model (it also downloads on first use if skipped)..."
if ! "$VENV_PY" "$PROJECT_ROOT/scripts/download_models.py" --models qwen; then
    echo "[VoxNote] WARNING: Qwen model download failed; the model downloads on first use." >&2
fi

# --- ~/Applications/VoxNote.app wrapper ------------------------------------
VERSION="$(awk -F'"' '/^__version__/ {print $2; exit}' "$PROJECT_ROOT/src/__init__.py" 2>/dev/null || true)"
if [ -z "$VERSION" ]; then
    VERSION="0.0.0"
fi

shell_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

APP_DIR="$HOME/Applications/VoxNote.app"
mkdir -p "$HOME/Applications"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS"

echo "[VoxNote] Creating $APP_DIR"

cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>VoxNote</string>
    <key>CFBundleDisplayName</key>
    <string>VoxNote</string>
    <key>CFBundleIdentifier</key>
    <string>com.voxnote.desktop</string>
    <key>CFBundleExecutable</key>
    <string>VoxNote</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSMicrophoneUsageDescription</key>
    <string>VoxNote records audio from the microphone for local dictation.</string>
    <key>NSLocalNetworkUsageDescription</key>
    <string>Connecting to the VoxNote host on your local network.</string>
    <key>NSAppleEventsUsageDescription</key>
    <string>VoxNote uses Apple Events for opening the logs folder / notifications.</string>
    <key>LSApplicationCategoryType</key>
    <string>public.app-category.productivity</string>
</dict>
</plist>
EOF

REPO_Q="$(shell_quote "$PROJECT_ROOT")"
VENV_PY_Q="$(shell_quote "$VENV_PY")"
LAUNCH_Q="$(shell_quote "$PROJECT_ROOT/launch.pyw")"

cat > "$APP_DIR/Contents/MacOS/VoxNote" <<EOF
#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$PATH"
cd $REPO_Q
exec $VENV_PY_Q $LAUNCH_Q "\$@"
EOF
chmod +x "$APP_DIR/Contents/MacOS/VoxNote"

# Keep the repo launchers executable when unpacked from a plain zip.
if [ -f "$PROJECT_ROOT/start.command" ]; then
    chmod +x "$PROJECT_ROOT/start.command" || true
fi
if [ -f "$PROJECT_ROOT/install_macos.sh" ]; then
    chmod +x "$PROJECT_ROOT/install_macos.sh" || true
fi

echo ""
echo "============================================================"
echo " VoxNote macOS setup complete"
echo "============================================================"
echo ""
echo " Start the app:"
echo "   open ~/Applications/VoxNote.app"
echo "   (or run ./start.command from the source folder)"
echo ""
echo " First run - grant these permissions in System Settings > Privacy & Security:"
echo "   - Microphone (dictation)"
echo "   - Accessibility and Input Monitoring (global hotkeys and paste)"
echo "   - Allow the Local Network / firewall prompt if macOS asks"
echo ""
echo " System audio capture (optional): install a virtual loopback device such"
echo " as BlackHole, then select it as the system-audio input in the menu."
echo ""
echo " Default model: Qwen (transformers, CPU). Parakeet/NeMo is optional and"
echo " experimental on macOS (./install_macos.sh --with-parakeet)."
echo ""
echo " LAN / Tailscale host: start the app, enable Host API Server in the tray,"
echo " choose Pair New Device... and enter the Mac's LAN or 100.x Tailscale"
echo " address on the phone."
echo ""
