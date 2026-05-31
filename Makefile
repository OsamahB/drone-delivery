.PHONY: install up down logs test test-local lint format migration migrate shell

install:
	poetry install

up:
	docker compose up --build

down:
	docker compose down

logs:
	docker compose logs -f api

test:
	docker compose run --rm --build test

test-local:
	poetry run pytest

lint:
	poetry run ruff check .
	poetry run mypy app

format:
	poetry run pre-commit run

# Usage: make migration m="add something"
migration:
	poetry run alembic revision --autogenerate -m "$(m)"

migrate:
	poetry run alembic upgrade head

shell:
	docker compose exec api sh
