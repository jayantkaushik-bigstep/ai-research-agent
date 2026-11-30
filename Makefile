BACKEND := backend
UV := uv run --project $(BACKEND)

# Throwaway Postgres + pgvector for the DB tests. Separate from the dev database, and bound to
# localhost on a high port so it doesn't clash with other local Postgres instances.
TEST_DB_CONTAINER := researchpilot-test-db
TEST_DB_PORT ?= 55433
TEST_DATABASE_URL ?= postgresql+psycopg://researchpilot:researchpilot@127.0.0.1:$(TEST_DB_PORT)/researchpilot_test

.PHONY: help install lint format test check test-db test-db-down

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-10s %s\n", $$1, $$2}'

install: ## Install backend dependencies and the git pre-commit hooks
	cd $(BACKEND) && uv sync
	$(UV) pre-commit install

lint: ## Ruff lint + format check, and import boundary contracts
	cd $(BACKEND) && uv run ruff check . && uv run ruff format --check . && uv run lint-imports

format: ## Format and auto-fix lint issues in the backend
	cd $(BACKEND) && uv run ruff format . && uv run ruff check --fix .

test: ## Run the backend test suite (DB tests need `make test-db` first)
	cd $(BACKEND) && TEST_DATABASE_URL=$(TEST_DATABASE_URL) uv run pytest

test-db: ## Start the throwaway test database (Postgres 16 + pgvector) on TEST_DB_PORT
	@docker start $(TEST_DB_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(TEST_DB_CONTAINER) \
		-e POSTGRES_USER=researchpilot -e POSTGRES_PASSWORD=researchpilot \
		-e POSTGRES_DB=researchpilot_test -p 127.0.0.1:$(TEST_DB_PORT):5432 pgvector/pgvector:pg16
	@until docker exec $(TEST_DB_CONTAINER) pg_isready -U researchpilot -d researchpilot_test >/dev/null 2>&1; do sleep 1; done
	@echo "Test database ready on 127.0.0.1:$(TEST_DB_PORT)"

test-db-down: ## Remove the test database container
	docker rm -f $(TEST_DB_CONTAINER)

check: lint test ## Everything CI runs for the backend
