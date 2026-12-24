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
