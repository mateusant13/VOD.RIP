"""The batch live-status endpoint: one request, cache-only, never waits.

Why this file exists (owner-reported, 2026-10-22): "assim que cliquei em
'canais' levou uns 5 segundos pra aparecer a livestream de todos". The Channels
grid used to poll one channel at a time — 39 requests for 39 saved channels —
and every request that crossed the 60s TTL WAITED on a platform fetch (Kick
~0.7s, Twitch ~2s, YouTube ~6s). Badges landed at roughly one per 2.5s.

The batch endpoint's contract is deliberately weaker on freshness and stronger
on latency: it returns whatever the cache holds RIGHT NOW and kicks refreshes
in the background. These tests pin that, because "just call the existing
per-channel function in a loop" would silently reintroduce the wait.
"""
from __future__ import annotations

import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from routers import live as live_router


class _RecordingPool:
    """Records submits and never executes them — proves the route never waits."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args))
        return Future()  # never resolves: a waiting caller would hang


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
    pool = _RecordingPool()
    monkeypatch.setattr(live_router, "_LIVE_WARM_POOL", pool)
    yield pool
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()


def _settings(channels):
    return SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=channels))


def _channels(n):
    return [{"id": f"ch_{i}", "twitchSlug": f"t{i}"} for i in range(n)]


def _payload(cid, live=True):
    entries = (
        [{"is_live": True, "platform": "Twitch", "title": "x", "viewers": 1,
          "url": "https://cdn.example.com/x.m3u8", "headers": {}, "type": "hls"}]
        if live
        else []
    )
    return {"live": entries, "channel_id": cid}


def test_all_channels_come_back_in_one_response(monkeypatch):
    channels = _channels(39)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))
    now = time.monotonic()
    for ch in channels:
        with live_router._LIVE_STATUS_LOCK:
            live_router._LIVE_STATUS_CACHE[ch["id"]] = (now, _payload(ch["id"]))

    body = live_router.channels_live_status_batch()

    assert len(body["statuses"]) == 39, "one request must cover every saved channel"
    assert body["stale"] == 0
    assert all(body["statuses"][ch["id"]]["channel_id"] == ch["id"] for ch in channels)


def test_fresh_entries_submit_no_refresh(monkeypatch):
    channels = _channels(3)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))
    now = time.monotonic()
    for ch in channels:
        with live_router._LIVE_STATUS_LOCK:
            live_router._LIVE_STATUS_CACHE[ch["id"]] = (now, _payload(ch["id"]))

    body = live_router.channels_live_status_batch()

    assert body["stale"] == 0
    # Nothing was due, so the warm pool was never touched.
    assert len(live_router._LIVE_WARM_POOL.calls) == 0


def test_a_stale_entry_is_served_at_once_and_refreshed_in_the_background(monkeypatch):
    channels = _channels(1)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))
    old_ts = time.monotonic() - (live_router._LIVE_STATUS_TTL_SEC + 5.0)
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE["ch_0"] = (old_ts, _payload("ch_0"))

    t0 = time.monotonic()
    body = live_router.channels_live_status_batch()
    elapsed = time.monotonic() - t0

    # The refresh future never resolves in this fixture. A waiting
    # implementation would hang; this one must answer from the stale entry.
    assert elapsed < 0.25, f"batch waited on a platform fetch ({elapsed:.2f}s)"
    assert body["stale"] == 1
    assert body["statuses"]["ch_0"]["live"], "stale-but-within-bound still shows the badge"
    assert len(live_router._LIVE_WARM_POOL.calls) == 1, "a background refresh must be kicked"


def test_an_ancient_entry_reports_unknown_but_still_refreshes(monkeypatch):
    channels = _channels(1)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))
    ancient_ts = time.monotonic() - (live_router._LIVE_STATUS_MAX_STALE_SEC + 30.0)
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE["ch_0"] = (ancient_ts, _payload("ch_0"))

    body = live_router.channels_live_status_batch()

    assert body["statuses"]["ch_0"]["live"] == [], (
        "a days-old LIVE badge must never be resurrected"
    )
    assert body["stale"] == 1


def test_a_missing_entry_is_empty_and_schedules_a_refresh(monkeypatch):
    channels = _channels(1)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))

    body = live_router.channels_live_status_batch()

    # `name` is part of the contract, not noise: the start view paints live
    # tiles from this response alone, because /api/settings carries the whole
    # saved-channel graph (3.2 MB / 4-12 s measured 2026-10-26). This fixture's
    # channel has no displayName, so the field is an empty string - the failure
    # that used to sit here was the fixture not knowing the field exists.
    assert body["statuses"]["ch_0"] == {"live": [], "channel_id": "ch_0", "name": ""}
    assert len(live_router._LIVE_WARM_POOL.calls) == 1


def test_no_saved_channels_is_an_empty_answer_not_an_error(monkeypatch):
    monkeypatch.setattr(live_router, "settings_mgr", _settings([]))

    body = live_router.channels_live_status_batch()

    assert body == {"statuses": {}, "stale": 0}


def test_the_fetcher_RETURNS_a_payload_dict(monkeypatch):
    """`_fetch_channel_live_payload` must RETURN, and a missing return is invisible.

    MEASURED 2026-11-15: the function ended at its `raise` with no return
    statement, so every call answered None. That None was persisted as
    `payload: null` for 48 channels on disk, and the read path then answered 500
    for the WHOLE strip ("TypeError: 'NoneType' object is not iterable"). NOTHING
    caught it: the batch tests stub the fetcher, and the persisted-cache tests
    write their own rows — so the one function that builds every live payload had
    no test that it produced one.

    This arm calls it for real with the three platform resolvers stubbed to
    answer "offline" — a fetch that RETURNED (None) is a real answer, so the
    payload must be the empty shape, not None.
    """
    from routers import live as live_router

    monkeypatch.setattr(
        live_router, "_live_resolve_prime", lambda *a, **k: None, raising=False
    )
    # All three resolvers answer "not live" — the cheap, network-free shape.
    monkeypatch.setattr(live_router, "kick_live_info", lambda slug: None)
    monkeypatch.setattr(live_router, "twitch_live_info", lambda login: None)
    monkeypatch.setattr(live_router, "youtube_live_info", lambda handle: None)

    channel = {
        "id": "ch_return",
        "kickSlug": "someone",
        "twitchSlug": "someone",
        "youtubeSlug": "someone",
    }
    payload = live_router._fetch_channel_live_payload(channel)

    assert payload is not None, (
        "_fetch_channel_live_payload returned None; the caller caches that as "
        "`payload: null` and the whole live-status batch then answers 500"
    )
    assert isinstance(payload, dict), payload
    assert payload["live"] == [], payload
    assert payload["channel_id"] == "ch_return", payload


def test_a_busy_owner_does_not_wedge_the_whole_strip_stale(monkeypatch):
    """`stale` must DROP as the wave lands, even while the owner is clicking.

    OWNER-REPORTED 2026-11-20: "added channel anniemiawn, it is online on
    Twitch, but no info reached the app". `/api/live/twitch?login=anniemiawn`
    answered `is_live: true` in ~1 s while every one of 51 polls of this
    endpoint answered the same numbers, forever:

        /api/channels/live-status -> statuses ch_mwoblv0q name=anniemiawn live:[]
        0 stale: 51 ... 9 ms / 1 stale: 51 ... 21 ms / 2 stale: 51 ... 15 ms

    `stale` equal to the channel count on every poll is not staleness, it is a
    refresh lane that never lands. MEASURED that day, `ch_mwoblv0q` through the
    real `_refresh_channel_live_cache`: quiet 3.00 s, one user action 8.86 s,
    an owner who keeps clicking (a preview popup re-stamps every 1 s,
    `routers/preview.py:2350`) 20.89 s — and that wait was paid PER CHANNEL PER
    PASS, so the 51-channel wave needed 178 s of a 60 s TTL. Measured throughput
    of the real lane: 0.29 refresh/s, i.e. `stale: 51` is what 0.29 refresh/s
    looks like from the outside.

    This arm runs the wave through the REAL `_refresh_channel_live_cache` with a
    permanently-busy owner and asserts the cache actually lands: every channel
    present, `stale` back to 0 on the next poll. Only the network fetch is
    stubbed — the stand-down, the cache write and the batch read are the
    production ones.
    """
    channels = _channels(12)
    monkeypatch.setattr(live_router, "settings_mgr", _settings(channels))

    from services import user_activity

    # The owner never goes idle for the duration of the wave.
    monkeypatch.setattr(user_activity, "user_is_active", lambda quiet_sec=None: True)
    monkeypatch.setattr(
        live_router,
        "_fetch_channel_live_payload",
        lambda ch, *a, **k: _payload(ch["id"]),
    )
    monkeypatch.setattr(live_router, "_save_live_status_cache", lambda: None)
    # A wave-sized stand-down: 0.2 s, and no cooldown so the assertion is about
    # the shared window, not about the cooldown arithmetic.
    monkeypatch.setattr(live_router, "_LIVE_REFRESH_YIELD_MAX_SEC", 0.2)
    monkeypatch.setattr(live_router, "_LIVE_REFRESH_YIELD_STEP_SEC", 0.02)
    monkeypatch.setattr(live_router, "_live_yield_until", 0.0)
    monkeypatch.setattr(live_router, "_live_yield_next_ok", 0.0)

    # A real executor: the wave must actually run and land in the cache.
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-live-wave")
    monkeypatch.setattr(live_router, "_LIVE_WARM_POOL", pool)
    try:
        first = live_router.channels_live_status_batch()
        assert first["stale"] == len(channels), "a cold strip is stale on every channel"

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            with live_router._LIVE_STATUS_LOCK:
                landed = all(c["id"] in live_router._LIVE_STATUS_CACHE for c in channels)
            if landed:
                break
            time.sleep(0.05)

        assert landed, (
            "the wave never landed: 0.29 refresh/s measured on 2026-11-20 is what "
            "`stale: 51` on every poll looks like — the badge never appears"
        )
        after = live_router.channels_live_status_batch()
        assert after["stale"] == 0, (
            f"stale stayed at {after['stale']} after every channel was refreshed — "
            "the owner's grid would never show the live channel"
        )
        assert all(after["statuses"][c["id"]]["live"] for c in channels)
    finally:
        pool.shutdown(wait=True)
