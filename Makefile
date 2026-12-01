BACKEND := backend
WEB := web
UV := uv run --project $(BACKEND)
COMPOSE := docker compose -f deploy/docker-compose.yml

# Throwaway Postgres + pgvector for the DB tests. Separate from the dev database, and bound to
# localhost on a high port so it doesn't clash with other local Postgres instances.
TEST_DB_CONTAINER := researchpilot-test-db
TEST_DB_PORT ?= 55433
TEST_DATABASE_URL ?= postgresql+psycopg://researchpilot:researchpilot@127.0.0.1:$(TEST_DB_PORT)/researchpilot_test

.PHONY: help install up down migrate dev-api dev-worker dev-web lint format test check test-db test-db-down

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-12s %s\n", $$1, $$2}'

install: ## Install backend + web dependencies and the git pre-commit hooks
	cd $(BACKEND) && uv sync
	$(UV) pre-commit install
	cd $(WEB) && npm ci

up: ## Start local Postgres + Redis and wait until both are healthy
	$(COMPOSE) up -d --wait

down: ## Stop local Postgres + Redis (data volumes are kept)
	$(COMPOSE) down

# The whole app in containers (RP-53): Postgres, Redis, the API (migrates, then reloads on edits)
# the arq worker (RP-20) and the Vite dev server. Development only.
STACK := $(COMPOSE) --profile app --profile worker

.PHONY: stack stack-down logs

stack: ## Build and start the full dev stack (API :8000, web :5173) and wait until healthy
	@test -f .env || { echo "Missing .env: run cp .env.example .env first"; exit 1; }
	$(COMPOSE) --profile app up -d --build --wait

stack-down: ## Stop the full dev stack (data volumes are kept)
	$(STACK) down

logs: ## Follow the dev stack logs (make logs SERVICE=api for one)
	$(STACK) logs -f $(SERVICE)

migrate: ## Apply database migrations to the dev database (needs `make up`)
	cd $(BACKEND) && uv run alembic upgrade head

# SSE streams never end by themselves, so shutdown and --reload wait at most 3 s for them.
# --loop app.winloop:loop_factory: uvicorn's own loop choice ignores the asyncio event loop
# policy and picks ProactorEventLoop outright on native Windows, which psycopg3's async mode
# refuses (RP-55); the custom factory defers to uvicorn's normal pick on every other platform.
dev-api: ## Run the API with auto-reload on :8000 (needs `make up`)
	cd $(BACKEND) && uv run uvicorn app.main:app --reload --port 8000 --timeout-graceful-shutdown 3 --loop app.winloop:loop_factory

dev-worker: ## Run the arq worker (needs `make up`; restart it to pick up code changes)
	cd $(BACKEND) && uv run arq app.worker.main.WorkerSettings

dev-web: ## Run the Vite dev server on :5173, proxying /api to the API (needs `make install`)
	cd $(WEB) && npm run dev

lint: ## Ruff lint + format check, and import boundary contracts
	cd $(BACKEND) && uv run ruff check . && uv run ruff format --check . && uv run lint-imports

format: ## Format and auto-fix lint issues in the backend
	cd $(BACKEND) && uv run ruff format . && uv run ruff check --fix .

test: ## Run the backend test suite (needs `make test-deps` first)
	cd $(BACKEND) && TEST_DATABASE_URL=$(TEST_DATABASE_URL) TEST_REDIS_URL=$(TEST_REDIS_URL) uv run pytest

test-db: ## Start the throwaway test database (Postgres 16 + pgvector) on TEST_DB_PORT
	@docker start $(TEST_DB_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(TEST_DB_CONTAINER) \
		-e POSTGRES_USER=researchpilot -e POSTGRES_PASSWORD=researchpilot \
		-e POSTGRES_DB=researchpilot_test -p 127.0.0.1:$(TEST_DB_PORT):5432 pgvector/pgvector:pg16
	@until docker exec $(TEST_DB_CONTAINER) pg_isready -U researchpilot -d researchpilot_test >/dev/null 2>&1; do sleep 1; done
	@echo "Test database ready on 127.0.0.1:$(TEST_DB_PORT)"

test-db-down: ## Remove the test database container
	docker rm -f $(TEST_DB_CONTAINER)

check: lint test ## Everything CI runs for the backend

# Throwaway Redis for the rate-limiter tests (RP-5). Tests only touch random-prefixed keys.
TEST_REDIS_CONTAINER := researchpilot-test-redis
TEST_REDIS_PORT ?= 56379
TEST_REDIS_URL ?= redis://127.0.0.1:$(TEST_REDIS_PORT)/0

.PHONY: test-redis test-redis-down test-deps

test-redis: ## Start the throwaway test Redis on TEST_REDIS_PORT
	@docker start $(TEST_REDIS_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(TEST_REDIS_CONTAINER) \
		-p 127.0.0.1:$(TEST_REDIS_PORT):6379 redis:7
	@until docker exec $(TEST_REDIS_CONTAINER) redis-cli ping >/dev/null 2>&1; do sleep 1; done
	@echo "Test Redis ready on 127.0.0.1:$(TEST_REDIS_PORT)"

test-redis-down: ## Remove the test Redis container
	docker rm -f $(TEST_REDIS_CONTAINER)

test-deps: test-db test-redis ## Start everything the tests need (test Postgres + Redis)

.PHONY: embedding-model

embedding-model: ## Download the embedding model (bge-small, ~67 MB) once into data/fastembed
	cd $(BACKEND) && uv run python -m app.providers.embeddings
