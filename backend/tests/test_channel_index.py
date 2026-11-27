"""Channel VOD index permanence tests — disk-backed accumulation, delta refresh.

The channel view must: accumulate VOD rows forever (never prune), serve
instantly from the archive index after the first fetch, refresh stale
snapshots in the background, and never clobber archive fields (archive_path,
status, canonical_key) that the download pipeline owns.
"""
import asyncio
import sqlite3
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from routers import channels
from services import channel_cache
from services.archive_db import (
    channel_snapshot_age_sec,
    get_conn,
    touch_channel_snapshot,
    upsert_channel_video,
    upsert_video,
)


@pytest.fixture(autouse=True)
def _scratch_archive_db(monkeypatch, tmp_path):
    """Route tests use their own archive DB + a cold L1 cache."""
    db = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    channel_cache.clear()
    yield db


@pytest.fixture(autouse=True)
def _fake_platform_services(monkeypatch):
    """Offline fakes for the three platform fetchers + preview warmer."""
    calls: list[str] = []

    def fake_kick(url, limit, **kw):
        calls.append("Kick")
        return [{
            "id": f"k{i}",
            "title": f"Kick {i}",
            "duration": 100 + i,
            "duration_string": "0:01:40",
            "created_at": f"2026-08-0{i}T00:00:00Z",
            "views": 5,
            "thumbnail": f"https://kick-thumb/{i}",
        } for i in range(1, 3)]

    def fake_twitch(login, limit, return_has_more=False, **kw):
        calls.append("Twitch")
        return [{
            "id": f"t{i}",
            "title": f"Twitch {i}",
            "duration": 200,
            "duration_string": "0:03:20",
            "created_at": "2026-08-02T00:00:00Z",
            "views": 10,
            "thumbnail_url": "https://twitch-thumb/t",
        } for i in range(1, 2)], False

    def fake_youtube(ref, limit, playlist="videos", enrich=True, return_has_more=False):
        calls.append("YouTube")
        items = [{
            "id": f"y{i}",
            "platform": "YouTube",
            "title": f"YT {i}",
            "duration": 300,
            "duration_string": "0:05:00",
            "created_at": "2026-08-01T00:00:00Z",
            "views": 20,
            "thumbnail_url": "https://yt-thumb/y",
            "url": "https://www.youtube.com/watch?v=yy",
            "channel": ref,
            "content_kind": "vod",
        } for i in range(1, 4)]
        if return_has_more:
            return items, False
        return items

    async def no_warm(videos):
        return None

    monkeypatch.setattr(channels, "kick_list_channel_videos_sync", fake_kick)
    monkeypatch.setattr(channels, "twitch_list_channel_videos_sync", fake_twitch)
    monkeypatch.setattr(channels, "youtube_list_channel_videos_sync", fake_youtube)
    monkeypatch.setattr(channels, "_warm_youtube_previews", no_warm)
    return calls


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _videos_url(limit, **extra):
    params = {
        "url": "titiltei",
        "limit": str(limit),
        "days": "0",
        "platforms": "Kick,Twitch,YouTube",
        "content": "vods",
        "kick_slug": "titiltei",
        "twitch_login": "titiltei",
        "youtube_slug": "@titiltei",
    }
    params.update(extra)
    return "/api/channel/videos?" + "&".join(f"{k}={v}" for k, v in params.items())
async def _drain_youtube_warm(expected: int) -> None:
    """Let the fire-and-forget background warm persist its rows.

    The cold-YouTube path returns the (empty) index immediately and fills it
    from a background crawl, so tests must wait for that crawl to land before
    asserting the merged index. YouTube rows are upserted by the bg warm."""
    deadline = asyncio.get_event_loop().time() + 30.0
    while True:
        n = get_conn().execute(
            "SELECT COUNT(*) AS n FROM videos WHERE platform='youtube'"
        ).fetchone()["n"]
        if n >= expected:
            return
        assert asyncio.get_event_loop().time() < deadline, "background warm never completed"
        await asyncio.sleep(0.25)


