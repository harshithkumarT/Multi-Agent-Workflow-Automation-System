# Backend

FastAPI API, Celery worker and LangGraph workflow. The project overview, request
flow and guarantees are in the [root README](../README.md).

## Commands

Run backend commands in the Linux dev container, from the repository root. Windows
Smart App Control blocks the libpq DLL bundled with psycopg on the development
machine, so database code does not run natively there.

```sh
# Tests and lint (starts postgres, redis and mailpit as needed)
docker compose run --rm backend-dev uv run pytest -q
docker compose run --rm backend-dev uv run ruff check .

# API on http://localhost:8000 (reads API keys from backend/.env if present)
docker compose run --rm --service-ports backend-dev uv run uvicorn app.main:app --app-dir src --host 0.0.0.0 --port 8000

# Worker and beat. The project is not an installed package, so --workdir src.
docker compose run --rm backend-dev uv run celery --workdir src -A app.worker worker --loglevel=INFO
docker compose run --rm backend-dev uv run celery --workdir src -A app.worker beat --loglevel=INFO

# Evals: real Groq and Tavily calls, so they cost money (see evals/run.py)
docker compose run --rm backend-dev uv run python -m evals.run --out evals/results/run.json
```

Run natively (Linux, macOS, or Windows without that restriction) from `backend/`
with the same commands minus the `docker compose run --rm backend-dev` prefix. On
Windows the worker needs the solo pool:

```sh
uv run celery --workdir src -A app.worker worker --loglevel=INFO --pool=solo
```

Tests pin every setting in `tests/conftest.py` and never read `backend/.env`. They
use the `agentflow_test` database and Redis db 1, and refuse to touch anything else.

## Configuration

Settings come from the environment and `backend/.env` (`src/app/config.py`). Copy
`.env.example` to `.env`; it lists every variable. With `APP_ENV=production` the
app refuses to start unless `JWT_SECRET` is a private value of at least 32
characters, and the session cookie is marked `Secure`.

## Production image

`Dockerfile` builds the image that `docker-compose.yml` runs as `api`, `worker` and
`beat`: `python:3.12-slim`, runtime dependencies only (`uv sync --frozen --no-dev`),
a non-root user, and no `.env` (see `.dockerignore`; Compose passes `backend/.env`
in as environment variables). The default command runs `alembic upgrade head` and
then uvicorn; the worker and beat override it.

Requests larger than 64 KiB are refused with 413 (`MAX_REQUEST_BODY_BYTES` in
`src/app/main.py`).

## The dev container's virtualenv

The virtualenv lives in the `backend-venv` volume, which is only seeded from the
image when the volume is first created. Rebuilding the image does not update it.
After changing dependencies, sync the volume:

```sh
docker compose run --rm backend-dev uv sync --frozen
```

Or recreate it from a fresh image (`down` removes containers, not the database volume):

```sh
docker compose down
docker volume rm agentflow_backend-venv
docker compose build backend-dev
```
