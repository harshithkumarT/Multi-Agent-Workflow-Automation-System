# syntax=docker/dockerfile:1
# Production image for the API, the Celery worker and Celery beat (docker-compose.yml
# picks the command). Runtime dependencies only; runs as a non-root user.

FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.16 /uv /bin/

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, so a source change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src
COPY evals ./evals
COPY scripts ./scripts
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev


FROM python:3.12-slim

RUN useradd --create-home --uid 1000 app

WORKDIR /app
# Owned by root and read-only to the app user: the process cannot rewrite its own code.
COPY --from=build /app /app

# The project is not an installed package: src/ (and . for evals) go on the path,
# as pyproject.toml's pytest settings do.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app/src:/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8000

# The API by default. Migrations run separately, once, before it starts (the
# `migrate` service in docker-compose.yml); the worker and beat override the command.
# On stop, open SSE streams get 5 s before they are closed; browsers reconnect with
# Last-Event-ID and miss nothing.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]
