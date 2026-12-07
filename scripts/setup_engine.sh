#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PIPELINE_PYTHON:-$APP_ROOT/.venv/bin/python}"

if [[ ! -x "$PYTHON" ]]; then
  printf 'Pipeline Python not found: %s\n' "$PYTHON" >&2
  exit 1
fi

exec "$PYTHON" -B "$APP_ROOT/scripts/setup_engine.py" "$@"
