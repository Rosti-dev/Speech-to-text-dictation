#!/usr/bin/env bash
# SpeechRecognitionSystem silent launcher (Linux / macOS).
#
# Single Unix entry point.  Runs ``launch.pyw`` in-process through
# the user's Python interpreter.  ``launch.pyw`` itself is the
# cross-platform launcher; this wrapper exists so existing
# documentation and .desktop shortcuts that point at ``start.sh``
# keep working.

set -e
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Prefer the project venv's interpreter (pinned working stack) so model
# loading never runs under a system Python with incompatible deps.
if [ -x "$PROJECT_ROOT/venv/bin/python" ]; then
    PY="$PROJECT_ROOT/venv/bin/python"
else
    PY="${PYTHON:-python3}"
fi
exec "$PY" "$PROJECT_ROOT/launch.pyw" "$@"