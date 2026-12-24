# Backend

Run backend commands in the Linux dev container, from the repository root. Windows
Smart App Control blocks the libpq DLL bundled with psycopg on the development
machine, so database code does not run natively there.

```sh
# Tests and lint (starts postgres, redis and mailpit as needed)
docker compose run --rm backend-dev uv run pytest -v
docker compose run --rm backend-dev uv run ruff check .

# API on http://localhost:8000 (reads API keys from backend/.env if present)
docker compose run --rm --service-ports backend-dev uv run uvicorn app.main:app --app-dir src --host 0.0.0.0 --port 8000
```

Rebuild after changing dependencies: `docker compose build backend-dev`.
