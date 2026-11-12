"""Three identical `POST /api/preview/live` per click must cost ONE resolution.

Measured 2026-10-24 (governor rate 16.52 %, dev server): a click on a live badge
issues three identical creates - App.tsx's hover pre-warm, the popup's own
create, and (in dev) StrictMode's double effect. They ran concurrently at
2,060 / 2,112 / 2,123 ms, while a single one takes 314 ms: the same upstream
resolution three times, each paying for the other two.

The negative arm is the second test: two DIFFERENT urls must NOT be joined -
a single-flight that collapses unrelated work would be worse than the bug.
"""
import asyncio
from types import SimpleNamespace

import pytest

from routers import preview as P

LIVE_URL = "https://usher.ttvnw.net/api/channel/hls/somechannel.m3u8?token=abc"


def _install_fake_create(monkeypatch, calls, delay=0.05):
    import itertools
    import time

    seq = itertools.count(1)

    def fake_create(url, headers, platform, vod_url, **kwargs):
        n = next(seq)  # captured BEFORE the sleep: both callers read len() otherwise
        calls.append((url, platform))
        # Block the executor thread the way the real resolution does.
        time.sleep(delay)
        return SimpleNamespace(session_id=f"sess{n}")

    monkeypatch.setattr(P, "create_live_session", fake_create)
    monkeypatch.setattr(
        P,
        "_preview_session_response",
        lambda session: {"session_id": session.session_id, "master_url": f"/api/preview/hls/{session.session_id}/master.m3u8"},
    )


def test_concurrent_identical_posts_share_one_resolution(monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_fake_create(monkeypatch, calls)
    P._LIVE_CREATE_INFLIGHT.clear()

    req = P.LivePreviewRequest(url=LIVE_URL, platform="Twitch")

    async def run():
        return await asyncio.gather(P.preview_live(req), P.preview_live(req), P.preview_live(req))

    first, second, third = asyncio.run(run())

    assert len(calls) == 1, f"expected one upstream resolution, got {len(calls)}"
    assert first["session_id"] == second["session_id"] == third["session_id"]
    # The registry must not keep a settled key: the next click is a new create.
    assert P._LIVE_CREATE_INFLIGHT == {}


def test_different_urls_are_not_joined(monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_fake_create(monkeypatch, calls)
    P._LIVE_CREATE_INFLIGHT.clear()

    a = P.LivePreviewRequest(url=LIVE_URL, platform="Twitch")
    b = P.LivePreviewRequest(url=LIVE_URL.replace("somechannel", "otherchannel"), platform="Twitch")

    async def run():
        return await asyncio.gather(P.preview_live(a), P.preview_live(b))

    one, two = asyncio.run(run())

    assert len(calls) == 2, "different streams must resolve independently"
    assert one["session_id"] != two["session_id"]


def test_a_failed_leader_does_not_leave_a_poisoned_key(monkeypatch):
    calls: list[tuple[str, str]] = []

    def boom(url, headers, platform, vod_url, **kwargs):
        calls.append((url, platform))
        raise ValueError("upstream said no")

    monkeypatch.setattr(P, "create_live_session", boom)
    P._LIVE_CREATE_INFLIGHT.clear()

    req = P.LivePreviewRequest(url=LIVE_URL, platform="Twitch")

    async def run():
        with pytest.raises(P.HTTPException) as excinfo:
            await P.preview_live(req)
        assert excinfo.value.status_code == 400
        # A second attempt must run again (not join a dead future).
        with pytest.raises(P.HTTPException):
            await P.preview_live(req)

    asyncio.run(run())
    assert len(calls) == 2
    assert P._LIVE_CREATE_INFLIGHT == {}
