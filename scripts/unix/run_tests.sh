#!/usr/bin/env bash
# Runs the test suite with the local model switched off (no Ollama needed; live-model tests are opt-in).
#   bash scripts/unix/run_tests.sh            # everything
#   bash scripts/unix/run_tests.sh -k mfa     # extra pytest arguments are passed through
set -euo pipefail
cd "$(dirname "$0")/../.."
VENV_DIR="${VENV_DIR:-.venv}"
[ -x "$VENV_DIR/bin/python" ] || { echo "No environment at $VENV_DIR. Run: bash scripts/unix/setup.sh" >&2; exit 1; }
export EMBEDDING_PROVIDER=local LLM_PROVIDER=none
exec "$VENV_DIR/bin/python" -m pytest -q -p no:cacheprovider tests "$@"
