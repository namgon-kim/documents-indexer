UV ?= uv
NPM ?= npm
ENV_FILE ?= .env
HOST ?= 127.0.0.1
PORT ?= 8000
OBJECTS_ROOT ?= data/objects

.PHONY: setup build run dev-db ingest-worker run-worker web-dev check

setup:
	$(UV) sync --locked
	$(NPM) ci --prefix apps/web
	@test -e "$(ENV_FILE)" || cp .env.example "$(ENV_FILE)"

build:
	$(NPM) run build --prefix apps/web

# API (serves the web build too).
run:
	$(UV) run --locked --env-file "$(ENV_FILE)" uvicorn apps.api.main:create_app --factory --host "$(HOST)" --port "$(PORT)"

# Development PostgreSQL (and `--profile qdrant` for the optional Qdrant).
dev-db:
	docker compose -f docker-compose.dev.yml up -d --wait postgres

# Workers on the same database and object store as the API (INDEXER_DATABASE_URL in ENV_FILE).
ingest-worker:
	$(UV) run --locked --env-file "$(ENV_FILE)" sh -c 'ingest-worker --objects-root "$(OBJECTS_ROOT)" \
		--base-instructions "$$INDEXER_BASE_INSTRUCTIONS" --quality-failure "$$INGEST_QUALITY_FAILURE" \
		--max-missing-unit-ratio "$$INGEST_MAX_MISSING_UNIT_RATIO" --max-failed-region-ratio "$$INGEST_MAX_FAILED_REGION_RATIO"'

run-worker:
	$(UV) run --locked --env-file "$(ENV_FILE)" sh -c 'run-worker --objects-root "$(OBJECTS_ROOT)" \
		--base-instructions "$$INDEXER_BASE_INSTRUCTIONS"'

# Vite dev server proxying /v1 to the API on port 8000.
web-dev:
	$(NPM) run dev --prefix apps/web

check:
	$(UV) run --locked pytest -q
	$(UV) run --locked ruff check apps/api packages tests scripts
