"""Batched watchdog lookups — real pass + real payload builder, fake HTTP leaves.

Every arm drives ``archive_watchdog._run_pass`` (or the real batch helper) over
a 66-channel fixture. Only sockets are faked: no platform fetcher, resolver or
payload builder under test is stubbed. Run from the repo root:

  python -m pytest -q --no-header -p no:cacheprovider --timeout=180 \
      backend/tests/test_watchdog_batched_lookup.py backend/tests/test_archive_watchdog*.py
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from routers import live as live_router
from services import archive_watchdog as wd
from services import channel_discovery
from services import kick_api_service
from services import live_capture
from services import archive_db
from services import twitch_gql_service as gql


class _Resp:
    """Minimal HTTP response for the faked leaves (context manager + body)."""

    def __init__(self, body: bytes):
        self.content = body

    def read(self) -> bytes:
        return self.content

    def raise_for_status(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGqlOpener:
    """Counts GQL POSTs; distinguishes one batch array from per-channel calls."""

    def __init__(self, live_logins=()):
        self.live_logins = {str(x).lower() for x in live_logins}
        self.calls: list[tuple[str, int]] = []

    @property
    def total(self) -> int:
        return len(self.calls)  # POSTs; the tuple's second slot is ops in that POST

    @staticmethod
    def _body(login: str, live_logins: set) -> dict:
        stream = None
        if login in live_logins:
            stream = {
                "id": "stream-1", "title": "On air", "viewersCount": 3,
                "createdAt": "2026-11-27T09:00:00Z",
            }
        return {"data": {"user": {"profileImageURL": None, "stream": stream}}}

    def open(self, req, timeout=None):
        payload = json.loads(req.data)
        if isinstance(payload, list):
            self.calls.append(("batch", len(payload)))
            bodies = [
                self._body(str(op["variables"]["login"]).lower(), self.live_logins)
                for op in payload
            ]
            return _Resp(json.dumps(bodies).encode("utf-8"))
        self.calls.append(("single", 1))
        login = str(payload["variables"]["login"]).lower()
        return _Resp(json.dumps(self._body(login, self.live_logins)).encode("utf-8"))


def _reset_live_state() -> None:
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
        live_router._LIVE_RECENTLY_ADDED.clear()
        live_router._LIVE_REFRESH_BACKOFF.clear()


def _no_batch(monkeypatch) -> None:
    """Emulate the pre-change pass: no batched refresh, so every row fetches."""
    monkeypatch.setattr(
        live_router, "batch_refresh_channel_live_status",
        lambda channels, *, platform_pool=None, stop_event=None: {
            "channels": len(channels or []), "refreshed": 0,
            "ready": set(), "twitch_batches": 0,
        },
    )


def _no_sink(*args, **kwargs):
    raise AssertionError("an offline fixture must not start a capture")


def _channels(n: int = 66) -> list:
    return [{
        "id": f"ch{i:03d}", "displayName": f"user{i}",
        "twitchSlug": f"user{i}", "kickSlug": "", "youtubeSlug": "",
    } for i in range(n)]

@pytest.fixture
def fake_wire(monkeypatch):
    opener = FakeGqlOpener()
    monkeypatch.setattr(gql, "_GQL_OPENER", opener)
    # Policy leaves only: never sleep for the owner / write the cache file /
    # kick off channel discovery / pay DB or budget overhead in a no-network arm.
    monkeypatch.setattr(live_router, "_stand_down_for_user", lambda: None)
    monkeypatch.setattr(live_router, "_save_live_status_cache", lambda: None)
    monkeypatch.setattr(channel_discovery, "request_discovery", lambda *a, **k: None)
    monkeypatch.setattr(archive_db, "upsert_channel_avatar", lambda *a, **k: None)
    monkeypatch.setattr(gql, "_governor_admit", lambda *a, **k: None)

    # Per-test pools: a future still queued when an arm ends must not reach
    # the next arm through a module-level pool.
    warm = ThreadPoolExecutor(max_workers=6, thread_name_prefix="test-live-warm")
    wd_warm = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-wd-warm")
    wd_plat = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-wd-plat")
    monkeypatch.setattr(live_router, "_LIVE_WARM_POOL", warm)
    saved_pools = wd._pools
    wd._pools = (wd_warm, wd_plat)

    saved = (dict(wd._captures), dict(wd._last_start), dict(wd._restart_fails))
    wd._captures.clear()
    wd._last_start.clear()
    wd._restart_fails.clear()
    _reset_live_state()
    yield opener
    _reset_live_state()
    wd._captures.clear()
    wd._captures.update(saved[0])
    wd._last_start.clear()
    wd._last_start.update(saved[1])
    wd._restart_fails.clear()
    wd._restart_fails.update(saved[2])
    wd._pools = saved_pools
    for pool in (wd_warm, wd_plat, warm):
        pool.shutdown(wait=True)


def test_legacy_loop_shape_issues_66_requests(fake_wire, monkeypatch):
    """Same fixture, batch disabled: the old loop pays one POST per channel."""
    _no_batch(monkeypatch)
    stats = wd._run_pass(
        _channels(66), wd._poll_live, _no_sink, wd.RESTART_COOLDOWN_SEC)
    assert stats["lookups"] == 66
    assert fake_wire.total == 66
    assert all(kind == "single" for kind, _ in fake_wire.calls)




def test_fake_transport_seam(fake_wire):
    """The faked opener really is the GQL chokepoint these arms measure."""
    assert gql.get_channel_stream_status_sync("user0") == {
        "live": False, "started_at": None,
    }
    assert fake_wire.calls == [("single", 1)]

def test_batched_pass_issues_one_request(fake_wire):
    """The pass now pays ONE batched Twitch POST for all 66 distinct channels."""
    channels = _channels(66)
    stats = wd._run_pass(
        channels, wd._poll_live, _no_sink, wd.RESTART_COOLDOWN_SEC)
    assert fake_wire.calls == [("batch", 66)], fake_wire.calls
    assert fake_wire.total == 1
    assert stats["batched"] == 1
    assert stats["lookups"] == 66          # no channel silently dropped
    ids = {ch["id"] for ch in channels}
    with live_router._LIVE_STATUS_LOCK:
        assert ids <= set(live_router._LIVE_STATUS_CACHE)
    for ch in channels:                    # cache reads, zero extra POSTs
        assert wd._poll_live(ch) == []
    assert fake_wire.total == 1


def test_unbatchable_platform_keeps_same_live_mapping(fake_wire, monkeypatch):
    """Kick has no multi-channel endpoint; its live mapping must not change."""
    channel = {"id": "ch_kick", "displayName": "kicker",
               "kickSlug": "kickchan", "twitchSlug": "", "youtubeSlug": ""}
    playback = "https://media.example/kickchan/master.m3u8"

    def _fake_kick_json(path, referer, **kwargs):
        assert "/api/v2/channels/kickchan" in path
        return {
            "id": 42, "user": {"username": "kickchan", "profile_pic": None},
            "livestream": {"id": "ls1", "session_title": "Kick Live",
                           "viewer_count": 7, "thumbnail": None},
            "playback_url": playback,
        }

    master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
              "720.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360\n"
              "360.m3u8\n").encode()
    monkeypatch.setattr(kick_api_service, "_get_json", _fake_kick_json)
    monkeypatch.setattr(
        live_capture, "_LIVE_HTTP",
        SimpleNamespace(get=lambda *a, **k: _Resp(master)),
    )

    with monkeypatch.context() as m:
        _no_batch(m)
        before = wd._poll_live(channel)
    assert before and before[0]["platform"] == "kick"

    _reset_live_state()
    live_router.batch_refresh_channel_live_status(
        [channel], platform_pool=wd._lookup_pools()[1])
    after = wd._poll_live(channel)

    assert after == before
    assert set(after[0]) == {"platform", "title", "url", "started_at", "videoId"}
    assert after[0]["title"] == "Kick Live"
    assert after[0]["url"] == playback
    assert after[0]["started_at"] is None


def test_pass_wall_time_before_after(fake_wire, monkeypatch):
    """Same instrument, same fixture: report wall time and wire-call counts."""
    channels = _channels(66)
    with monkeypatch.context() as m:
        _no_batch(m)
        t0 = time.perf_counter()
        wd._run_pass(channels, wd._poll_live, _no_sink, wd.RESTART_COOLDOWN_SEC)
        before_ms = (time.perf_counter() - t0) * 1000.0
    before_calls = fake_wire.total
    fake_wire.calls.clear()
    _reset_live_state()

    t0 = time.perf_counter()
    wd._run_pass(channels, wd._poll_live, _no_sink, wd.RESTART_COOLDOWN_SEC)
    after_ms = (time.perf_counter() - t0) * 1000.0
    after_calls = fake_wire.total

    print(
        f"WATCHDOG-BATCH MEASURE before={before_ms:.1f}ms calls={before_calls} "
        f"after={after_ms:.1f}ms calls={after_calls}"
    )
    assert before_calls == 66
    assert after_calls == 1
