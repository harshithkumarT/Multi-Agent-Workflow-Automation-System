import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import async_session, dispose_engines
from app.logging import configure_logging
from app.redis_client import close_redis
from app.routes import approvals, auth, events, tasks

HEALTH_TIMEOUT_SECONDS = 5
# The largest request is a 4000-character prompt; anything near this is not a client of
# ours. Applies to a declared Content-Length and to chunked bodies alike: either gets 413.
MAX_REQUEST_BODY_BYTES = 64 * 1024

logger = logging.getLogger(__name__)


async def _check_database() -> None:
    async with async_session() as session:
        await session.execute(text("SELECT 1"))


async def _check_redis() -> None:
    async with Redis.from_url(get_settings().redis_url) as client:
        await client.ping()


async def _status(component: str, check: Awaitable[None]) -> str:
    try:
        await asyncio.wait_for(check, HEALTH_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("health check failed: %s", component, exc_info=True)
        return "down"
    return "ok"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_redis()
    await dispose_engines()


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(
        title="Agent Workflow Platform",
        lifespan=lifespan,
        max_body_size=MAX_REQUEST_BODY_BYTES,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[get_settings().frontend_origin],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth.router)
    app.include_router(tasks.router)
    app.include_router(approvals.router)
    app.include_router(events.router)

    @app.get("/health")
    async def health(response: Response) -> dict[str, str]:
        database, redis = await asyncio.gather(
            _status("database", _check_database()),
            _status("redis", _check_redis()),
        )
        healthy = database == redis == "ok"
        if not healthy:
            response.status_code = 503
        return {"status": "ok" if healthy else "down", "database": database, "redis": redis}

    return app


app = create_app()
