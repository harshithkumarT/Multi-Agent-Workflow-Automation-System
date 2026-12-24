"""Request bodies larger than MAX_REQUEST_BODY_BYTES are refused before they are parsed."""

import json

from app import main

CHUNK = b"x" * 4096


def padded_login(size: int) -> bytes:
    """A login body of exactly `size` bytes (padding goes in the password)."""
    body = {"email": "someone@example.com", "password": ""}
    overhead = len(json.dumps(body).encode())
    body["password"] = "p" * (size - overhead)
    encoded = json.dumps(body).encode()
    assert len(encoded) == size
    return encoded


def test_the_limit_is_64_kib():
    assert main.MAX_REQUEST_BODY_BYTES == 64 * 1024
    assert main.app.max_body_size == main.MAX_REQUEST_BODY_BYTES


async def test_too_large_content_length_gets_413(client):
    response = await client.post(
        "/auth/login",
        content=padded_login(main.MAX_REQUEST_BODY_BYTES + 1),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413


async def test_too_large_chunked_body_gets_413(client):
    async def chunks():
        # No Content-Length: the size is only known by counting what arrives.
        for _ in range(main.MAX_REQUEST_BODY_BYTES // len(CHUNK) + 2):
            yield CHUNK

    response = await client.post(
        "/auth/login", content=chunks(), headers={"Content-Type": "application/json"}
    )

    assert "content-length" not in response.request.headers
    assert response.status_code == 413


async def test_too_large_body_is_refused_even_where_it_is_not_read(client):
    response = await client.post("/auth/logout", content=b"x" * (main.MAX_REQUEST_BODY_BYTES + 1))

    assert response.status_code == 413


async def test_body_at_the_limit_reaches_the_route(client):
    response = await client.post(
        "/auth/login",
        content=padded_login(main.MAX_REQUEST_BODY_BYTES),
        headers={"Content-Type": "application/json"},
    )

    # Validation ran (the password is far too long), so the body was accepted and parsed.
    assert response.status_code == 422
