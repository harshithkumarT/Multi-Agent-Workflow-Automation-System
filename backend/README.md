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

# Evals: real LLM (Groq or Gemini) and Tavily calls, so they cost money (see evals/run.py)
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

The agents run on Groq or Gemini (`src/app/llm.py`). `LLM_PROVIDER=auto` uses Groq when
`GROQ_API_KEY` is set, otherwise Gemini when `GEMINI_API_KEY` is set; `groq` or `gemini`
forces one. `GROQ_MODEL` and `GEMINI_MODEL` pick the models. A model missing from
`PRICES_PER_MTOK` works, but its cost is recorded as 0 with a warning.
`LLM_CONTEXT_CHAR_BUDGET` and `TOOL_RESULT_MAX_CHARS` bound the researcher's requests; see
"Choosing the LLM provider" in the root README for free-tier values.

Mail goes to Mailpit unless `SMTP_*` are set. For a real provider set `SMTP_HOST`,
`SMTP_PORT` and `SMTP_FROM`; `SMTP_STARTTLS=true` upgrades the connection with a
verifying TLS context, and `SMTP_USERNAME`/`SMTP_PASSWORD` log in (`src/app/mailer.py`).
Password reset emails (`src/app/passwords.py`) link to `PUBLIC_APP_URL`, which must be an
http(s) address.

## Production image

`Dockerfile` builds the image that `docker-compose.yml` runs as `migrate`, `api`,
`worker` and `beat`: `python:3.12-slim`, runtime dependencies only
(`uv sync --frozen --no-dev`), a non-root user, and no `.env` or host caches (see
`.dockerignore`; Compose passes `docker/compose.env` and then `backend/.env` in as
environment variables). The default command is uvicorn; `migrate` runs
`alembic upgrade head` once before the others start, and the worker and beat
override the command.

Requests larger than 64 KiB are refused with 413 (`MAX_REQUEST_BODY_BYTES` in
`src/app/main.py`). Jobs are redelivered after a 20-minute visibility timeout and
requeued on a warm shutdown after 50 seconds (`src/app/worker.py`).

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
