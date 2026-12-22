# Local development helpers. Production runs in Docker (see compose.yaml).
.PHONY: install serve worker migrate run status test lint up down logs backup

install:
	uv sync

serve:
	uv run pulse serve --reload

worker:
	uv run pulse worker

migrate:
	uv run pulse migrate

run:          ## make run JOB=pipeline
	uv run pulse run $(JOB)

status:
	uv run pulse status

test:         ## set TEST_DATABASE_URL to also run the integration tests
	uv run pytest -q

lint:
	uvx ruff check src/ tests/

up:
	./scripts/deploy.sh

down:
	docker compose down

logs:
	docker compose logs -f --tail 100

backup:
	./scripts/backup.sh
