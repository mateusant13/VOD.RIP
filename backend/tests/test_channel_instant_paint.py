"""Channel grid paint contract (2026-11-24, `cellbitlives`).

Two regressions are pinned here:
  * cached rows must be served WITHOUT waiting for a slow platform crawl;
  * the merged list must be newest -> oldest, including undated rows whose
    source order is the only freshness signal.

Run from backend/: python -m pytest tests/test_channel_instant_paint.py -q -p no:cacheprovider
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from routers import channels
from services import channel_cache
from services.archive_db import touch_channel_snapshot, upsert_channel_video

CHANNEL = "cellbitlives"


@pytest.fixture(autouse=True)
def _scratch_archive_db(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    channel_cache.clear()
    yield


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(channels, "_warm_youtube_previews", noop)
    monkeypatch.setattr(channels, "_run_original_backfill", noop)
    monkeypatch.setattr(channels, "innertube_channel_language", lambda ids: None)
    monkeypatch.setattr(channels, "note_channel_view", lambda *a, **k: None)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _seed(rows: list[tuple[str, str | None]], *, fresh: bool) -> None:
    """Seed the index with rows intentionally NOT in date order."""
    for vid, created in rows:
        upsert_channel_video({
            "platform": "youtube",
            "video_id": vid,
            "channel": CHANNEL,
            "title": vid,
            "kind": "vod",
            "started_at": created,
            "views": 1,
        })
    if fresh:
        # The canonical handle is the snapshot key the router now looks up.
        touch_channel_snapshot("youtube", "CellbitLives")


def _url(*, force: bool = False, handle: str = CHANNEL) -> str:
    return (
        f"/api/channel/videos?url={handle}&platforms=YouTube&content=vods"
        f"&limit=10&page=1&days=0&youtube_slug={handle}&force={1 if force else 0}"
    )


@pytest.mark.asyncio
async def test_newest_first_from_index(client):
    _seed([
        ("oldest", "2026-01-01T00:00:00Z"),
        ("newest", "2026-11-24T06:00:00Z"),
        ("middle", "2026-06-01T00:00:00Z"),
        ("undated-new", None),
        ("undated-old", None),
    ], fresh=True)

    body = (await client.get(_url(), timeout=10.0)).json()
    ids = [v["id"] for v in body["videos"]]
    assert ids == ["newest", "middle", "oldest", "undated-new", "undated-old"], ids
    assert body["refreshing"] is False


@pytest.mark.asyncio
async def test_cached_channel_paints_without_waiting_for_slow_source(client, monkeypatch):
    gate = threading.Event()

    def slow_youtube(ref, limit, playlist="videos", enrich=True, return_has_more=False):
        gate.wait(timeout=10)  # never released until after the assertions
        return ([], False) if return_has_more else []

    monkeypatch.setattr(channels, "youtube_list_channel_videos_sync", slow_youtube)
    _seed([("newest", "2026-11-24T06:00:00Z"), ("older", "2026-11-20T06:00:00Z")], fresh=False)

    try:
        first = (await client.get(_url(), timeout=10.0)).json()
        assert [v["id"] for v in first["videos"]] == ["newest", "older"]

        t0 = time.perf_counter()
        forced = await client.get(_url(force=True), timeout=10.0)
        elapsed = time.perf_counter() - t0
        body = forced.json()

        assert elapsed < 2.0, f"cached paint waited {elapsed:.3f}s on the slow source"
        assert [v["id"] for v in body["videos"]] == ["newest", "older"]
        assert body["refreshing"] is True, "forced read must schedule a re-fetch"
        assert not gate.is_set(), "test setup: the slow source is still blocked"
    finally:
        gate.set()
        await asyncio.sleep(0)  # let the executor task observe the release


@pytest.mark.asyncio
async def test_canonical_handle_reuses_one_cache_entry(client, monkeypatch):
    """Both spellings of the same handle warm and read ONE cached payload."""
    calls: list[str] = []

    def counted_youtube(ref, limit, playlist="videos", enrich=True, return_has_more=False):
        calls.append(ref)
        out = [{
            "id": "one", "platform": "YouTube", "title": "One",
            "url": "https://youtu.be/one", "created_at": "2026-11-24T06:00:00Z",
        }]
        return (out, False) if return_has_more else out

    monkeypatch.setattr(channels, "youtube_list_channel_videos_sync", counted_youtube)
    _seed([], fresh=False)

    # Cold: the background warm is the only fetch, and it uses the canonical
    # spelling even though the request said `cellbitlives`.
    first: dict = {}
    for _ in range(40):
        first = (await client.get(_url(), timeout=10.0)).json()
        if first["videos"]:
            break
        await asyncio.sleep(0.1)
    assert [v["id"] for v in first.get("videos", [])] == ["one"]
    assert calls and calls[0] == "CellbitLives", calls

    # The other spelling hits the same key: no second crawl, same rows.
    before = len(calls)
    other = (await client.get(_url(handle="CellbitLives"), timeout=10.0)).json()
    assert [v["id"] for v in other["videos"]] == ["one"]
    assert len(calls) == before
