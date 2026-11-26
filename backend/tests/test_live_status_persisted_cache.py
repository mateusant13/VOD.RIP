"""The live-status cache survives a restart, so the first render has badges.

Measured 2026-10-20 on the live app: the cache was in-memory only, so every
start re-derived all 39 channels from Kick/Twitch/YouTube before a single badge
could paint (11-16 s per cold channel), the boot warm burst fired ~117 remote
fetches at once, the API stopped answering and the supervisor restarted it -
five bursts in two minutes, with the page blank the whole time.

Persisting the last-known payload means the first `/api/channels/{id}/live`
after a start answers from disk in microseconds, and the (now 2x2) warm only
refreshes in the background. The staleness bound still applies: a badge is
never resurrected from an ancient file.
"""
from __future__ import annotations

import json
import time

import pytest

from routers import live as live_router


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(live_router, "_live_cache_path", lambda: tmp_path / "live.json")
    monkeypatch.setattr(live_router, "_live_cache_last_save", 0.0)
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
    yield
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()


def _entry(payload):
    return {"live": [{"platform": "Twitch", "url": "https://twitch.tv/x", "is_live": True}], "channel_id": payload}


def test_a_saved_entry_is_hydrated_with_its_age(monkeypatch):
    payload = _entry("ch_persist")
    live_router._LIVE_STATUS_CACHE["ch_persist"] = (time.monotonic() - 12.0, payload)

    live_router._save_live_status_cache()
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()

    live_router._load_live_status_cache()

    with live_router._LIVE_STATUS_LOCK:
        ts, loaded = live_router._LIVE_STATUS_CACHE["ch_persist"]
    assert loaded == payload
    age = time.monotonic() - ts
    assert 11.0 <= age <= 15.0, f"age must survive the restart, got {age:.1f}s"


def test_an_ancient_entry_is_not_resurrected():
    payload = _entry("ch_ancient")
    file_age = live_router._LIVE_STATUS_MAX_STALE_SEC + 5.0
    path = live_router._live_cache_path()
    path.write_text(
        json.dumps({"ch_ancient": {"fetched_at": time.time() - file_age, "payload": payload}}),
        encoding="utf-8",
    )

    live_router._load_live_status_cache()

    with live_router._LIVE_STATUS_LOCK:
        assert "ch_ancient" not in live_router._LIVE_STATUS_CACHE, (
            "a badge must never come back from a file older than the staleness bound"
        )


def test_a_broken_file_is_ignored_and_never_raises():
    live_router._live_cache_path().write_text("{not json", encoding="utf-8")

    live_router._load_live_status_cache()  # must not raise

    with live_router._LIVE_STATUS_LOCK:
        assert live_router._LIVE_STATUS_CACHE == {}


def test_saving_is_throttled_but_the_first_write_always_lands():
    payload = _entry("ch_throttle")
    live_router._LIVE_STATUS_CACHE["ch_throttle"] = (time.monotonic(), payload)

    live_router._save_live_status_cache()
    assert live_router._live_cache_path().exists()

    stored = json.loads(live_router._live_cache_path().read_text(encoding="utf-8"))
    assert "ch_throttle" in stored
    assert stored["ch_throttle"]["payload"] == payload


def test_the_warm_burst_does_not_flood_the_platform_apis():
    """37 saved rows must not become 13+ sockets on www.youtube.com again.

    MEASURED 2026-11-21 00:13:40-42 (tmp/vodrip-api-quiet.log): the 4x8 burst
    (four channel refreshes, each kicking up to three platform lookups on an
    eight-wide pool) plus the archive watchdog's own six-wide steady pool put
    13+ lookups on the platform in the same second - 20+ "urllib3 ...
    Connection pool is full, discarding connection: www.youtube.com" lines,
    then the bot-gate cooldown and three rate-budget limit events. 8x12 was
    already retired on 2026-10-20 for the same reason at a larger scale; 4x8
    only moved the threshold. The persisted cache paints the first screen, so
    the burst is paced, not widened.
    """
    import inspect

    src = inspect.getsource(live_router.warm_all_saved_channel_live_status)
    assert live_router._WARM_BURST_WORKERS == 2
    assert "min(len(stale_groups), _WARM_BURST_WORKERS)" in src, (
        "the burst width must come from the two-wide bound on stale channels"
    )


def test_a_null_payload_on_disk_is_rejected_not_hydrated():
    """A persisted `payload: null` used to take down the WHOLE strip with a 500.

    MEASURED 2026-11-15: `entry["payload"]` returns None without raising, so the
    null landed in `_LIVE_STATUS_CACHE`, and `/api/channels/live-status` died at
    `dict(payload)` with "TypeError: 'NoneType' object is not iterable". Every
    channel in the response was lost, not just the corrupt one.

    The negative arm that matters: the SIBLING good row must still hydrate.
    """
    stored = {
        "ch_broken": {
            "fetched_at": time.time() - 5.0,
            "payload": None,
            "stale": 0,
        },
        "ch_good": {
            "fetched_at": time.time() - 5.0,
            "payload": {"live": [], "channel_id": "ch_good"},
            "stale": 0,
        },
    }
    live_router._live_cache_path().write_text(json.dumps(stored), encoding="utf-8")

    live_router._load_live_status_cache()

    with live_router._LIVE_STATUS_LOCK:
        hydrated = dict(live_router._LIVE_STATUS_CACHE)

    assert "ch_broken" not in hydrated, "a null payload must never enter the cache"
    assert "ch_good" in hydrated, "one corrupt row must not discard the good ones"
    assert isinstance(hydrated["ch_good"][1], dict)
