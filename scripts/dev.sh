#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "Created .env from .env.example"
fi

if [ ! -x "backend/.venv/bin/uvicorn" ]; then
  echo "Backend virtual environment missing. Run 'make install' first." >&2
  exit 1
fi

if [ ! -d "frontend/node_modules" ]; then
  echo "Frontend dependencies missing. Run 'make install' first." >&2
  exit 1
fi

BACKEND_PORT_VAL="$(grep -E '^BACKEND_PORT=' .env | tail -n 1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
BACKEND_PORT_VAL="${BACKEND_PORT_VAL:-8000}"
BACKEND_HOST_VAL="$(grep -E '^BACKEND_HOST=' .env | tail -n 1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
BACKEND_HOST_VAL="${BACKEND_HOST_VAL:-0.0.0.0}"

cleanup() {
  trap - INT TERM EXIT
  echo ""
  echo "Stopping backend and frontend..."
  kill 0 2>/dev/null || true
}
trap cleanup INT TERM EXIT

echo "Starting FastAPI backend on http://localhost:${BACKEND_PORT_VAL} ..."
(
  cd "$ROOT_DIR/backend"
  exec "$ROOT_DIR/backend/.venv/bin/uvicorn" app.main:app \
    --reload \
    --host "$BACKEND_HOST_VAL" \
    --port "$BACKEND_PORT_VAL"
) &

echo "Starting Vite frontend ..."
(
  cd "$ROOT_DIR/frontend"
  exec npm run dev
) &

wait
