#!/usr/bin/env bash
# Starts DataPilot on http://127.0.0.1:5003 (waitress, this machine only).
#   bash scripts/unix/start.sh            # waitress (recommended)
#   bash scripts/unix/start.sh --dev      # Flask development server with auto-reload (loopback only)
#   PORT=5010 bash scripts/unix/start.sh  # another port
set -euo pipefail
cd "$(dirname "$0")/../.."
VENV_DIR="${VENV_DIR:-.venv}"
[ -x "$VENV_DIR/bin/python" ] || { echo "No environment at $VENV_DIR. Run: bash scripts/unix/setup.sh" >&2; exit 1; }
export PORT="${PORT:-5003}"
echo "DataPilot: http://127.0.0.1:$PORT  (Ctrl+C to stop)"
if [ "${1:-}" = "--dev" ]; then exec "$VENV_DIR/bin/python" app.py; else exec "$VENV_DIR/bin/python" serve.py; fi
