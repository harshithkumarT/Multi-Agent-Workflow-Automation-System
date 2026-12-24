import psycopg
import pytest
from sqlalchemy import text

from app.db import (
    ENGINE_OPTIONS,
    async_session,
    dispose_engines,
    get_async_engine,
    get_sync_engine,
    psycopg_dsn,
    sync_session,
)
from app.models import User


def test_sync_session_uses_the_test_database(db):
    assert db.scalar(text("SELECT current_database()")) == "agentflow_test"


async def test_async_session_uses_the_test_database():
    try:
        async with async_session() as session:
            assert await session.scalar(text("SELECT current_database()")) == "agentflow_test"
    finally:
        await dispose_engines()


def test_psycopg_dsn_connects_without_sqlalchemy():
    dsn = psycopg_dsn()

    assert dsn.startswith("postgresql://")
    with psycopg.connect(dsn) as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)


def test_truncate_clears_data_but_keeps_migration_bookkeeping(db):
    from conftest import truncate_all_tables

    # Normally the migrations own alembic_version; only stand one in if they have not run.
    stand_in = db.scalar(text("SELECT to_regclass('public.alembic_version') IS NULL"))
    if stand_in:
        db.execute(text("CREATE TABLE alembic_version (version_num text)"))
        db.execute(text("INSERT INTO alembic_version VALUES ('abc')"))
    versions = db.scalar(text("SELECT count(*) FROM alembic_version"))
    db.execute(text("CREATE TABLE scratch_rows (id serial PRIMARY KEY)"))
    db.execute(text("INSERT INTO scratch_rows DEFAULT VALUES"))
    db.commit()
    try:
        truncate_all_tables()

        assert db.scalar(text("SELECT count(*) FROM scratch_rows")) == 0
        assert db.scalar(text("SELECT count(*) FROM alembic_version")) == versions
    finally:
        db.rollback()
        db.execute(text("DROP TABLE scratch_rows"))
        if stand_in:
            db.execute(text("DROP TABLE alembic_version"))
        db.commit()


@pytest.mark.parametrize("url", ["redis://localhost:6380/0", "redis://localhost:6380"])
def test_flushing_the_development_redis_database_is_refused(url):
    from conftest import require_test_redis

    with pytest.raises(RuntimeError, match="db 0"):
        require_test_redis(url)


@pytest.fixture
def leaves_no_rows():
    """Request this before `client`: it is then torn down after the client's cleanup."""
    yield
    with sync_session() as session:
        assert session.scalar(text("SELECT count(*) FROM users")) == 0


async def test_the_client_fixture_cleans_up_database_rows(leaves_no_rows, client):
    async with async_session() as session:
        session.add(User(email="leftover@example.com", password_hash="not-a-real-hash"))
        await session.commit()


def test_engines_never_log_bound_parameters():
    # Parameters carry memory text, embeddings and email drafts.
    assert get_sync_engine().hide_parameters is True
    assert get_async_engine().sync_engine.hide_parameters is True


def test_engines_survive_a_managed_database_dropping_idle_connections():
    # Neon suspends an idle compute after about 5 minutes and closes its connections:
    # check each one before use and never keep one past 4 minutes.
    assert ENGINE_OPTIONS["pool_pre_ping"] is True
    assert ENGINE_OPTIONS["pool_recycle"] == 240
    assert get_sync_engine().pool._recycle == 240
    # Per process: (api + worker processes + beat) x (pool_size + max_overflow) must
    # stay under the database plan's connection limit.
    assert (ENGINE_OPTIONS["pool_size"], ENGINE_OPTIONS["max_overflow"]) == (5, 5)
    assert get_sync_engine().pool.size() == 5


def test_psycopg_dsn_keeps_tls_parameters(monkeypatch):
    from app import db as db_module
    from app.config import Settings

    url = "postgresql://u:p@ep-x.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    monkeypatch.setattr(
        db_module, "get_settings", lambda: Settings(_env_file=None, database_url=url)
    )

    dsn = psycopg_dsn()

    assert dsn.startswith("postgresql://u:p@ep-x.aws.neon.tech/neondb?")
    assert "sslmode=require" in dsn and "channel_binding=require" in dsn
