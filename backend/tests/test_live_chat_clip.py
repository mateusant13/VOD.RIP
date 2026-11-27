"""Self-check for the livestream popup's fast-clip endpoint.

Run from the backend directory with:
    python -m tests.test_live_chat_clip

Covers POST /api/live/clip: honest capability report (never fakes a clip),
per-platform reasons, validation (bad platform → 400, duration out of
1..60 → 422). The live chat/caption streams are multiplexed now — their
contract lives in tests/test_live_events_mux.py.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from app import app


@pytest.mark.anyio
async def test_fast_clip_reports_capability_honestly():
    """Every supported platform answers 200 with available=False + a reason —
    the UI surfaces the gap; no endpoint ever fabricates a clip id."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for platform in ("twitch", "kick", "youtube"):
            res = await client.post(
                "/api/live/clip",
                json={"platform": platform, "slug": "srdogg", "duration_sec": 30},
             timeout=10.0)
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["available"] is False
            assert body["reason"]
            assert isinstance(body["needed"], list) and body["needed"]


@pytest.mark.anyio
async def test_fast_clip_rejects_bad_platform_and_duration():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.post(
            "/api/live/clip",
            json={"platform": "facebook", "slug": "x", "duration_sec": 30},
         timeout=10.0)
        assert res.status_code == 400

        for bad in (0, -5, 61, 999):
            res = await client.post(
                "/api/live/clip",
                json={"platform": "twitch", "slug": "srdogg", "duration_sec": bad},
             timeout=10.0)
            assert res.status_code == 422, (bad, res.text)

        # Default duration is 30 (within range) — no 422.
        res = await client.post(
            "/api/live/clip",
            json={"platform": "kick", "slug": "srdoglol"},
         timeout=10.0)
        assert res.status_code == 200
        assert res.json()["available"] is False


