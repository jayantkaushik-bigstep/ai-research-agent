BACKEND := backend
UV := uv run --project $(BACKEND)

.PHONY: help install lint format test check

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-10s %s\n", $$1, $$2}'

install: ## Install backend dependencies and the git pre-commit hooks
	cd $(BACKEND) && uv sync
	$(UV) pre-commit install

lint: ## Ruff lint + format check, and import boundary contracts
	cd $(BACKEND) && uv run ruff check . && uv run ruff format --check . && uv run lint-imports

format: ## Auto-fix lint issues and format the backend
	cd $(BACKEND) && uv run ruff check --fix . && uv run ruff format .

test: ## Run the backend test suite
	cd $(BACKEND) && uv run pytest

check: lint test ## Everything CI runs for the backend
