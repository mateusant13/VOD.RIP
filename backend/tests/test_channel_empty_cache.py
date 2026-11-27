"""An empty channel answer must not be pinned in the response cache.

Measured 2026-11-15 on `JBSniperPRIME` (YouTube): a cold index answers
`videos: []` in 0.01 s with `refreshing: True` while the background warm
crawl runs, and that empty payload used to be cached with `refreshing:
False` for the full 300 s TTL. The same channel then served `rows 0` on
`limit=12&days=14` while `limit=11` / `limit=13` served the real 12 rows
(their own, later cache entries) and `force=1` proved the source answers
in ~22 s.
"""
import threading

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from routers import channels
from services import channel_cache


@pytest.fixture(autouse=True)
def _scratch_archive_db(monkeypatch, tmp_path):
    """Own archive DB and a cold L1 response cache per test."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    channel_cache.clear()
    yield


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    """Nothing here needs a real crawl, a preview warm or a title backfill."""

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(channels, "_warm_youtube_previews", noop)
    monkeypatch.setattr(channels, "_run_original_backfill", noop)
    monkeypatch.setattr(channels, "innertube_channel_language", lambda ids: None)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _videos_url(limit: int) -> str:
    params = {
        "url": "https://www.youtube.com/@JBSniperPRIME",
        "youtube_slug": "JBSniperPRIME",
        "content": "vods",
        "platforms": "YouTube",
        "limit": str(limit),
        "days": "14",
    }
    return "/api/channel/videos?" + "&".join(f"{k}={v}" for k, v in params.items())


def _rows() -> list[dict]:
    return [{
        "id": f"v{i}",
        "platform": "YouTube",
        "title": f"Upload {i}",
        "duration": 600,
        "duration_string": "0:10:00",
        "created_at": "2026-08-01T00:00:00Z",
        "views": 100,
        "thumbnail_url": f"https://yt-thumb/v{i}",
        "url": f"https://www.youtube.com/watch?v=v{i}",
        "channel": "JBSniperPRIME",
        "content_kind": "vod",
    } for i in range(12)]


@pytest.mark.asyncio
async def test_cold_empty_answer_is_not_cached(client, monkeypatch):
    """The empty pre-warm answer is transient: it must neither be cached nor
    replace the rows the warm crawl produces moments later."""
    gate = threading.Event()  # holds the warm crawl until the assertions below

    def fake_youtube(ref, limit, playlist="videos", enrich=True, return_has_more=False):
        gate.wait(timeout=15)
        items = _rows() if playlist == "videos" else []
        if return_has_more:
            return items, False
        return items

    monkeypatch.setattr(channels, "youtube_list_channel_videos_sync", fake_youtube)

    url = _videos_url(12)
    first = await client.get(url, timeout=10.0)
    assert first.status_code == 200
    body = first.json()
    # Cold YouTube never blocks the browse: an empty index + a warming flag.
    assert body["videos"] == []
    assert body["refreshing"] is True

    # Same exact request while the crawl is still running. A cache hit would
    # answer `refreshing: False` (the cached payload strips that flag), which
    # is the poison: the empty list presented as the channel's real answer.
    second = await client.get(url, timeout=10.0)
    assert second.status_code == 200
    assert second.json()["refreshing"] is True, (
        "empty cold payload was served from the cache as an authoritative answer"
    )
    assert second.json()["videos"] == []

    # Let the background warm land, then the same key must serve the rows.
    gate.set()
    deadline = 15.0
    import asyncio

    for _ in range(int(deadline / 0.25)):
        await asyncio.sleep(0.25)
        third = await client.get(url, timeout=10.0)
        if third.json()["videos"]:
            break
    assert len(third.json()["videos"]) == 12
    assert third.json()["refreshing"] is False
