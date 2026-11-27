"""The per-click live resolve must be paid ONCE, and a failure must never stick.

Measured 2026-11-10 against the live API on :7897, plain HTTP, each call its own
request: ``GET /api/live/twitch?login=zackrawrr`` cost 3 436 / 6 533 / 6 445 ms
on three consecutive calls — every click on a live Twitch tile re-paid the whole
resolve (GQL live-status + a freshly minted usher master) before the player could
ask for a master. ``GET /api/live/kick?slug=nicklink`` cost 936 ms then 113 ms,
because kick_api_service memoises its channel read.

These arms bind the fix, in the order they were measured:

* two clicks inside the TTL reach the upstream extractor ONCE (RED before the
  memo: it reached it twice);
* a failed/offline/blocked resolve is RETRIED upstream on the next call (the
  2026-11-09 defect was an empty payload sitting in a cache for 60 s);
* four simultaneous cold clicks coalesce into ONE upstream call;
* the strip's own warm wave primes the memo, so a click on an already-painted
  tile never pays the resolve (no second warmer thread);
* the TTL expires (the memo is a window, not a permanent answer).
"""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routers import live as live_router  # noqa: E402


def _live_payload(url: str = "https://cdn.example.com/twitch/master.m3u8") -> dict:
    return {
        "url": url,
        "headers": {"Referer": "https://www.twitch.tv/"},
        "title": "some stream",
        "viewers": 42,
        "platform": "Twitch",
        "player_type": "embed",
        "ad_free": True,
    }


@pytest.fixture(autouse=True)
def _isolate_memo():
    """The memo is a module global; one test must never answer for another."""
    with live_router._live_resolve_lock:
        live_router._live_resolve_memo.clear()
        live_router._live_resolve_inflight.clear()
    yield
    with live_router._live_resolve_lock:
        live_router._live_resolve_memo.clear()
        live_router._live_resolve_inflight.clear()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(live_router.router)
    return TestClient(app, raise_server_exceptions=False)


def test_two_clicks_inside_the_ttl_reach_upstream_once(monkeypatch):
    """RED before the memo: the upstream extractor was reached twice."""
    calls: list[str] = []

    def fake_twitch(login: str):
        calls.append(login)
        return _live_payload()

    monkeypatch.setattr(live_router, "twitch_live_info", fake_twitch)

    client = _client()
    first = client.get("/api/live/twitch", params={"login": "SomeChan"}, timeout=10.0)
    second = client.get("/api/live/twitch", params={"login": "somechan"}, timeout=10.0)

    assert first.status_code == 200, first.text[:300]
    assert second.status_code == 200, second.text[:300]
    assert first.json()["is_live"] is True and second.json()["is_live"] is True
    assert second.json()["url"] == first.json()["url"], "the hit must serve the same master"
    assert first.headers["X-Vodrip-Live-Cache"] == "miss", "the first click pays"
    assert second.headers["X-Vodrip-Live-Cache"] == "hit", "the second click must not pay"
    assert calls == ["SomeChan"], f"upstream reached {len(calls)}x: {calls}"


def test_the_ttl_is_a_window_not_a_permanent_answer(monkeypatch):
    """20-30 s, so a rotated token cannot be served for long."""
    assert 20.0 <= live_router._LIVE_RESOLVE_TTL_SEC <= 30.0

    calls: list[str] = []

    def fake_twitch(login: str):
        calls.append(login)
        return _live_payload()

    monkeypatch.setattr(live_router, "twitch_live_info", fake_twitch)

    client = _client()
    assert client.get("/api/live/twitch", params={"login": "ttlchan"}, timeout=10.0).headers[
        "X-Vodrip-Live-Cache"
    ] == "miss"

    key = ("twitch", "ttlchan")
    ts, payload = live_router._live_resolve_memo[key]
    live_router._live_resolve_memo[key] = (ts - live_router._LIVE_RESOLVE_TTL_SEC - 1.0, payload)

    refreshed = client.get("/api/live/twitch", params={"login": "ttlchan"}, timeout=10.0)
    assert refreshed.headers["X-Vodrip-Live-Cache"] == "miss"
    assert len(calls) == 2, f"an expired entry must be re-resolved, calls={calls}"


def test_an_offline_answer_is_not_memoised(monkeypatch):
    """A negative is retried upstream — a cached negative blanks a live grid."""
    answers = [None, _live_payload()]
    calls: list[str] = []

    def fake_twitch(login: str):
        calls.append(login)
        return answers.pop(0)

    monkeypatch.setattr(live_router, "twitch_live_info", fake_twitch)

    client = _client()
    offline = client.get("/api/live/twitch", params={"login": "offlinechan"}, timeout=10.0)
    assert offline.status_code == 200
    assert offline.json()["is_live"] is False
    assert ("twitch", "offlinechan") not in live_router._live_resolve_memo, "a negative was stored"

    recovered = client.get("/api/live/twitch", params={"login": "offlinechan"}, timeout=10.0)
    assert recovered.json()["is_live"] is True, "the second call must retry upstream"
    assert len(calls) == 2, f"the offline answer was served from the memo, calls={calls}"


