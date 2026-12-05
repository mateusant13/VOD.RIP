"""Offline channels must be detected with cheap native status reads.

Owner report 2026-11-24: "as lives ao vivo deveriam aparecer imediatamente,
mas nao, elas demoram pra caralho pra serem detectadas no vodrip". The 60 s
full-payload TTL was applied to OFFLINE entries too, so a stream that started
one second after a probe waited the rest of 60 s (plus a 30 s frontend poll),
and the YouTube negative memo added another 300 s.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from routers import live as live_router
from services import live_capture


class _RecordingPool:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn.__name__, args, kwargs))
        return Future()  # never resolves: the endpoint must not wait


class _InlinePool:
    def submit(self, fn, *args, **kwargs):
        fut = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(exc)
        return fut


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
    live_router._LIVE_REFRESH_BACKOFF.clear()
    monkeypatch.setattr(live_router, "_save_live_status_cache", lambda: None)
    yield
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()


def _settings(channels):
    return SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=channels))


def test_offline_bound_is_finer_than_the_full_payload_ttl():
    assert 0 < live_router._LIVE_PROBE_TTL_SEC < live_router._LIVE_STATUS_TTL_SEC


def test_offline_channel_refreshes_on_the_probe_bound_with_a_fast_flag(monkeypatch):
    pool = _RecordingPool()
    monkeypatch.setattr(live_router, "_LIVE_WARM_POOL", pool)
    monkeypatch.setattr(live_router, "settings_mgr", _settings([{"id": "off", "twitchSlug": "t"}]))
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE["off"] = (
            time.monotonic() - live_router._LIVE_PROBE_TTL_SEC - 1.0,
            {"live": [], "channel_id": "off"},
        )

    body = live_router.channels_live_status_batch()

    assert body["stale"] == 1
    assert len(pool.calls) == 1
    assert pool.calls[0][2].get("fast") is True, "offline probes must be cheap"


def test_live_channel_keeps_the_full_payload_ttl(monkeypatch):
    pool = _RecordingPool()
    monkeypatch.setattr(live_router, "_LIVE_WARM_POOL", pool)
    monkeypatch.setattr(live_router, "settings_mgr", _settings([{"id": "on", "twitchSlug": "t"}]))
    live_payload = {"live": [{"is_live": True, "url": "u"}], "channel_id": "on"}
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE["on"] = (
            time.monotonic() - live_router._LIVE_PROBE_TTL_SEC - 1.0, live_payload,
        )

    assert live_router.channels_live_status_batch()["stale"] == 0
    assert pool.calls == [], "a LIVE payload must not be re-probed on the fast bound"

    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE["on"] = (
            time.monotonic() - live_router._LIVE_STATUS_TTL_SEC - 1.0, live_payload,
        )
    assert live_router.channels_live_status_batch()["stale"] == 1
    assert not pool.calls[0][2].get("fast", False), "full payload refresh is still needed"


def test_fast_payload_uses_only_native_platform_reads(monkeypatch):
    def cheap(plat, ident):
        return {
            "url": f"https://cdn.example/{plat}/{ident}.m3u8",
            "headers": {}, "title": ident, "viewers": 1,
        }

    monkeypatch.setattr(live_router, "_cheap_platform_info", cheap)
    for name in ("kick_live_info", "twitch_live_info", "youtube_live_info"):
        monkeypatch.setattr(
            live_router, name,
            lambda *a, **k: pytest.fail("the fast path must not run a full fetcher"),
        )
    channel = {"id": "x", "kickSlug": "k", "twitchSlug": "t", "youtubeSlug": "y"}

    payload = live_router._fetch_channel_live_payload(channel, _InlinePool(), fast=True)

    assert [e["platform"] for e in payload["live"]] == ["Kick", "Twitch", "YouTube"]


def test_unknown_fast_probe_is_never_cached_as_offline(monkeypatch):
    monkeypatch.setattr(
        live_router, "_cheap_platform_info",
        lambda plat, ident: {"probe_failed": True},
    )
    channel = {"id": "unknown", "twitchSlug": "t"}

    payload = live_router._refresh_channel_live_cache("unknown", channel, fast=True)

    assert payload == {"live": [], "channel_id": "unknown"}
    with live_router._LIVE_STATUS_LOCK:
        assert "unknown" not in live_router._LIVE_STATUS_CACHE


def test_kick_404_is_a_real_offline_answer_not_a_warning(monkeypatch, caplog):
    from services.kick_api_service import KickNotFound

    def gone(url, **kwargs):
        raise KickNotFound(f"Kick channel not found: {url}")

    monkeypatch.setattr(live_router.kick_api_service, "get_channel_api", gone)
    channel = {"id": "gone", "kickSlug": "missing"}

    with caplog.at_level(logging.WARNING, logger="routers.live"):
        payload = live_router._refresh_channel_live_cache(
            "gone", channel, _InlinePool(), fast=True,
        )

    assert payload == {"live": [], "channel_id": "gone"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    with live_router._LIVE_STATUS_LOCK:
        assert "gone" in live_router._LIVE_STATUS_CACHE


def test_youtube_fast_path_skips_ytdlp_and_the_negative_memo(monkeypatch):
    from services import ytdlp_guard

    monkeypatch.setattr(
        live_capture, "_yt_live_probe",
        lambda vid: {"is_live": False, "live_status": "not_live"},
    )
    monkeypatch.setattr(
        live_capture._LIVE_HTTP, "get",
        lambda *a, **k: SimpleNamespace(content=b'"videoId":"abcdefghijk"'),
    )
    monkeypatch.setattr(
        ytdlp_guard, "guarded_youtube_dl",
        lambda *a, **k: pytest.fail("the fast path must not run yt-dlp"),
    )

    assert live_capture._youtube_live_info_uncached("test-handle", fast=True) is None

    # A 300 s negative answer in the memo must not answer a fast probe.
    key = live_capture._yt_live_memo_key("test-handle")
    with live_capture._yt_live_memo_lock:
        live_capture._yt_live_memo[key] = (
            time.monotonic(), 300.0, {"reason": "Stream is not live"},
        )
    positive = {"url": "https://cdn.example/live.m3u8", "headers": {}, "platform": "YouTube"}
    monkeypatch.setattr(
        live_capture, "_youtube_live_info_uncached",
        lambda handle, *, fast=False: positive,
    )
    assert live_capture.youtube_live_info("test-handle", fast=True) == positive
    with live_capture._yt_live_memo_lock:
        live_capture._yt_live_memo.pop(key, None)
