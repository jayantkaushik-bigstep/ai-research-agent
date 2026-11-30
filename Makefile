BACKEND := backend
UV := uv run --project $(BACKEND)
COMPOSE := docker compose -f deploy/docker-compose.yml

.PHONY: help install up down migrate dev-api dev-worker lint format test check

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-10s %s\n", $$1, $$2}'

install: ## Install backend dependencies and the git pre-commit hooks
	cd $(BACKEND) && uv sync
	$(UV) pre-commit install

up: ## Start local Postgres + Redis and wait until both are healthy
	$(COMPOSE) up -d --wait

down: ## Stop local Postgres + Redis (data volumes are kept)
	$(COMPOSE) down

migrate: ## Apply database migrations (Alembic arrives with RP-4)
	cd $(BACKEND) && uv run alembic upgrade head

dev-api: ## Run the API with auto-reload on :8000 (app.main arrives with RP-22)
	cd $(BACKEND) && uv run uvicorn app.main:app --reload --port 8000

dev-worker: ## Run the arq worker (app.worker arrives with RP-20)
	cd $(BACKEND) && uv run arq app.worker.main.WorkerSettings

lint: ## Ruff lint + format check, and import boundary contracts
	cd $(BACKEND) && uv run ruff check . && uv run ruff format --check . && uv run lint-imports

format: ## Auto-fix lint issues and format the backend
	cd $(BACKEND) && uv run ruff check --fix . && uv run ruff format .

test: ## Run the backend test suite
	cd $(BACKEND) && uv run pytest

check: lint test ## Everything CI runs for the backend
