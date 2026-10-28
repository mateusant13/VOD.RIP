"""Single-flight for the Twitch VOD resolve.

Measured 2026-10-28: the preview create and the row warm ask for the same VOD
within ~0-150 ms of each other. The cache only fills when the leader finishes, so
before this the create ran a second full GQL + Usher round trip and the arm paid
the resolve twice (`session_created server_ms` 359-437 versus 203 when the warm had
already completed).
"""

import threading
import time

import pytest

from services import twitch_gql_service as gql


@pytest.fixture(autouse=True)
def _clean_state():
    gql._VOD_PLAYBACK_CACHE.clear()
    gql._VOD_INFLIGHT.clear()
    yield
    gql._VOD_PLAYBACK_CACHE.clear()
    gql._VOD_INFLIGHT.clear()


def test_a_second_caller_joins_the_leader_instead_of_resolving_again(monkeypatch):
    calls = []
    started = threading.Event()
    release = threading.Event()

    def _slow(vid, url_or_id, origin):
        calls.append(vid)
        started.set()
        release.wait(5)
        value = ("https://usher.ttvnw.net/vod/v2/1.m3u8", {"k": "v"}, [{"url": "u"}])
        gql._vod_cache_put(vid, value)
        return value

    monkeypatch.setattr(gql, "_resolve_vod_playback_uncached", _slow)

    out = {}
    leader = threading.Thread(
        target=lambda: out.update(leader=gql.get_vod_playback_sync("https://www.twitch.tv/videos/123")),
        daemon=True,
    )
    leader.start()
    assert started.wait(5)

    waiter = threading.Thread(
        target=lambda: out.update(waiter=gql.get_vod_playback_sync("https://www.twitch.tv/videos/123")),
        daemon=True,
    )
    waiter.start()
    time.sleep(0.15)  # the waiter is now parked on the leader
    release.set()
    leader.join(5)
    waiter.join(5)

    assert calls == ["123"], f"the waiter resolved a second time: {calls}"
    assert out["waiter"][0] == out["leader"][0]
    assert gql._VOD_INFLIGHT == {}, "the in-flight entry was not released"


def test_a_stuck_leader_does_not_decide_the_click(monkeypatch):
    """A leader that never finishes must not hang the click, and must not fail it."""
    calls = []

    def _resolve(vid, url_or_id, origin):
        calls.append(vid)
        value = ("https://usher.ttvnw.net/vod/v2/2.m3u8", {}, [{"url": "u"}])
        gql._vod_cache_put(vid, value)
        return value

    monkeypatch.setattr(gql, "_resolve_vod_playback_uncached", _resolve)

    # Seed an in-flight entry that nobody will complete: the waiter must time out,
    # then do the work itself and succeed.
    gql._VOD_INFLIGHT["123"] = threading.Event()
    monkeypatch.setattr(gql, "_VOD_JOIN_TIMEOUT_SEC", 0.05)
    master, _headers, _variants = gql.get_vod_playback_sync("https://www.twitch.tv/videos/123")
    assert master.endswith("2.m3u8")
    assert calls == ["123"], "the waiter did not resolve for itself after the leader timed out"


def test_force_refresh_never_joins(monkeypatch):
    calls = []

    def _count(vid, url_or_id, origin):
        calls.append(vid)
        return ("https://usher.ttvnw.net/vod/v2/3.m3u8", {}, [])

    monkeypatch.setattr(gql, "_resolve_vod_playback_uncached", _count)
    gql._VOD_INFLIGHT["123"] = threading.Event()  # an in-flight leader exists
    began = time.monotonic()
    gql.get_vod_playback_sync("https://www.twitch.tv/videos/123", force_refresh=True)
    took = time.monotonic() - began
    assert calls == ["123"], "force_refresh must resolve for itself, dead URL and all"
    # ...and it must not queue behind anybody: the join wait is 20 s by default, so
    # a force_refresh that fell into the waiter branch would show up right here.
    assert took < 1.0, f"force_refresh waited {took:.2f}s on an in-flight leader"


def test_the_cache_still_answers_without_any_resolve(monkeypatch):
    def _boom(*_a, **_kw):
        raise AssertionError("a cached VOD must not resolve")

    monkeypatch.setattr(gql, "_resolve_vod_playback_uncached", _boom)
    gql._vod_cache_put("123", ("https://usher.ttvnw.net/vod/v2/cached.m3u8", {}, []))
    master, _h, _v = gql.get_vod_playback_sync("https://www.twitch.tv/videos/123")
    assert master.endswith("cached.m3u8")
