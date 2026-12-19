PYTHON ?= python3
VENV := backend/.venv
VENV_PYTHON := $(VENV)/bin/python
VENV_PIP := $(VENV)/bin/pip
VENV_UVICORN := $(VENV)/bin/uvicorn
VENV_PYTEST := $(VENV)/bin/pytest

.PHONY: help env install install-backend install-frontend dev dev-backend dev-frontend worker build test test-backend test-frontend

help: ## Display available native (non-Docker) commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-18s\033[0m %s\n", $$1, $$2}'

env: ## Create .env from .env.example if not present
	@if [ ! -f .env ]; then cp .env.example .env && echo "Created .env from .env.example"; else echo ".env already exists"; fi

install-backend: ## Create backend/.venv and install Python dependencies
	@if [ ! -d "$(VENV)" ]; then $(PYTHON) -m venv "$(VENV)"; fi
	$(VENV_PIP) install --upgrade pip
	$(VENV_PIP) install -r backend/requirements.txt

install-frontend: ## Install frontend Node.js dependencies
	cd frontend && npm install

install: env install-backend install-frontend ## Install all backend and frontend dependencies

dev-backend: env ## Start the FastAPI backend locally with auto-reload
	cd backend && ../$(VENV_UVICORN) app.main:app --reload --host "$${BACKEND_HOST:-0.0.0.0}" --port "$${BACKEND_PORT:-8000}"

dev-frontend: ## Start the Vite React frontend development server
	cd frontend && npm run dev

dev: env ## Start both backend and frontend concurrently (Ctrl+C stops both)
	./scripts/dev.sh

worker: env ## Start standalone RQ worker (only needed when TASK_QUEUE_MODE=redis)
	cd backend && ../$(VENV_PYTHON) -m app.workers.run_worker

build: ## Build frontend for production and verify backend app import
	cd frontend && npm run build
	cd backend && ../$(VENV_PYTHON) -c "from app.main import app; print('Backend import OK:', app.title)"

test-backend: ## Run the backend pytest test suite natively
	cd backend && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ../$(VENV_PYTEST) -v

test-frontend: ## Run frontend TypeScript typecheck and unit tests
	cd frontend && npm run lint && npm test

test: test-backend test-frontend ## Run all backend and frontend tests
