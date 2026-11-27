"""Live preview UX hardening — regression tests for the persona night shift.

Covers the two user-facing frictions found exercising the preview routes as a
real user (backend dev 7897):

1. POST /api/preview/live used to accept ANY http(s) URL — a channel page
   (twitch.tv/xqc) or a watch URL created a session that later served the
   Twitch HTML page through master.m3u8 with HTTP 200 while hls.js spun.
   Now: non-.m3u8 URLs are rejected 400 with an actionable reason.

2. GET /api/preview/session/{id}/status used to report all-green
   (mux_ready/playlist_ready/segment_buffer_ready true) even when the live
   upstream master/media resolve had already failed (403/404 upstream) — the
   player just spun. Now live sessions expose ``live_upstream_error`` ('' =
   healthy) recorded by the background prewarm, cleared on rotate.
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from httpx import ASGITransport, AsyncClient

from app import app


@pytest.fixture()
def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_live_rejects_channel_page_url(client):
    """A Twitch channel page is not an HLS playlist — 400 with a reason that
    tells the user what to do (resolve the master via /api/live first)."""
    resp = await client.post(
        "/api/preview/live",
        json={"url": "https://www.twitch.tv/xqc", "platform": "twitch"},
     timeout=10.0)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert ".m3u8" in detail
    assert "/api/live/" in detail


async def test_live_rejects_watch_page_url(client):
    """A YouTube watch URL is not an HLS playlist — same 400 contract."""
    resp = await client.post(
        "/api/preview/live",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
        },
     timeout=10.0)
    assert resp.status_code == 400


async def test_live_empty_url_keeps_original_error(client):
    resp = await client.post("/api/preview/live", json={"url": "", "platform": "twitch"}, timeout=10.0)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Live preview requires a master.m3u8 url"


def _live_session(platform: str = "twitch"):
    from services.preview_service import PreviewSession, get_session
    import services.preview.session as session_mod

    # entry_url carries a host, exactly as POST /api/live leaves it: readiness is
    # `_servability_error`'s answer (session.py:56), which looks for a custom
    # master, an entry host, a window master or a warm head. With entry_url=""
    # the fixture described a session that could never serve a master, so
    # mux_ready answered False for a reason unrelated to the 403 under test.
    session = PreviewSession(
        session_id="a" * 16,
        vod_url="https://usher.ttvnw.net/api/channel/hls/xqc.m3u8",
        master_url="https://usher.ttvnw.net/api/channel/hls/xqc.m3u8",
        entry_url="https://usher.ttvnw.net/api/channel/hls/xqc.m3u8",
        platform=platform,
        is_live=True,
    )
    session_mod.get_session = lambda sid: session
    return session


async def test_status_reports_live_upstream_error(client, monkeypatch):
    """When the background prewarm fails, the status poll must say so."""
    session = _live_session()
    session.live_upstream_error = (
        "upstream HTTP 403 for https://usher.ttvnw.net/api/channel/hls/xqc.m3u8"
    )
    resp = await client.get(f"/api/preview/session/{session.session_id}/status", timeout=10.0)
    assert resp.status_code == 200
    body = resp.json()
    assert "403" in body["live_upstream_error"]
    # The legacy fields stay untouched (VOD pollers rely on them).
    assert body["mux_ready"] is True


async def test_status_drops_a_ttfb_timeout_once_the_playlist_plays(client):
    """A 1.5 s TTFB timeout describes the ATTEMPT, not the stream.

    MEASURED 2026-11-11 (gate run, `live#2`, Twitch caedrel): the prewarm's fast
    budget expired and wrote "Upstream sent no response headers within 1.5s ...",
    while the same fetch finished at 1 859 ms and the player then served the
    master in 235 ms (`playlist_serve path=join_hit`). The popup polls this field
    BEFORE media, so it painted "Falha na reprodução ao vivo" over a session that
    was about to play. A timeout must therefore be void as soon as the playlist
    is ready; a hard verdict (403, not-live) must keep standing.
    """
    import services.preview.hls as hls_mod

    arrived = b"#EXTM3U\n#EXT-X-VERSION:3\n"
    session = _live_session()
    session.live_upstream_error = (
        "Upstream sent no response headers within 1.5s for "
        "https://usher.ttvnw.net/api/channel/hls/caedrel.m3u8?allow_source=true"
    )
    original = hls_mod._playlist_cached
    hls_mod._playlist_cached = lambda *a, **k: arrived
    try:
        resp = await client.get(f"/api/preview/session/{session.session_id}/status", timeout=10.0)
    finally:
        hls_mod._playlist_cached = original
    assert resp.status_code == 200
    body = resp.json()
    assert body["live_upstream_error"] == "", body["live_upstream_error"]
    # ...and it is cleared on the session, not merely hidden from one poll.
    assert not (session.live_upstream_error or "")

    # The same timeout with NO body landed is still an ANSWER.
    session2 = _live_session()
    session2.live_upstream_error = (
        "Upstream sent no response headers within 1.5s for "
        "https://usher.ttvnw.net/api/channel/hls/caedrel.m3u8"
    )
    hls_mod._playlist_cached = lambda *a, **k: None
    try:
        resp2 = await client.get(f"/api/preview/session/{session2.session_id}/status", timeout=10.0)
    finally:
        hls_mod._playlist_cached = original
    assert "no response headers" in resp2.json()["live_upstream_error"]


async def test_status_healthy_live_session_has_empty_error(client):
    session = _live_session()
    resp = await client.get(f"/api/preview/session/{session.session_id}/status", timeout=10.0)
    assert resp.status_code == 200
    body = resp.json()
    assert body["live_upstream_error"] == ""


async def test_status_vod_session_reports_empty_live_error(client):
    """Non-live sessions carry the field as '' (pydantic default) — the
    meaningful contract: only a failed live upstream yields non-empty."""
    session = _live_session()
    session.is_live = False
    resp = await client.get(f"/api/preview/session/{session.session_id}/status", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["live_upstream_error"] == ""


async def test_rotate_clears_stale_upstream_error(monkeypatch):
    """A successful rotation swaps the upstream — the old failure reason is
    stale and must be cleared so the next poll re-evaluates."""
    import routers.preview as preview_router
    from services.preview_service import PreviewSession
    import services.preview.session as session_mod

    session = PreviewSession(
        session_id="b" * 16,
        vod_url="https://usher.ttvnw.net/api/channel/hls/xqc.m3u8",
        master_url="https://usher.ttvnw.net/api/channel/hls/xqc.m3u8",
        entry_url="",
        platform="twitch",
        is_live=True,
    )
    session.live_upstream_error = "upstream HTTP 403 for old master"
    monkeypatch.setattr(preview_router, "get_session", lambda sid: session)
    monkeypatch.setattr(
        "services.live_capture.probe_twitch_live_master",
        lambda login, **kw: {
            "url": f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?token=fresh",
            "headers": {"Referer": "https://www.twitch.tv/"},
            "player_type": "embed",
            "ad_free": False,
        },
    )
    out = preview_router._rotate_live_twitch_session(session.session_id, None)
    assert out["ok"] is True
    assert session.live_upstream_error is None


async def test_prewarm_failure_is_recorded_on_session(client, monkeypatch):
    """The background prewarm records its failure on the session (the same
    reason /status then exposes) instead of only logging at DEBUG."""
    from services.preview_service import create_live_session
    import services.preview.session as session_mod

    def fake_proxy_playlist(session_id, upstream_url):
        raise RuntimeError("upstream HTTP 403 for fake-dead-cdn.example")

    def fake_resolve_entry(session, entry_url, prefer_height=720):
        raise RuntimeError("upstream HTTP 403 for fake-dead-cdn.example")

    monkeypatch.setattr(
        "services.preview.hls.proxy_playlist", fake_proxy_playlist
    )
    monkeypatch.setattr(session_mod, "_resolve_preview_entry", fake_resolve_entry)
    monkeypatch.setattr(session_mod, "_hosts_for_url", lambda url: set())

    # create_live_session spawns a daemon prewarm thread that hits the fakes
    # through its private pool; give it a moment to record the failure.
    import time

    session = create_live_session(
        "https://usher.ttvnw.net/api/channel/hls/xqc.m3u8", {}, "twitch"
    )
    for _ in range(60):
        if session.live_upstream_error:
            break
        time.sleep(0.05)
    try:
        assert "403" in (session.live_upstream_error or ""), session.live_upstream_error
    finally:
        # Never leak the throwaway session into the shared manager registry.
        session.closed = True
        import shutil

        shutil.rmtree(session.cache_dir, ignore_errors=True)


async def test_status_drops_a_hard_403_once_a_local_master_exists(client):
    """A prewarm edge that 403'd is noise when the session's own master is built.

    MEASURED 2026-11-12 (owner-browser arms, Kick MANDIOCAA): the prewarm wrote
    `upstream HTTP 403 for https://fa723fc1b171.us-west-2.playback.live-video.net/...`
    while the SAME session served its synthetic master in 277 ms and its first
    rung in 139 ms / 4 021 B. `/status` kept the 403, the popup appended it to
    "Live playback failed", and the arm reported NO MEDIA on a stream whose
    manifest parsed at 37 ms. `custom_master` is built only from the client's
    resolved variants - the channel is live - so the 403 must be void.
    """
    session = _live_session()
    session.custom_master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000\n"
        "/api/preview/hls/aaaaaaaaaaaaaaaa/resource?id=deadbeef\n"
    )
    session.live_upstream_error = (
        "upstream HTTP 403 for https://fa723fc1b171.us-west-2.playback.live-video.net/api/video/v1"
    )
    resp = await client.get(f"/api/preview/session/{session.session_id}/status", timeout=10.0)
    assert resp.status_code == 200
    body = resp.json()
    assert body["live_upstream_error"] == "", body["live_upstream_error"]
    assert not (session.live_upstream_error or "")


def test_live_preview_master_lists_the_whole_ladder() -> None:
    """A live preview must be able to CLIMB, not just open small.

    ``LIVE_PREVIEW_MAX_HEIGHT = 480`` answers "which rung does the popup open
    on" — the first frame is a decode event, and the 1080p rung burned 5-9 s to
    first paint against 244 ms for 360p (measured 2026-10-30, @gaules/live).
    It was implemented as if it also answered "what quality may the viewer
    reach": the master listed the small rung ALONE, so a live preview was
    permanently 480p with no ABR and no upgrade.

    The contract this pins: the master carries EVERY rung, the opening one
    first. The rest cost nothing at first frame because hls.js sorts by bitrate
    and starts on the lowest level (`test_master_lowest_first`).

    The negative arm is the second half: with NO ladder the master must still
    list exactly one rung — that is the Twitch/Kick path, which serves a real
    upstream master rather than a synthetic one.
    """
    import tempfile
    from pathlib import Path

    from services.preview.session import PreviewSession, _apply_live_preview_master

    ladder = [
        {"height": 360, "url": "https://cdn.example/360.m3u8", "width": 640,
         "tbr": 800.0, "muxed": False},
        {"height": 720, "url": "https://cdn.example/720.m3u8", "width": 1280,
         "tbr": 2500.0, "muxed": False},
        {"height": 1080, "url": "https://cdn.example/1080.m3u8", "width": 1920,
         "tbr": 6000.0, "muxed": False},
    ]
    sess = PreviewSession(
        session_id="ladder01", vod_url="", platform="YouTube", master_url="",
        entry_url="https://cdn.example/360.m3u8",
        cache_dir=Path(tempfile.mkdtemp()), crop_start=0, crop_end=60,
    )
    _apply_live_preview_master(
        sess, "https://cdn.example/360.m3u8", "https://cdn.example/a.m4a", 360, ladder
    )
    assert [h for h, _u in sess.variant_entries] == [360, 720, 1080], sess.variant_entries
    assert sess.custom_master.count("#EXT-X-STREAM-INF") == 3
    # The OPENING rung is the one the caller named, and it comes first.
    assert sess.entry_url.endswith("360.m3u8")
    assert sess.custom_master.index("640x360") < sess.custom_master.index("1920x1080")
    # Every rung points at the proxy, never at the CDN.
    assert "cdn.example" not in sess.custom_master

    # NEGATIVE ARM: no ladder -> exactly one rung, exactly as before.
    solo = PreviewSession(
        session_id="ladder02", vod_url="", platform="Twitch", master_url="",
        entry_url="https://cdn.example/x.m3u8",
        cache_dir=Path(tempfile.mkdtemp()), crop_start=0, crop_end=60,
    )
    _apply_live_preview_master(solo, "https://cdn.example/x.m3u8", None, 0)
    assert solo.custom_master.count("#EXT-X-STREAM-INF") == 1
