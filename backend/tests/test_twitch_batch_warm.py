"""A Twitch VOD in the grid's warm batch is actually resolved, bounded.

Measured 2026-11-07: the `vod` arm of scripts/verify-live-preview-3s.mjs reads a
Twitch VOD click, and the click's own POST /api/preview/session spent 985 ms
inside `get_vod_playback_sync` (1 515 ms cold / 0 ms cached on this box). The
only warm that existed started on the VOD row's HOVER, 350 ms before the click,
so the click always joined a resolve it had just started. The batch warm was
YouTube-only, and the reason was a client-side regex.

Live A/B against the running API after the fix: warmed VOD auth
`session_resolved server_ms=140`, cold VOD `797`.

These tests pin the three things that make that safe: the Twitch branch runs the
playback resolve, it never runs for a YouTube URL, and it is capped so a grid
with 40 saved channels cannot become an extract storm.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

TWITCH_VOD = "https://www.twitch.tv/videos/2913537299"
YOUTUBE = "https://www.youtube.com/watch?v=cGohSg8mOfo"


def _fresh_module():
    import importlib

    sys.modules.pop("routers.preview", None)
    return importlib.import_module("routers.preview")


def test_a_twitch_vod_is_recognised_and_a_channel_page_is_not():
    mod = _fresh_module()
    assert mod._is_twitch_vod_url(TWITCH_VOD)
    assert mod._is_twitch_vod_url("https://WWW.Twitch.tv/videos/2913537299")
    assert not mod._is_twitch_vod_url("https://www.twitch.tv/titiltei")
    assert not mod._is_twitch_vod_url(YOUTUBE)


def _drive(mod, urls, monkeypatch):
    """Run the handler and return (response, list of resolved urls)."""
    resolved: list[str] = []

    def fake_get_vod_playback_sync(url, origin="auto", **kwargs):
        resolved.append(url)
        return ("https://usher.example/vod.m3u8", {}, [])

    async def fake_kickoff(url, prefer_height=360):
        return None

    monkeypatch.setattr(
        "services.twitch_gql_service.get_vod_playback_sync",
        fake_get_vod_playback_sync,
    )
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm", fake_kickoff
    )
    req = mod.PreviewBatchWarmRequest(urls=urls, prefer_height=360)

    async def run():
        body = await mod.preview_warm_batch(req)
        # The twitch resolve is deliberately NOT awaited by the handler, so the
        # test drains the tasks it left behind instead of closing the loop on
        # them (which would cancel them before they ever ran).
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.wait(pending, timeout=2.0)
        return body

    body = asyncio.run(run())
    return body, resolved


def test_a_twitch_vod_in_the_batch_is_resolved(monkeypatch):
    mod = _fresh_module()
    body, resolved = _drive(mod, [TWITCH_VOD], monkeypatch)
    assert resolved == [TWITCH_VOD]
    assert body["twitch"] == 1
    # No YouTube work when the batch held no YouTube URL.
    assert "warmed" in body


def test_youtube_urls_never_reach_the_twitch_resolve(monkeypatch):
    mod = _fresh_module()
    _body, resolved = _drive(mod, [YOUTUBE], monkeypatch)
    assert resolved == []


def test_the_twitch_warm_is_capped(monkeypatch):
    mod = _fresh_module()
    urls = [f"https://www.twitch.tv/videos/2913537{300 + i}" for i in range(9)]
    body, resolved = _drive(mod, urls, monkeypatch)
    assert len(resolved) == mod._TWITCH_BATCH_WARM_MAX
    assert body["twitch"] == mod._TWITCH_BATCH_WARM_MAX


def test_a_cached_playback_lets_the_create_wait_for_a_complete_body(monkeypatch):
    """The click must not be handed `resolving: true` for a body 60 ms away.

    Measured 2026-11-07: with the playback cached the session resolves in
    141-172 ms, and the 80 ms inline wait answered `resolving: true` anyway.
    """
    from services.preview import session as S

    monkeypatch.setattr(
        "services.twitch_gql_service.vod_playback_is_cached", lambda url: True
    )
    assert (
        S._inline_wait_for(TWITCH_VOD, S._PREVIEW_PENDING_INLINE_WAIT_SEC)
        == S._PREVIEW_PENDING_INLINE_WARM_WAIT_SEC
    )


def test_an_uncached_playback_keeps_the_eighty_millisecond_ceiling(monkeypatch):
    from services.preview import session as S

    monkeypatch.setattr(
        "services.twitch_gql_service.vod_playback_is_cached", lambda url: False
    )
    assert (
        S._inline_wait_for(TWITCH_VOD, S._PREVIEW_PENDING_INLINE_WAIT_SEC)
        == S._PREVIEW_PENDING_INLINE_WAIT_SEC
    )


def test_a_caller_supplied_wait_is_never_resized(monkeypatch):
    from services.preview import session as S

    monkeypatch.setattr(
        "services.twitch_gql_service.vod_playback_is_cached", lambda url: True
    )
    assert S._inline_wait_for(TWITCH_VOD, 2.0) == 2.0


def test_a_youtube_url_is_never_resized(monkeypatch):
    from services.preview import session as S

    monkeypatch.setattr(
        "services.twitch_gql_service.vod_playback_is_cached", lambda url: True
    )
    assert (
        S._inline_wait_for(YOUTUBE, S._PREVIEW_PENDING_INLINE_WAIT_SEC)
        == S._PREVIEW_PENDING_INLINE_WAIT_SEC
    )
