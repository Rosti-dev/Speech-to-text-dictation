#!/usr/bin/env bash
# VoxNote Unix setup helper (source tree, portable zip and .deb payload).
#
# Creates venv/ with a supported Python (3.10-3.12), installs the Python
# dependencies, and downloads the core models. The Windows desktop tray UI
# is Windows-first; on Linux/macOS this prepares the headless API host.
#
# Usage:
#   ./install.sh [--project-root DIR] [--cpu] [--skip-deps] [--skip-models]
#   ./install.sh --help

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"
CPU_ONLY=0
SKIP_DEPS=0
SKIP_MODELS=0

usage() {
    cat <<'EOF'
VoxNote Unix setup helper

Usage: ./install.sh [options]

Options:
  --project-root DIR   VoxNote folder to set up (default: folder of this script)
  --cpu                Force CPU-only setup (skip CUDA PyTorch, download models CPU-only)
  --skip-deps          Do not install/upgrade Python dependencies
  --skip-models        Do not download the core models (moonshine, parakeet)
  -h, --help           Show this help text

Requires Python 3.10, 3.11 or 3.12 (3.12 is preferred).
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --project-root)
            if [[ $# -lt 2 ]]; then
                echo "[VoxNote] ERROR: --project-root requires a directory." >&2
                exit 2
            fi
            PROJECT_ROOT="$2"
            shift 2
            ;;
        --cpu)
            CPU_ONLY=1
            shift
            ;;
        --skip-deps)
            SKIP_DEPS=1
            shift
            ;;
        --skip-models)
            SKIP_MODELS=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[VoxNote] ERROR: unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ ! -d "$PROJECT_ROOT" ]]; then
    echo "[VoxNote] ERROR: project folder not found: $PROJECT_ROOT" >&2
    exit 2
fi
PROJECT_ROOT="$(cd "$PROJECT_ROOT" && pwd)"
cd "$PROJECT_ROOT"

if [[ ! -f "$PROJECT_ROOT/launch.pyw" || ! -f "$PROJECT_ROOT/requirements.txt" || ! -f "$PROJECT_ROOT/src/__init__.py" ]]; then
    echo "[VoxNote] ERROR: $PROJECT_ROOT does not look like a VoxNote source or portable folder." >&2
    echo "[VoxNote] Missing launch.pyw, requirements.txt or src/__init__.py." >&2
    exit 1
fi

echo ""
echo "============================================================"
echo " VoxNote Unix Setup"
echo "============================================================"
echo "Project folder: $PROJECT_ROOT"
echo ""

# ---------------------------------------------------------------------------
# Locate a supported Python (3.10-3.12; prefer 3.12).
# ---------------------------------------------------------------------------
PYTHON_BIN=""
PYTHON_VERSION=""

find_python() {
    local candidate resolved version
    for candidate in python3.12 python3.11 python3.10 python3; do
        resolved="$(command -v "$candidate" 2>/dev/null || true)"
        if [[ -z "$resolved" ]]; then
            continue
        fi
        version="$("$resolved" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
        if [[ -z "$version" ]]; then
            echo "[VoxNote] Skipping $candidate: could not query Python version." >&2
            continue
        fi
        case "$version" in
            3.10|3.11|3.12)
                PYTHON_BIN="$resolved"
                PYTHON_VERSION="$version"
                return 0
                ;;
            *)
                echo "[VoxNote] Skipping $candidate (Python $version); VoxNote needs Python 3.10-3.12." >&2
                ;;
        esac
    done
    return 1
}

if ! find_python; then
    echo "[VoxNote] ERROR: Python 3.10-3.12 not found." >&2
    echo "[VoxNote] Install Python 3.12 (or 3.10/3.11) and make sure python3.12 (or python3) is on PATH." >&2
    exit 1
fi
echo "[VoxNote] Using Python $PYTHON_VERSION: $PYTHON_BIN"

