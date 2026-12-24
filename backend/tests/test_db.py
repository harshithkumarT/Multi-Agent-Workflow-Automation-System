import psycopg
from sqlalchemy import text

from app.db import async_session, dispose_engines, psycopg_dsn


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

    revision = db.scalar(text("SELECT version_num FROM alembic_version"))
    db.execute(text("CREATE TABLE scratch_rows (id serial PRIMARY KEY)"))
    db.execute(text("INSERT INTO scratch_rows DEFAULT VALUES"))
    db.commit()
    try:
        truncate_all_tables()

        assert db.scalar(text("SELECT count(*) FROM scratch_rows")) == 0
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == revision
    finally:
        db.rollback()
        db.execute(text("DROP TABLE scratch_rows"))
        db.commit()
