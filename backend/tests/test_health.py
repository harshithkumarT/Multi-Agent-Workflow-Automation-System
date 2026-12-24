import pytest

from app.config import get_settings
from app.db import dispose_engines

# Port 1 is never listening, so connections are refused immediately.
UNREACHABLE = {
    "database": ("DATABASE_URL", "postgresql+psycopg://agentflow:agentflow@127.0.0.1:1/x_test"),
    "redis": ("REDIS_URL", "redis://127.0.0.1:1/1"),
}


async def test_health_reports_every_component(client):
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "redis": "ok"}


@pytest.mark.parametrize("component", ["database", "redis"])
async def test_health_returns_503_and_names_the_failing_component(client, monkeypatch, component):
    try:
        with monkeypatch.context() as patch:
            patch.setenv(*UNREACHABLE[component])
            get_settings.cache_clear()
            await dispose_engines()

            response = await client.get("/health")
    finally:
        # Rebuild from the restored environment, even if the request blew up.
        get_settings.cache_clear()
        await dispose_engines()

    expected = {"status": "down", "database": "ok", "redis": "ok", component: "down"}
    assert response.status_code == 503
    assert response.json() == expected


async def test_cors_allows_the_configured_frontend_only(client, settings):
    allowed = await client.get("/health", headers={"Origin": settings.frontend_origin})
    other = await client.get("/health", headers={"Origin": "http://evil.example"})

    assert allowed.headers["access-control-allow-origin"] == settings.frontend_origin
    assert "access-control-allow-origin" not in other.headers