@pytest.mark.asyncio
async def test_first_fetch_persists_and_second_is_served_from_disk(client, _fake_platform_services, _scratch_archive_db):
    calls = _fake_platform_services

    first = await client.get(_videos_url(100), timeout=10.0)
    assert first.status_code == 200
    body = first.json()
    # Cold YouTube never blocks the browse: the first response carries the
    # Kick/Twitch items plus refreshing=True while the crawl runs in the bg.
    assert len(body["videos"]) == 3
    assert body["refreshing"] is True
    await _drain_youtube_warm(3)
    assert calls == ["Kick", "Twitch", "YouTube", "YouTube"]

    # Different limit = different L1 cache key; the index must serve it
    # without touching any platform service again.
    second = await client.get(_videos_url(50), timeout=10.0)
    assert second.status_code == 200
    body2 = second.json()
    assert len(body2["videos"]) == 6
    assert body2["refreshing"] is False
    assert calls == ["Kick", "Twitch", "YouTube", "YouTube"]

    conn = sqlite3.connect(_scratch_archive_db)
    rows = conn.execute("SELECT platform, video_id, status, archive_path FROM videos").fetchall()
    conn.close()
    assert len(rows) == 6
    assert all(status == "known" and archive_path is None for _, _, status, archive_path in rows)

@pytest.mark.asyncio
async def test_warm_cache_hit_marks_no_priority(client, _fake_platform_services, monkeypatch):
    """Gap 3a: a warm L1 panel open must perform ZERO priority DB writes, and a
    refresh path must mark only the requested platforms (not all three)."""
    marks: list[str] = []
    monkeypatch.setattr(
        channels, "mark_channel_priority", lambda p, s: marks.append(f"{p}/{s}")
    )

    first = await client.get(_videos_url(100), timeout=10.0)
    assert first.status_code == 200
    # miss path: all three wanted platforms marked
    assert sorted(marks) == ["kick/titiltei", "twitch/titiltei", "youtube/@titiltei"]

    marks.clear()
    second = await client.get(_videos_url(100), timeout=10.0)
    assert second.status_code == 200
    # (the bg YouTube warm re-caches with refreshing=False — compare rows)
    assert second.json()["videos"] == first.json()["videos"]
    assert marks == [], f"warm cache hit performed priority writes: {marks}"

    # force refresh bypasses the cache: only the requested platform is marked
    marks.clear()
    forced = await client.get(_videos_url(100, force="1", platforms="Twitch"), timeout=10.0)
    assert forced.status_code == 200
    assert marks == ["twitch/titiltei"], f"expected twitch-only mark, got {marks}"


@pytest.mark.asyncio
async def test_force_refetches_even_when_index_exists(client, _fake_platform_services):
    """A forced refresh re-fetches every platform — it never answers stale cache.

    The fetch itself is paint-budgeted (routers/channels.py
    _FORCE_PAINT_BUDGET_SEC, MEASURED 2026-11-27: a forced read of a slow
    source painted nothing for 10 s), so a `refreshing: False` on the FIRST
    response would encode this machine's speed rather than the contract. The
    contract this arm owns is "the re-fetch HAPPENS": the flag says so while
    the delta runs, and the calls list proves it after the drain.
    """
    calls = _fake_platform_services

    await client.get(_videos_url(100), timeout=10.0)
    # Cold YouTube is backgrounded on the first fetch; let it land so the
    # forced fetch sees a warm index and re-fetches all three platforms.
    await _drain_youtube_warm(3)
    forced = await client.get(_videos_url(100, force="1"), timeout=10.0)
    assert forced.status_code == 200
    body = forced.json()
    assert len(body["videos"]) == 6, "the grid is served from the index, nothing waits"

    deadline = asyncio.get_event_loop().time() + 30.0
    while body["refreshing"]:
        await asyncio.sleep(0.25)
        body = (await client.get(_videos_url(90), timeout=10.0)).json()
        assert asyncio.get_event_loop().time() < deadline, "the forced refresh never landed"
    assert calls == ["Kick", "Twitch", "YouTube", "YouTube", "Kick", "Twitch", "YouTube", "YouTube"], (
        "a forced refresh must re-fetch all three platforms, index or not")


