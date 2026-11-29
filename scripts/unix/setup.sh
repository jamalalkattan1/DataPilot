#!/usr/bin/env bash
# DataPilot - Linux / macOS setup. Run from the DataPilot folder:   bash scripts/unix/setup.sh
#   PYTHON=python3.12 bash scripts/unix/setup.sh      # choose the interpreter
#   VENV_DIR=.venv-test bash scripts/unix/setup.sh    # install into another environment
# Creates (or reuses) the virtual environment, installs dependencies, and creates .env from .env.example with a random
# FLASK_SECRET_KEY (only if .env is missing; an existing .env is never modified). Nothing is sent anywhere except package
# downloads from PyPI.
set -euo pipefail
cd "$(dirname "$0")/../.."
VENV_DIR="${VENV_DIR:-.venv}"

pick_python() {
  if [ -n "${PYTHON:-}" ]; then echo "$PYTHON"; return; fi
  for c in python3.12 python3.11 python3.13 python3; do
    if command -v "$c" >/dev/null 2>&1; then echo "$c"; return; fi
  done
  echo ""
}

if [ -x "$VENV_DIR/bin/python" ]; then
  echo "Reusing existing environment $VENV_DIR ($("$VENV_DIR/bin/python" --version))"
else
  PY="$(pick_python)"
  [ -n "$PY" ] || { echo "SETUP FAILED: no Python 3 found. Install Python 3.12 (python.org, your package manager or Homebrew)." >&2; exit 1; }
  VER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  case "$VER" in
    3.11|3.12|3.13) ;;
    *) if [ "${ALLOW_UNSUPPORTED_PYTHON:-0}" != "1" ]; then
         echo "SETUP FAILED: Python $VER is outside the supported range 3.11-3.13 (set PYTHON=python3.12, or ALLOW_UNSUPPORTED_PYTHON=1)." >&2; exit 1
       fi ;;
  esac
  echo "Creating $VENV_DIR with $PY (Python $VER)"
  "$PY" -m venv "$VENV_DIR" || { echo "SETUP FAILED: python -m venv failed (on Debian/Ubuntu: sudo apt install python3-venv)." >&2; exit 1; }
fi

PIP_ARGS=(--retries 10 --timeout 60 --disable-pip-version-check)
"$VENV_DIR/bin/python" -m pip install "${PIP_ARGS[@]}" --upgrade pip || echo "pip self-upgrade failed (continuing)."
"$VENV_DIR/bin/python" -m pip install "${PIP_ARGS[@]}" -r requirements-dev.txt
"$VENV_DIR/bin/python" -c "import flask, sqlalchemy, jwt, waitress, numpy, sqlglot, segno, cryptography"
echo "Dependencies OK in $VENV_DIR ($("$VENV_DIR/bin/python" --version))"

if [ ! -f .env ]; then
  SECRET="$("$VENV_DIR/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))')"
  sed "s|^FLASK_SECRET_KEY=.*|FLASK_SECRET_KEY=$SECRET|" .env.example > .env
  chmod 600 .env
  echo "Created .env with a random FLASK_SECRET_KEY (readable only by you)."
else
  echo ".env already exists; left unchanged."
fi
echo
echo "Setup complete. Next:"
echo "  1. Install Ollama (https://ollama.com) and run:  ollama pull qwen2.5-coder:7b"
echo "  2. Check the local model:                      $VENV_DIR/bin/python scripts/check_llm.py"
echo "  3. Start DataPilot:                            bash scripts/unix/start.sh"
echo "  4. Open http://127.0.0.1:5003 and create your account (the first account becomes the workspace administrator)."