def test_a_blocked_payload_is_not_memoised(monkeypatch):
    """kick_gate's refusal carries a retry_after_sec — it must not outlive the gate."""
    blocked = {
        "url": "",
        "headers": {},
        "title": "",
        "viewers": 0,
        "platform": "Kick",
        "reason_code": "kick_blocked",
        "retry_after_sec": 40,
        "reason": "Kick blocked by Cloudflare/rate-limit gate — retry in 40s",
    }
    calls: list[str] = []

    def fake_kick(slug: str, *, origin: str = "auto"):
        calls.append(f"{slug}:{origin}")
        return blocked

    monkeypatch.setattr(live_router, "kick_live_info", fake_kick)

    client = _client()
    first = client.get("/api/live/kick", params={"slug": "blockedchan"}, timeout=10.0)
    second = client.get("/api/live/kick", params={"slug": "blockedchan"}, timeout=10.0)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["is_live"] is False and first.json()["reason_code"] == "kick_blocked"
    assert calls == ["blockedchan:user", "blockedchan:user"], f"blocked answer was memoised: {calls}"
    # The warm wave writes into the SAME memo (`_live_resolve_prime`), so its
    # guard is the second door a gate refusal could walk through: it must key on
    # the URL, not on "the resolver returned a dict".
    live_router._live_resolve_prime("kick", "blockedchan", blocked)
    assert ("kick", "blockedchan") not in live_router._live_resolve_memo, (
        "the warm wave primed a blocked payload — a gate refusal would outlive the gate"
    )


def test_a_raising_resolve_leaves_no_inflight_behind(monkeypatch):
    """A raise must not wedge the key: the next click has to try upstream again."""

    def boom(login: str):
        raise RuntimeError("gql down")

    monkeypatch.setattr(live_router, "twitch_live_info", boom)

    with pytest.raises(RuntimeError):
        live_router._live_resolve("twitch", "raisingchan")

    assert ("twitch", "raisingchan") not in live_router._live_resolve_memo
    assert live_router._live_resolve_inflight == {}, "the in-flight slot leaked"


def test_four_simultaneous_cold_clicks_coalesce(monkeypatch):
    """Coalescing matters more than the TTL: 4 clicks -> 1 upstream call."""
    calls: list[str] = []
    entered = threading.Event()

    def slow_twitch(login: str):
        calls.append(login)
        entered.set()
        time.sleep(0.6)  # a cold resolve is 3.4-6.3 s; 0.6 s is enough to overlap
        return _live_payload()

    monkeypatch.setattr(live_router, "twitch_live_info", slow_twitch)

    barrier = threading.Barrier(4)

    def click():
        barrier.wait(timeout=10)
        return live_router._live_resolve("twitch", "coalesced")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result(timeout=30) for f in [pool.submit(click) for _ in range(4)]]

    assert entered.is_set()
    assert len(calls) == 1, f"4 clicks reached upstream {len(calls)}x: {calls}"
    states = [state for _info, state in results]
    assert states.count("miss") == 1, f"exactly one caller pays, states={states}"
    assert states.count("shared") == 3, f"the other three share it, states={states}"
    urls = {info["url"] for info, _state in results}
    assert urls == {"https://cdn.example.com/twitch/master.m3u8"}, urls


def test_the_strip_warm_wave_primes_the_click(monkeypatch):
    """The existing warm wave resolves the tile — the click must not pay again.

    No second warmer: `_fetch_channel_live_payload` IS the strip's warm/reload
    path (boot burst + every `/api/channels/live-status` refresh), so priming
    there is the whole of "pre-resolve the rows already on screen".
    """
    calls: list[str] = []

    def fake_twitch(login: str):
        calls.append(login)
        return _live_payload()

    monkeypatch.setattr(live_router, "twitch_live_info", fake_twitch)

    payload = live_router._fetch_channel_live_payload(
        {"id": "ch_prime", "twitchSlug": "primechan"}
    )
    assert payload["live"], payload
    assert calls == ["primechan"]

    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    hit = _client().get("/api/live/twitch", params={"login": "primechan"})
    assert hit.headers["X-Vodrip-Live-Cache"] == "hit", "the warm wave did not prime the click"
    assert hit.json()["url"] == "https://cdn.example.com/twitch/master.m3u8"
    assert len(calls) == 1, f"the click re-paid the warm resolve: {calls}"