# ---------------------------------------------------------------------------
# Create the virtual environment if needed.
# ---------------------------------------------------------------------------
VENV_DIR="$PROJECT_ROOT/venv"
VENV_PY="$VENV_DIR/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
    echo "[VoxNote] Creating virtual environment at $VENV_DIR ..."
    if ! "$PYTHON_BIN" -m venv "$VENV_DIR"; then
        echo "[VoxNote] ERROR: could not create virtual environment at $VENV_DIR." >&2
        exit 1
    fi
fi
if [[ ! -x "$VENV_PY" ]]; then
    echo "[VoxNote] ERROR: virtual environment python not found at $VENV_PY." >&2
    exit 1
fi

run_pip() {
    local description="$1"
    shift
    if ! "$VENV_PY" -m pip "$@"; then
        echo "[VoxNote] ERROR: pip failed while ${description}." >&2
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# Install dependencies.
# ---------------------------------------------------------------------------
if [[ "$SKIP_DEPS" -eq 0 ]]; then
    echo "[VoxNote] Upgrading pip..."
    run_pip "upgrading pip" install --upgrade pip --disable-pip-version-check

    if [[ "$CPU_ONLY" -eq 0 ]] && command -v nvidia-smi >/dev/null 2>&1; then
        echo "[VoxNote] NVIDIA GPU detected - installing CUDA-enabled PyTorch (cu124) first..."
        run_pip "installing CUDA PyTorch" install torch torchaudio --index-url https://download.pytorch.org/whl/cu124
    fi

    if [[ ! -f "$PROJECT_ROOT/requirements-api.txt" ]]; then
        echo "[VoxNote] ERROR: requirements-api.txt not found in $PROJECT_ROOT." >&2
        exit 1
    fi
    echo "[VoxNote] Installing Python dependencies (this can take several minutes)..."
    run_pip "installing requirements" install -r "$PROJECT_ROOT/requirements.txt" -r "$PROJECT_ROOT/requirements-api.txt"
    echo "[VoxNote] Python dependencies installed."
else
    echo "[VoxNote] Skipping dependency installation (--skip-deps)."
fi

# ---------------------------------------------------------------------------
# Download core models (non-fatal) and check ffmpeg.
# ---------------------------------------------------------------------------
if [[ "$SKIP_MODELS" -eq 0 ]]; then
    if [[ -f "$PROJECT_ROOT/scripts/download_models.py" ]]; then
        echo "[VoxNote] Downloading core models (moonshine, parakeet; about 1.7 GB)..."
        model_args=(--models moonshine parakeet)
        if [[ "$CPU_ONLY" -eq 1 ]]; then
            model_args+=(--cpu-only)
        fi
        if ! "$VENV_PY" "$PROJECT_ROOT/scripts/download_models.py" "${model_args[@]}"; then
            echo "" >&2
            echo "[VoxNote] WARNING: model download did not complete. Continuing anyway." >&2
            echo "[VoxNote] Retry later with: venv/bin/python scripts/download_models.py --models moonshine parakeet" >&2
            echo "[VoxNote] VoxNote also downloads core models automatically on first use." >&2
            echo "" >&2
        else
            echo "[VoxNote] Core models downloaded."
        fi
    else
        echo "[VoxNote] WARNING: scripts/download_models.py not found; skipping model download." >&2
    fi
else
    echo "[VoxNote] Skipping model download (--skip-models). Models will download on first use."
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "[VoxNote] WARNING: ffmpeg was not found on PATH; video and MP3 containers need it for transcription." >&2
fi

# ---------------------------------------------------------------------------
# Next steps.
# ---------------------------------------------------------------------------
echo ""
echo "============================================================"
echo " VoxNote setup complete"
echo "============================================================"
echo "Install folder: $PROJECT_ROOT"
echo ""
echo "Next steps:"
echo "  Windows desktop UI: start.bat or launch.pyw"
echo "  Note: the desktop tray UI is Windows-first. On Linux/macOS use the headless API host:"
echo "    venv/bin/python run.py --api --host 127.0.0.1 --port 9000"
echo ""
