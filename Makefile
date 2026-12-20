.DEFAULT_GOAL := help
SHELL := /bin/bash
COMPOSE := docker compose

.PHONY: help install up down reset logs services test test-unit test-integration lint format check migrate key api api-up worker pipeline-up

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

install: ## Install locked dependencies (Python 3.12) and create .env if missing
	uv sync --locked
	@[ -f .env ] || { cp .env.example .env && echo "Created .env from .env.example"; }

up: ## Start Postgres + ElasticMQ and wait until they and the queues are ready
	$(COMPOSE) up -d --wait
	uv run python scripts/check_services.py

down: ## Stop services (keeps data)
	$(COMPOSE) down

reset: ## Stop services and delete all local data
	$(COMPOSE) down -v

logs: ## Follow service logs
	$(COMPOSE) logs -f

services: ## Check services and queues without starting anything
	uv run python scripts/check_services.py

test: ## All tests (integration tests need `make up`)
	uv run pytest

test-unit: ## Unit tests only (no services needed)
	uv run pytest -m "not integration"

test-integration: ## Integration tests only (needs `make up`)
	uv run pytest -m integration

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Auto-format and apply safe lint fixes
	uv run ruff format .
	uv run ruff check --fix .

check: lint test ## Everything that must pass before work is called done

migrate: ## Apply database migrations to DATABASE_URL (safe to re-run)
	uv run python scripts/migrate.py

key: ## Create an API key: make key ACCOUNT=478 NAME=reviewer (prints it once)
	@[ -n "$(ACCOUNT)" ] && [ -n "$(NAME)" ] || { echo "usage: make key ACCOUNT=<id> NAME=<label>" >&2; exit 2; }
	uv run python scripts/create_api_key.py --account "$(ACCOUNT)" --name "$(NAME)"

api: ## Run the API on the host at http://localhost:8000 (needs `make up` and `make migrate`)
	uv run uvicorn --factory app.api.main:create_app --host 127.0.0.1 --port 8000 --reload --no-access-log

api-up: ## Build and run the API in Docker at http://localhost:8000 (migrates on start)
	$(COMPOSE) --profile api up -d --build --wait api

worker: ## Run the worker and sweeper (needs `make up` and `make migrate`)
	uv run python -m app.worker.main

pipeline-up: ## Build and start Postgres, ElasticMQ, API and worker in Compose
	$(COMPOSE) --profile api --profile worker up -d --build --wait
