FROM node:22-bookworm-slim AS web-build
WORKDIR /build/web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci
COPY apps/web/ ./
RUN npm run build

FROM python:3.12-slim-bookworm AS pipeline-build
COPY --from=ghcr.io/astral-sh/uv:0.12.8 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/indexer/ packages/indexer/
RUN uv sync --locked --no-dev --no-editable
# The layout model the PDF text layer is read with (contract 3.6): in the image, so a worker fetches nothing.
RUN /app/.venv/bin/python -c "from indexer.ingestion.routes.pdf_blocks import fetch_models; fetch_models('/app/models')"

# The office converter (contract 3.6): LibreOffice and one standard-library script, nothing else. Compose runs it
# with no network and no data volume; workers reach it over a shared Unix socket.
FROM python:3.12-slim-bookworm AS converter
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-calc \
    libreoffice-impress fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/converter && chmod 1777 /run/converter
COPY packages/indexer/src/indexer/converter/server.py /app/server.py
CMD ["python", "-I", "/app/server.py"]

FROM python:3.12-slim-bookworm AS pipeline
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/converter && chmod 1777 /run/converter  # the converter's socket volume
COPY --from=pipeline-build /app/.venv /app/.venv
COPY --from=pipeline-build /app/models /app/models
ENV DOCLING_ARTIFACTS_PATH=/app/models HF_HUB_OFFLINE=1
COPY apps/api/ apps/api/
COPY --from=web-build /build/web/dist/ apps/web/dist/
# Default entrypoint: the API. docker-compose.prod.yml runs the same image as `ingest-worker` and `run-worker`
# (/app/.venv/bin/ingest-worker, /app/.venv/bin/run-worker).
CMD ["/app/.venv/bin/uvicorn", "apps.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
