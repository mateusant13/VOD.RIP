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

    def fake_kickoff(url, prefer_height=360, *, source="auto"):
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


def test_the_twitch_warm_is_capped_at_the_task_set(monkeypatch):
    """A wave's platform tail (8 URLs) is never halved on arrival.

    The bound is the task set, and past it the URLs are NAMED in `skipped`
    (measured 2026-11-08: the old 4-URL intake answered a 4-twitch + 4-kick
    batch with `{"warmed":4,"skipped":[<the 4 kick urls>]}`, so half of every
    channel-open wave was refused and never re-offered).
    """
    mod = _fresh_module()
    urls = [f"https://www.twitch.tv/videos/2913537{300 + i}" for i in range(8)]
    body, resolved = _drive(mod, urls, monkeypatch)
    assert len(resolved) == 8
    assert body["twitch"] == 8
    assert body["skipped"] == []

    overflow = [f"https://www.twitch.tv/videos/2914537{300 + i}" for i in range(mod._TWITCH_WARM_MAX_TASKS + 8)]
    body, resolved = _drive(mod, overflow, monkeypatch)
    assert len(resolved) == mod._TWITCH_WARM_MAX_TASKS
    assert body["twitch"] == mod._TWITCH_WARM_MAX_TASKS
    assert body["skipped"] == overflow[mod._TWITCH_WARM_MAX_TASKS:]


def test_a_refused_kick_wave_row_is_named_and_not_counted_as_warmed(monkeypatch):
    """The batch answer must never claim a Kick row it turned away.

    The lane is bounded (one channel's 8 rows). With the intake now at
    `_TWITCH_WARM_MAX_TASKS`, two channels opened inside ~3 min put 16 Kick rows
    against an 8-deep lane — so the refusal is routine, and it has to reach
    `skipped` (the client's "not warmed, retry later") instead of inflating
    `warmed`.
    """
    mod = _fresh_module()
    kick_full = "https://kick.com/titiltei/videos/e49628fa-c77b-4070-b7f8-17845878c7e7"
    kick_ok = "https://kick.com/titiltei/videos/abad56e1-ef50-4ea7-ad1e-1337faaebf1b"
    monkeypatch.setattr(
        mod,
        "_kick_wave_admit",
        lambda urls, height, **kwargs: [u for u in urls if u != kick_ok],
    )

    req = mod.PreviewBatchWarmRequest(urls=[kick_ok, kick_full], prefer_height=360)
    body = asyncio.run(mod.preview_warm_batch(req))

    assert body["skipped"] == [kick_full], body
    assert body["kick"] == 1, body
    assert body["vod"] == 1 and body["warmed"] == 1, body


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


KICK_VOD = "https://kick.com/titiltei/videos/e49628fa-c77b-4070-b7f8-17845878c7e7"


def test_the_batch_hands_the_wave_flag_to_the_kick_lane(monkeypatch):
    """`wave` is the ONLY thing separating a channel open from the sweep.

    The lane's ordering is proved elsewhere; this pins the wire: the flag the
    client set must reach `_kick_wave_admit` as `wave=True`, and its absence as
    `wave=False`.
    """
    mod = _fresh_module()
    seen: list[bool] = []
    monkeypatch.setattr(
        mod,
        "_kick_wave_admit",
        lambda urls, height, **kw: seen.append(kw.get("wave")) or [],
    )

    for flag, expected, url in (
        (True, True, KICK_VOD),
        (False, False, "https://kick.com/titiltei/videos/abad56e1-ef50-4ea7-ad1e-1337faaebf1b"),
    ):
        req = mod.PreviewBatchWarmRequest(urls=[url], wave=flag)
        asyncio.run(mod.preview_warm_batch(req))
        assert seen[-1] is expected, (flag, seen)


def test_a_mistyped_wave_key_is_refused_instead_of_silently_background():
    """`{"wav": true}` must be a 422, not a quiet loss of priority.

    A renamed/typo'd key used to be dropped by pydantic: the request fell back
    to `wave=False`, the opened channel queued behind the sweep, and `tsc` plus
    the whole suite stayed green while the fix was dead on the wire.
    """
    import pytest
    from pydantic import ValidationError

    mod = _fresh_module()
    with pytest.raises(ValidationError):
        mod.PreviewBatchWarmRequest(urls=[KICK_VOD], wav=True)
    # The correct key still parses.
    assert mod.PreviewBatchWarmRequest(urls=[KICK_VOD], wave=True).wave is True


def test_a_frozen_youtube_batch_names_its_rows_instead_of_claiming_them(monkeypatch):
    """A bot-gate freeze is 'not warmed, retry later', never `warmed`.

    Measured 2026-11-09: with the YouTube bot-gate armed, a 3-URL batch answered
    `{"warmed": 3}` while the jobs were skipped inside the executor by the gate;
    24 s later all three still read `ready: false`. The answer must not claim a
    row the gate will refuse — it belongs in `skipped`, which the client already
    treats as "offer it again later".
    """
    mod = _fresh_module()
    urls = [YOUTUBE, "https://www.youtube.com/watch?v=bXmj5_duK_s"]
    scheduled: list[str] = []

    def fake_kickoff(url, prefer_height=360, *, source="auto"):
        scheduled.append(url)
        return None

    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm", fake_kickoff
    )
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: True)
    monkeypatch.setattr("services.yt_gate.gate_remaining_sec", lambda: 1800.0)

    req = mod.PreviewBatchWarmRequest(urls=urls, prefer_height=360)
    body = asyncio.run(mod.preview_warm_batch(req))

    assert body["skipped"] == urls, body
    assert body["warmed"] == 0, body
    assert scheduled == [], "a frozen platform must not be handed to the executor"


def test_an_open_gate_still_schedules_the_same_batch(monkeypatch):
    """The RED control for the test above: same batch, gate OPEN -> scheduled.

    Without this pair a broken `youtube_gate_active` (always True) would satisfy
    the frozen arm while warming nothing, forever.
    """
    mod = _fresh_module()
    urls = [YOUTUBE, "https://www.youtube.com/watch?v=bXmj5_duK_s"]
    scheduled: list[str] = []

    def fake_kickoff(url, prefer_height=360, *, source="auto"):
        scheduled.append(url)
        return None

    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm", fake_kickoff
    )
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)

    req = mod.PreviewBatchWarmRequest(urls=urls, prefer_height=360)
    body = asyncio.run(mod.preview_warm_batch(req))

    assert body["skipped"] == [], body
    assert body["youtube"] == 2 and body["warmed"] == 2, body
    assert scheduled == urls, "an open gate must hand every URL to the executor"


def test_the_hover_warm_refuses_to_claim_a_gated_warm(monkeypatch):
    """`POST /api/preview/warm` must not answer `warmed: true` while frozen.

    Same class as the batch arm above: the gate skips the job inside the
    executor, so the answer is the only place the caller can learn it did not
    happen.
    """
    mod = _fresh_module()
    called: list[str] = []

    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_warm",
        lambda url, **kw: called.append(url),
    )
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: True)
    monkeypatch.setattr("services.yt_gate.gate_remaining_sec", lambda: 42.0)

    body = asyncio.run(mod.preview_warm(mod.PreviewWarmRequest(url=YOUTUBE)))
    # The route also answers `session_available` (a disk fact about the row, not
    # part of the gate claim), so compare the claim's own keys instead of the
    # whole body — the committed expectation predates that key.
    assert {k: body[k] for k in ("warmed", "reason", "retry_in")} == {
        "warmed": False, "reason": "gate", "retry_in": 42.0,
    }, body
    assert called == []
