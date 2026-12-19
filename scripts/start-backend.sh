#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR/backend"

UVICORN_BIN="uvicorn"
if [ -x "$ROOT_DIR/backend/.venv/bin/uvicorn" ]; then
  UVICORN_BIN="$ROOT_DIR/backend/.venv/bin/uvicorn"
fi

PORT_VAL="${PORT:-${BACKEND_PORT:-8000}}"
HOST_VAL="${BACKEND_HOST:-0.0.0.0}"

exec "$UVICORN_BIN" app.main:app --host "$HOST_VAL" --port "$PORT_VAL"
