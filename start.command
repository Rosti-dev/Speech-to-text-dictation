#!/bin/bash
# VoxNote macOS launcher for the source install.
#
# Double-click in Finder (if executable) or run ./start.command from a
# terminal. Use the installed app at ~/Applications/VoxNote.app for the
# normal desktop launch; this wrapper starts the project venv directly.
#
# If macOS refuses to run it after unzipping, make it executable once:
#   chmod +x start.command

set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
if [ ! -x "$DIR/venv/bin/python" ]; then
    echo "VoxNote venv not found at $DIR/venv." >&2
    echo "Run ./install_macos.sh from the project folder first." >&2
    exit 1
fi

exec "$DIR/venv/bin/python" "$DIR/launch.pyw" "$@"
