"""Kick list+clue run concurrently, not serially.

Measured 2026-10-16, live, unloaded:
  kick list_channel_videos_sync    1537 ms  -> 25 items
  kick get_channel_language_sync   1473 ms  -> None

The route awaited them serially (~3.0 s for a clue that came back empty).
The clue needs only the slug, never the list - same shape YouTube runs
concurrently. Two 0.4 s sleeps must OVERLAP; absolute wall time is not the
contract (measured 2026-11-28: a correct concurrent route took 1.77 s inside
a 706 s run at a 20 % CPU ceiling, while the old 0.65 s bound called it serial).

RED ARM: await the two Kick service calls serially again and this test fails
because the second call starts only after the first one ends.
"""
import time
import pytest
from httpx import ASGITransport, AsyncClient


@pytest.fixture
async def client():
    from app import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_kick_list_and_clue_run_concurrently(client, monkeypatch):
    from routers import channels as ch
    events: list[tuple[str, float]] = []
    def slow_list(url, limit):
        events.append(("list_start", time.monotonic()))
        time.sleep(0.4)
        events.append(("list_end", time.monotonic()))
        return [{"id": "k%d" % i, "title": "t"} for i in range(3)]
    def slow_clue(slug):
        events.append(("clue_start", time.monotonic()))
        time.sleep(0.4)
        events.append(("clue_end", time.monotonic()))
        return None
    monkeypatch.setattr(ch, "kick_list_channel_videos_sync", slow_list)
    monkeypatch.setattr(ch, "kick_get_channel_language_sync", slow_clue)
    url = "/api/channel/videos?url=kick-concurrency-probe&limit=25&page=1&days=0&platforms=Kick&content=vods&kick_slug=kick-concurrency-probe&force=1"
    r = await client.get(url, timeout=10.0)
    assert r.status_code == 200, r.text[:200]
    assert len(r.json().get("videos") or []) == 3
    at = dict(events)
    assert set(at) == {"list_start", "list_end", "clue_start", "clue_end"}, events
    assert at["clue_start"] < at["list_end"] and at["list_start"] < at["clue_end"], (
        "the list and the clue must overlap; observed %s" % (events,)
    )