@pytest.mark.asyncio
async def test_stale_snapshot_serves_index_and_refreshes_in_background(client, _fake_platform_services, _scratch_archive_db):
    calls = _fake_platform_services

    await client.get(_videos_url(100), timeout=10.0)
    # Cold YouTube is backgrounded; drain it so the youtube snapshot is fresh
    # before we age everything below (else the bg revisit re-freshens it).
    await _drain_youtube_warm(3)
    assert calls == ["Kick", "Twitch", "YouTube", "YouTube"]

    # Age the snapshots so the next request sees them stale.
    conn = sqlite3.connect(_scratch_archive_db)
    conn.execute("UPDATE channel_snapshots SET fetched_at = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()
    assert all(
        channel_snapshot_age_sec(p, c) is not None and channel_snapshot_age_sec(p, c) > 1e8
        for p, c in [("kick", "titiltei"), ("twitch", "titiltei"), ("youtube", "@titiltei")]
    )

    # New limit to dodge the L1 cache: index serves instantly, refreshing=True,
    # and the delta fetch runs in the background.
    stale = await client.get(_videos_url(77), timeout=10.0)
    assert stale.status_code == 200
    body = stale.json()
    assert len(body["videos"]) == 6
    assert body["refreshing"] is True
    # refreshing=True already proves the blocking fetch did NOT run (a
    # blocking fetch would leave bg_set empty and flip refreshing False).
    # The background delta task may legitimately have started its fetches
    # by now — asserting the calls list here would race it.

    # Let the background delta task finish (it also fetches platform
    # language clues, so it is slower than the fake fetch alone — poll
    # instead of assuming a wall-clock budget).
    deadline = asyncio.get_event_loop().time() + 30.0
    while True:
        await asyncio.sleep(0.25)
        fresh = await client.get(_videos_url(88), timeout=10.0)
        if fresh.json()["refreshing"] is False:
            break
        assert asyncio.get_event_loop().time() < deadline, "background refresh never completed"
    assert calls == ["Kick", "Twitch", "YouTube", "YouTube", "Kick", "Twitch", "YouTube", "YouTube"]

    # After the background merge the snapshot is fresh again.
    assert fresh.json()["refreshing"] is False


@pytest.mark.asyncio
async def test_route_upsert_never_clobbers_archive_fields(client, _fake_platform_services, _scratch_archive_db):
    # A row owned by the download pipeline: has a file on disk, marked ready.
    upsert_video({
        "platform": "kick",
        "video_id": "k1",
        "channel": "titiltei",
        "title": "Old title",
        "kind": "vod",
        "started_at": "2026-08-01T00:00:00Z",
        "archive_path": "C:/vods/k1.mp4",
        "canonical_key": "k1-canonical",
        "status": "ready",
    })

    forced = await client.get(_videos_url(100, force="1"), timeout=10.0)
    assert forced.status_code == 200

    row = get_conn().execute(
        "SELECT title, archive_path, canonical_key, status FROM videos WHERE platform='kick' AND video_id='k1'"
    ).fetchone()
    assert row["title"] == "Kick 1"          # list metadata refreshed
    assert row["archive_path"] == "C:/vods/k1.mp4"
    assert row["canonical_key"] == "k1-canonical"
    assert row["status"] == "ready"          # archive state untouched


def test_snapshot_helper_roundtrip():
    touch_channel_snapshot("kick", "titiltei")
    age = channel_snapshot_age_sec("kick", "titiltei")
    assert age is not None and age < 5.0
    assert channel_snapshot_age_sec("kick", "nobody") is None


def test_merge_youtube_playlists_streams_win_on_id():
    vods = [{"id": "a", "content_kind": "vod"}, {"id": "b", "content_kind": "vod"}]
    streams = [
        {"id": "s", "content_kind": "stream"},
        # same video id as a /videos row — the streams-tab classification
        # (was_live) must win over the flat /videos row's 'vod'
        {"id": "a", "content_kind": "stream"},
    ]
    merged = channels.merge_youtube_playlists(vods, streams)
    by_id = {v["id"]: v for v in merged}
    assert set(by_id) == {"a", "b", "s"}
    assert by_id["a"]["content_kind"] == "stream"
    assert by_id["b"]["content_kind"] == "vod"
    assert by_id["s"]["content_kind"] == "stream"


@pytest.mark.asyncio
async def test_vods_fetch_merges_streams_tab_and_persists_stream_kind(
    client, _scratch_archive_db, monkeypatch
):
    """The /videos fetch must also pull the /streams tab so recorded
    broadcasts show in the channel panel, and persist them with kind
    'stream' (not flattened to 'vod')."""
    def playlist_aware(ref, limit, playlist="videos", enrich=True, return_has_more=False):
        if playlist == "streams":
            items = [{
                "id": "s1", "platform": "YouTube", "title": "Stream 1",
                "duration": 14814, "duration_string": "4:06:54",
                "created_at": "2026-07-01T00:00:00Z", "views": 744,
                "thumbnail_url": "https://yt-thumb/s1",
                "url": "https://www.youtube.com/watch?v=s1", "channel": ref,
                "content_kind": "stream",
            }]
        else:
            items = [{
                "id": "u1", "platform": "YouTube", "title": "Upload 1",
                "duration": 300, "duration_string": "0:05:00",
                "created_at": "2026-08-01T00:00:00Z", "views": 20,
                "thumbnail_url": "https://yt-thumb/u1",
                "url": "https://www.youtube.com/watch?v=u1", "channel": ref,
                "content_kind": "vod",
            }]
        if return_has_more:
            return items, False
        return items

    monkeypatch.setattr(channels, "youtube_list_channel_videos_sync", playlist_aware)

    resp = await client.get(_videos_url(100, platforms="YouTube"), timeout=10.0)
    assert resp.status_code == 200
    body = resp.json()
    # YouTube is cold → the /videos + /streams crawl runs in the background;
    # the first response is the empty index + refreshing=True.
    assert body["videos"] == []
    assert body["refreshing"] is True
    await _drain_youtube_warm(2)
    # A warm (indexed) fetch now serves the merged /videos + /streams list.
    warm = await client.get(_videos_url(50, platforms="YouTube"), timeout=10.0)
    assert warm.status_code == 200
    kinds = {v["id"]: v["content_kind"] for v in warm.json()["videos"]}
    assert kinds == {"u1": "vod", "s1": "stream"}

    row = get_conn().execute(
        "SELECT kind, duration_sec FROM videos WHERE platform='youtube' AND video_id='s1'"
    ).fetchone()
    assert row is not None
    assert row["kind"] == "stream"
    assert row["duration_sec"] == 14814


@pytest.mark.asyncio
async def test_vods_excludes_watchdog_synthetic_rows(
    client, _fake_platform_services, _scratch_archive_db
):
    """Watchdog chat-capture rows use synthetic ids (<platform>-live-<slug>-<ms>)
    with no real video behind them — the channel API must never return them
    (they used to leak dead watch URLs into the UI: WS-5)."""
    upsert_channel_video({
        "platform": "twitch",
        "video_id": "1234567890",
        "channel": "titiltei",
        "title": "Real VOD",
        "kind": "vod",
        "started_at": "2026-08-01T00:00:00Z",
    })
    upsert_video({
        "platform": "twitch",
        "video_id": "twitch-live-titiltei-1785788650977",
        "channel": "titiltei",
        "title": "Twitch live capture",
        "kind": "live",
        "started_at": "2026-08-01T00:00:00Z",
    })
    upsert_video({
        "platform": "kick",
        "video_id": "kick-live-titiltei-1785788650972",
        "channel": "titiltei",
        "title": "Kick live capture",
        "kind": "live",
        "started_at": "2026-08-01T00:00:00Z",
    })

    # Twitch-only: the index already holds a real row, so the response is
    # served from the accumulated index (no blocking fetch).
    resp = await client.get(_videos_url(50, platforms="Twitch"), timeout=10.0)
    assert resp.status_code == 200
    ids = [v["id"] for v in resp.json()["videos"]]
    assert "1234567890" in ids
    assert "twitch-live-titiltei-1785788650977" not in ids

    # All platforms: the Kick synthetic row must not leak either (Kick has no
    # real index rows, so the fake fetcher supplies the real ones).
    resp_all = await client.get(_videos_url(50), timeout=10.0)
    assert resp_all.status_code == 200
    ids_all = [v["id"] for v in resp_all.json()["videos"]]
    assert not any(vid.startswith(("twitch-live-", "kick-live-", "youtube-live-")) for vid in ids_all)
    assert "kick-live-titiltei-1785788650972" not in ids_all

    # Regression guard: synthetic rows stay STORED (chat history) — only the
    # API responses exclude them.
    stored = get_conn().execute(
        "SELECT COUNT(*) AS n FROM videos WHERE video_id LIKE '%-live-%'"
    ).fetchone()
    assert stored["n"] == 2


@pytest.mark.asyncio
async def test_an_index_only_mention_row_never_becomes_a_vod(
    client, _fake_platform_services, _scratch_archive_db
):
    """Class 3 (runs/TC-20261027-preview-3s.md §189.4): the archive's mentions
    index is not a video.

    MEASURED 2026-11-11: the live archive holds 13 rows whose `video_id` is
    `mention-<channel>` (kind='vod', canonical_key NULL, title "Mentions in
    #<channel>"). `/api/channel/videos` turned them into
    `https://www.twitch.tv/videos/mention-<slug>` payload items - a row a human
    can click with no media behind it - on exactly the channels whose platform
    list answered nothing (anabiasos, harufoxy, kawahri).

    Red on the pre-fix code: delete `or _is_index_only_video_id(vid)` at
    `routers/channels.py` `_index_rows_by_platform` and this returns the row.
    """
    upsert_channel_video({
        "platform": "twitch",
        "video_id": "mention-titiltei",
        "channel": "titiltei",
        "title": "Mentions in #titiltei",
        "kind": "vod",
        "status": "known",
    })

    r = await client.get(_videos_url(100, platforms="Twitch", force="1"), timeout=10.0)
    assert r.status_code == 200
    videos = r.json()["videos"]
    ids = [v["id"] for v in videos]
    assert "mention-titiltei" not in ids, ids
    assert all("mention-" not in (v.get("url") or "") for v in videos), videos


@pytest.mark.asyncio
async def test_content_archives_returns_only_broadcast_archives(client, monkeypatch, _scratch_archive_db):
    """`content=archives` must serve archives ONLY, and must never present an
    UNKNOWN type as an archive.

    Twitch's `user.videos` connection is type-agnostic: measured 2026-11-12,
    `naguura`'s newest 300 rows are 117 ARCHIVE + 180 HIGHLIGHT + 3 UPLOAD and
    `towelliee`'s first page mixes 15 ARCHIVE with 10 HIGHLIGHT. The route used
    to branch only on `clips`/`streams`, so `content=archives` fell silently
    into the generic `vods` branch and the caller got the mixed list with
    nothing on the row saying which was which — a consumer treating a highlight
    as a full broadcast then used a bogus resume offset/duration.
    """
    mixed = [
        {"id": "a1", "title": "Broadcast 1", "duration": 7200, "created_at": "2026-08-03T00:00:00Z",
         "views": 1, "thumbnail_url": "https://t/1", "broadcast_type": "ARCHIVE"},
        {"id": "h1", "title": "Highlight 1", "duration": 120, "created_at": "2026-08-02T00:00:00Z",
         "views": 9, "thumbnail_url": "https://t/2", "broadcast_type": "HIGHLIGHT"},
        {"id": "a2", "title": "Broadcast 2", "duration": 9000, "created_at": "2026-08-01T00:00:00Z",
         "views": 2, "thumbnail_url": "https://t/3", "broadcast_type": "ARCHIVE"},
    ]
    seen: list = []

    def fake_twitch(login, limit, return_has_more=False, broadcast_types=None, **kw):
        seen.append(broadcast_types)
        rows = [r for r in mixed
                if not broadcast_types or r["broadcast_type"] in broadcast_types]
        return rows, False

    monkeypatch.setattr(channels, "twitch_list_channel_videos_sync", fake_twitch)

    r = await client.get(_videos_url(50, platforms="Twitch", content="archives", force="1"), timeout=10.0)
    assert r.status_code == 200
    body = r.json()
    assert body["content"] == "archives"
    rows = body["videos"]
    assert [v["id"] for v in rows] == ["a1", "a2"], rows
    assert all(v["broadcast_type"] == "ARCHIVE" for v in rows), rows
    assert seen and seen[0] == ["ARCHIVE"], seen

    # `vods` keeps the mixed list AND names each row's type.
    seen.clear()
    r2 = await client.get(_videos_url(50, platforms="Twitch", content="vods", force="1"), timeout=10.0)
    mixed_rows = r2.json()["videos"]
    assert [v["id"] for v in mixed_rows] == ["a1", "h1", "a2"], mixed_rows
    assert {v["broadcast_type"] for v in mixed_rows} == {"ARCHIVE", "HIGHLIGHT"}
    assert seen and seen[0] is None, seen


@pytest.mark.asyncio
async def test_streams_serves_the_index_before_a_slow_youtube_crawl(
    client, _fake_platform_services, _scratch_archive_db
):
    """`content=streams` must answer from the disk index, not wait on a crawl.

    MEASURED 2026-11-25 on the owner's channel (`cellbitlives`): the YouTube
    `/streams` crawl took 22.8 s cold, and the branch answered ONLY from it —
    the YouTube-only "VODs" tab showed an empty grid for every one of those
    seconds, which is the owner's "mostra ZERO vods". The index read answers in
    milliseconds and the vods branch already works this way.
    """
    upsert_channel_video({
        "platform": "youtube",
        "video_id": "41k67p7_XLA",
        "channel": "@titiltei",
        "title": "CELLBIT JOGANDO GTA 6",
        "kind": "stream",
        "started_at": "2026-11-25T03:51:43+00:00",
        "duration_sec": 26300,
    })
    calls = _fake_platform_services

    r = await client.get(_videos_url(24, platforms="YouTube", content="streams"), timeout=10.0)
    assert r.status_code == 200
    body = r.json()
    ids = [v["id"] for v in body["videos"]]
    assert "41k67p7_XLA" in ids, body
    row = next(v for v in body["videos"] if v["id"] == "41k67p7_XLA")
    assert row["content_kind"] == "stream"
    assert row["url"] == "https://www.youtube.com/watch?v=41k67p7_XLA"
    # The index WAS the answer: no blocking crawl, no error banner.
    assert "YouTube" not in (body.get("per_platform_errors") or {})
    assert "YouTube" not in calls

    # A channel with NO index rows still crawls, and is not left empty.
    calls.clear()
    fresh_url = "/api/channel/videos?" + "&".join(
        f"{k}={v}" for k, v in {
            "url": "freshyt",
            "limit": "24",
            "days": "0",
            "platforms": "YouTube",
            "content": "streams",
            "youtube_slug": "@freshyt",
            "force": "1",
        }.items()
    )
    r2 = await client.get(fresh_url, timeout=10.0)
    assert r2.status_code == 200
    ids2 = [v["id"] for v in r2.json()["videos"]]
    assert "y1" in ids2, ids2
    assert "YouTube" in calls
