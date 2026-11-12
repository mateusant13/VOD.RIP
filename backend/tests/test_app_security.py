"""App-level security configuration tests."""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.middleware.cors import CORSMiddleware

from app import app


def _cors_kwargs() -> dict:
    for middleware in app.user_middleware:
        if middleware.cls is CORSMiddleware:
            return middleware.kwargs
    raise AssertionError("CORSMiddleware not mounted")


def test_cors_localhost_only_origins():
    cfg = _cors_kwargs()
    assert "*" not in cfg["allow_origins"]
    assert "http://localhost" in cfg["allow_origins"]
    assert "http://127.0.0.1" in cfg["allow_origins"]
    assert "http://[::1]" in cfg["allow_origins"]
    regex = cfg["allow_origin_regex"]
    # Localhost, any port — the app's own pages.
    assert re.fullmatch(regex, "http://localhost:7897"), regex
    assert re.fullmatch(regex, "http://127.0.0.1:7897"), regex
    assert re.fullmatch(regex, "http://[::1]:7897"), regex
    # The extension's own origin, which is how the browser companion talks to
    # the API; an arbitrary remote origin must still be refused, so the pattern
    # is asserted to be a UNION and not a widening (measured 2026-10-30: the
    # pinned literal had drifted and the test failed on a real, intended widen).
    assert re.fullmatch(regex, "chrome-extension://" + "a" * 32), regex
    for refused in (
        "https://evil.example",
        "http://localhost.evil.example",
        "chrome-extension://" + "z" * 32,
    ):
        assert not re.fullmatch(regex, refused), f"{refused} must not be allowed by {regex}"


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def test_cors_allows_localhost_origin(client):
    resp = await client.options(
        "/api/settings",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"



async def test_cors_allows_ipv6_localhost_origin(client):
    resp = await client.options(
        "/api/settings",
        headers={
            "Origin": "http://[::1]:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") == "http://[::1]:5173"


async def test_cors_blocks_untrusted_origin(client):
    resp = await client.options(
        "/api/settings",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") is None
