"""A background live refresh must stand down while a person is previewing.

The boot burst launches up to 45 channels into 4 warm x 8 platform workers and
each YouTube entry there is a yt-dlp extract (1-6 s of CPU). Measured
2026-10-31 on this box: with the API just up the gate's FIRST live tile click
took 3 721 / 4 298 / 4 580 ms; the same tile on the same box measured
587-1 303 ms once the burst had drained. The burst primes tiles that nobody
asked for; the first click is the product. ``user_is_active()`` is the
chokepoint the rest of the app already honours (services/user_activity.py), so
a refresh that wakes up while somebody is previewing waits instead of
competing.
"""

import time

import services.user_activity as user_activity
import routers.live as live


def test_a_refresh_waits_for_the_user_then_runs(monkeypatch):
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_MAX_SEC", 0.5)
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_STEP_SEC", 0.02)
    monkeypatch.setattr(live, "_live_yield_until", 0.0)
    monkeypatch.setattr(live, "_live_yield_next_ok", 0.0)

    calls = []
    state = {"active_calls": 0}

    def fake_active(quiet_sec=None):
        state["active_calls"] += 1
        # A person is previewing when the window is opened, then stops.
        return state["active_calls"] <= 1

    def fake_fetch(channel, *a, **k):
        calls.append(("fetch", state["active_calls"]))
        return {"live": [], "channel_id": channel.get("id")}

    monkeypatch.setattr(user_activity, "user_is_active", fake_active)
    monkeypatch.setattr(live, "_fetch_channel_live_payload", fake_fetch)
    monkeypatch.setattr(live, "_save_live_status_cache", lambda: None)

    started = time.monotonic()
    payload = live._refresh_channel_live_cache("cid-1", {"id": "cid-1", "platform": "kick"})
    elapsed = time.monotonic() - started

    assert payload["channel_id"] == "cid-1"
    assert len(calls) == 1, "the refresh fetched more than once"
    assert calls[0][1] >= 1, (
        "the fetch ran without even asking whether the owner is active - that is "
        "the burst competing with the click it is supposed to protect"
    )
    assert elapsed >= 0.45, (
        f"the stand-down window did not actually wait ({elapsed:.2f}s of a 0.5s window)"
    )


def test_the_stand_down_window_is_shared_and_capped(monkeypatch):
    """One window per WAVE, and at most one window per cooldown.

    MEASURED 2026-11-20: paying the wait per channel per pass made 51 channels
    take 178 s against a 60 s TTL (0.29 refresh/s, `stale: 51` forever). This
    arm pins both halves of the fix: a wave of channels pays ONE window, and a
    user who never goes idle cannot open a second one inside the cooldown.
    """
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_MAX_SEC", 0.3)
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_STEP_SEC", 0.02)
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_COOLDOWN_SEC", 60.0)
    monkeypatch.setattr(live, "_live_yield_until", 0.0)
    monkeypatch.setattr(live, "_live_yield_next_ok", 0.0)

    monkeypatch.setattr(user_activity, "user_is_active", lambda quiet_sec=None: True)
    monkeypatch.setattr(
        live, "_fetch_channel_live_payload",
        lambda ch, *a, **k: {"live": [], "channel_id": ch.get("id")},
    )
    monkeypatch.setattr(live, "_save_live_status_cache", lambda: None)

    started = time.monotonic()
    for i in range(10):
        live._refresh_channel_live_cache(f"cid-{i}", {"id": f"cid-{i}"})
    elapsed = time.monotonic() - started

    # One 0.3 s window + ten real fetches; ten windows would be >= 3.0 s.
    assert elapsed < 1.5, f"each of 10 channels paid its own window ({elapsed:.2f}s)"
    assert elapsed >= 0.25, "no stand-down window was paid at all"
    # Every channel still refreshed: the bound must never drop a refresh.
    for i in range(10):
        assert f"cid-{i}" in live._LIVE_STATUS_CACHE


def test_the_yield_is_bounded_so_the_cache_cannot_stall_forever(monkeypatch):
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_MAX_SEC", 0.1)
    monkeypatch.setattr(live, "_LIVE_REFRESH_YIELD_STEP_SEC", 0.02)
    monkeypatch.setattr(live, "_live_yield_until", 0.0)
    monkeypatch.setattr(live, "_live_yield_next_ok", 0.0)

    calls = []

    def fake_fetch(channel, *a, **k):
        calls.append(1)
        return {"live": [], "channel_id": channel.get("id")}

    # A user who never goes quiet must not park the refresh: the bound expires
    # and the cache is refreshed anyway.
    monkeypatch.setattr(user_activity, "user_is_active", lambda quiet_sec=None: True)
    monkeypatch.setattr(live, "_fetch_channel_live_payload", fake_fetch)
    monkeypatch.setattr(live, "_save_live_status_cache", lambda: None)

    live._refresh_channel_live_cache("cid-2", {"id": "cid-2", "platform": "kick"})

    assert len(calls) == 1, "the bounded yield dropped the refresh instead of running it"
