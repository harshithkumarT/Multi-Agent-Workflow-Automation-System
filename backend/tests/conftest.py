import asyncio
import os
import sys

# Must happen before anything imports `app`. Every setting is pinned here (and
# backend/.env is switched off below), so tests can never reach the developer's
# database or use a real API key. The TEST_* overrides exist for CI and
# containers, where the services are not on localhost.
os.environ.update(
    APP_ENV="test",
    DATABASE_URL=os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+psycopg://agentflow:agentflow@localhost:5433/agentflow_test",
    ),
    REDIS_URL=os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/1"),
    FRONTEND_ORIGIN="http://localhost:3000",
    PUBLIC_APP_URL="http://localhost:8080",
    JWT_SECRET="test-secret-not-used-anywhere-else",
    JWT_TTL_MINUTES="60",
    TRUSTED_PROXY_COUNT="0",
    GROQ_API_KEY="",
    GROQ_MODEL="llama-3.3-70b-versatile",
    GEMINI_API_KEY="",
    GEMINI_MODEL="gemini-3.5-flash-lite",
    LLM_PROVIDER="auto",
    LLM_CONTEXT_CHAR_BUDGET="60000",
    TOOL_RESULT_MAX_CHARS="8000",
    TAVILY_API_KEY="",
    SMTP_HOST=os.environ.get("TEST_SMTP_HOST", "localhost"),
    SMTP_PORT="1025",
    SMTP_FROM="agentflow@localhost",
)

import httpx  # noqa: E402
import pytest  # noqa: E402
import redis  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.config import BACKEND_DIR, Settings, get_settings  # noqa: E402
from app.db import dispose_engines, sync_session  # noqa: E402
from app.redis_client import close_redis  # noqa: E402

# Tests never read the developer's secrets file.
Settings.model_config["env_file"] = None
get_settings.cache_clear()

# Migration bookkeeping (Alembic, LangGraph checkpointer) describes the schema,
# not test data, so it survives between tests.
KEEP_TABLES = ("alembic_version", "checkpoint_migrations")

if sys.platform == "win32":
    # psycopg's async mode cannot run on the Windows default (Proactor) loop.
    def pytest_asyncio_loop_factories(config, item):
        return {"selector": asyncio.SelectorEventLoop}


def require_test_database(session) -> None:
    database = session.scalar(text("SELECT current_database()"))
    if not database.endswith("_test"):
        raise RuntimeError(f"refusing to modify non-test database {database!r}")


def require_test_redis(url: str) -> None:
    if redis.connection.parse_url(url).get("db", 0) == 0:
        raise RuntimeError("refusing to flush Redis db 0; point TEST_REDIS_URL at another db")


def truncate_all_tables() -> None:
    with sync_session() as session:
        require_test_database(session)
        tables = session.scalars(
            text(
                "SELECT quote_ident(tablename) FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> ALL(:keep)"
            ),
            {"keep": list(KEEP_TABLES)},
        ).all()
        if tables:
            session.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
            session.commit()


@pytest.fixture(scope="session", autouse=True)
def migrated_database():
    with sync_session() as session:
        require_test_database(session)
    command.upgrade(Config(BACKEND_DIR / "alembic.ini"), "head")

    from app.workflow.runner import setup_checkpointer

    setup_checkpointer()


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def clean_database():
    """Leaves the test database empty after the test."""
    with sync_session() as session:
        require_test_database(session)
    yield
    truncate_all_tables()


@pytest.fixture
def db(clean_database):
    with sync_session() as session:
        yield session


@pytest.fixture
async def client(settings, clean_database, monkeypatch):
    from app.main import app

    # POST /tasks refuses to queue work without a provider key. Not a real key: tests
    # that run the agents replace the LLM.
    monkeypatch.setattr(settings, "groq_api_key", "test-key")

    require_test_redis(settings.redis_url)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http_client:
        yield http_client

    # Pooled connections belong to this test's event loop.
    await close_redis()
    await dispose_engines()
    # Redis db 1 is reserved for tests; keep counters and queues from leaking.
    with redis.Redis.from_url(settings.redis_url) as test_redis:
        test_redis.flushdb()


@pytest.fixture
async def auth_client(client):
    """Factory: `await auth_client(email)` is a new client logged in as that new user."""
    from app.main import app

    opened: list[httpx.AsyncClient] = []

    async def log_in(email: str) -> httpx.AsyncClient:
        # An address per user, so creating many does not hit the per-IP limits.
        address = (f"10.0.0.{len(opened) + 1}", 50000)
        user_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=address), base_url="http://test"
        )
        opened.append(user_client)
        credentials = {"email": email, "password": "test-password-123"}
        (await user_client.post("/auth/register", json=credentials)).raise_for_status()
        (await user_client.post("/auth/login", json=credentials)).raise_for_status()
        return user_client

    yield log_in
    for user_client in opened:
        await user_client.aclose()


@pytest.fixture
def enqueued(monkeypatch):
    """Records Celery enqueues instead of sending them: (job name, args) per call."""
    from app import worker

    calls: list[tuple[str, tuple]] = []

    def recorder(name: str):
        def record(*args, **kwargs):
            calls.append((name, args))

        return record

    for name in ("run_task", "resume_task", "send_password_reset", "send_password_changed"):
        monkeypatch.setattr(getattr(worker, name), "delay", recorder(name))
    return calls
