"""The boot warms the Twitch GQL cookie bridge, so the first click does not pay it.

MEASURED 2026-11-09 on the live API (lane w1A:p1's burst): the FIRST
`POST /api/download/video` after a reload cost 1345 ms, twice, to the
millisecond, while every later POST landed in a flat 298-325 ms band. The cost is
not the network and not the pool (that one was `_QUEUE_META_TIMEOUT_SEC`, fixed
separately) — it is `twitch_gql_service._gql_headers()`, which reads and decrypts
the cookie bridge on its FIRST call:

    first  _gql_headers 4831 ms (keys 3)      # 60 % ceiling on a busy box
    second _gql_headers 1 ms

`utils.fetch_queue_meta` reaches it inside the request, so the click paid it.
`app._app_lifespan`'s `_boot_maintenance` now calls it once; this arm fails if
that call is removed, which is the only way the cost can silently come back.

The spy is installed BEFORE the lifespan starts, and the thread reads the name
from the module at call time (`from services.twitch_gql_service import
_gql_headers` inside the function), so the patch is what boot actually invokes.
"""
from __future__ import annotations

import time

from fastapi.testclient import TestClient


def test_boot_calls_the_gql_header_reader_before_any_request(monkeypatch):
    import services.twitch_gql_service as gql

    from app import app

    calls: list[float] = []

    def _spy() -> dict:
        calls.append(time.monotonic())
        return {"Client-Id": "probe"}

    monkeypatch.setattr(gql, "_gql_headers", _spy, raising=True)

    with TestClient(app):
        # The warm runs on the boot maintenance thread; it is the FIRST step, so a
        # generous wait costs nothing when the code is right and names the defect
        # when it is not.
        deadline = time.monotonic() + 60.0
        while not calls and time.monotonic() < deadline:
            time.sleep(0.05)

    assert calls, (
        "the app lifespan must warm twitch_gql_service._gql_headers(): without it "
        "the first download POST pays the cookie-bridge read inside the request "
        "(measured 4831 ms at a 60 % ceiling; the live API measured 1345 ms)"
    )
