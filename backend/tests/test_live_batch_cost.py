"""The watchdog's batch must fan its per-channel fetches out over its pool.

MEASURED 2026-11-27, 65 real saved channels: the GQL batch is ~430 ms but the
whole helper takes 60-127 s. The old shape fetched channels one at a time,
so a single wide pool slot sat idle behind every channel's last platform
future. These arms drive the REAL batch helper with sleeping/failing platform
leaves and a REAL executor; only the leaves are faked.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from routers import live as live_router
from services import channel_discovery

N = 8
DELAY = 0.2


def _channels(n: int = N) -> list:
    return [{"id": f"cb{i}", "displayName": f"cb{i}", "kickSlug": f"cb{i}"}
            for i in range(n)]


@pytest.fixture(autouse=True)
def _isolated_live_state(tmp_path, monkeypatch):
    monkeypatch.setattr(live_router, "_live_cache_path", lambda: tmp_path / "live.json")
    monkeypatch.setattr(live_router, "_save_live_status_cache", lambda: None)
    monkeypatch.setattr(live_router, "_stand_down_for_user", lambda: None)
    monkeypatch.setattr(channel_discovery, "request_discovery", lambda *a, **k: None)
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
        live_router._LIVE_RECENTLY_ADDED.clear()
    live_router._LIVE_REFRESH_BACKOFF.clear()
    yield
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
        live_router._LIVE_RECENTLY_ADDED.clear()
    live_router._LIVE_REFRESH_BACKOFF.clear()


class _Fetcher:
    """A sleeping real leaf, recording overlap so the bound is measured."""

    def __init__(self, delay: float = DELAY, fail: str | None = None):
        self.delay = delay
        self.fail = fail
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls: list[str] = []

    def __call__(self, slug: str, **_kwargs):
        handle = str(slug).strip().lower()
        with self.lock:
            self.calls.append(handle)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if handle == self.fail:
                raise RuntimeError(f"{handle} kicked us")
            time.sleep(self.delay)
            return None
        finally:
            with self.lock:
                self.active -= 1


def _run(width: int, fetcher, channels: list | None = None) -> tuple[float, dict]:
    pool = ThreadPoolExecutor(max_workers=width, thread_name_prefix="test-batch-cost")
    t0 = time.monotonic()
    try:
        result = live_router.batch_refresh_channel_live_status(
            channels if channels is not None else _channels(), platform_pool=pool)
    finally:
        ms = (time.monotonic() - t0) * 1000.0
        pool.shutdown(wait=True)
    return ms, result


def test_eight_slow_fetches_use_the_pool(monkeypatch):
    """N x 0.2 s fetches on a 2-wide pool must cost ~N/2 x 0.2 s, not N x 0.2 s."""
    fetcher = _Fetcher()
    monkeypatch.setattr(live_router, "kick_live_info", fetcher)
    ms, _result = _run(2, fetcher)
    print(f"BATCH-COST pool2 ms={ms:.0f} calls={len(fetcher.calls)} peak={fetcher.peak}")
    assert len(fetcher.calls) == N
    assert fetcher.peak <= 2
    assert ms < N * DELAY * 1000 * 0.75, (
        f"{N} x {DELAY}s fetches took {ms:.0f}ms on a 2-wide pool - the batch is serial"
    )

def test_the_serial_control_is_the_bound(monkeypatch):
    fetcher = _Fetcher()
    monkeypatch.setattr(live_router, "kick_live_info", fetcher)
    _run(1, fetcher)
    assert len(fetcher.calls) == N
    assert fetcher.peak == 1


def test_shutdown_cancels_queued_fetches_without_waiting_for_running_fetch(monkeypatch):
    stop, running, unblock = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def fetch(slug, **_kwargs):
        calls.append(slug)
        running.set()
        unblock.wait(5)
        return None

    monkeypatch.setattr(live_router, "kick_live_info", fetch)
    with ThreadPoolExecutor(max_workers=1) as platform_pool, ThreadPoolExecutor(max_workers=1) as batch_pool:
        batch = batch_pool.submit(
            live_router.batch_refresh_channel_live_status,
            _channels(), platform_pool=platform_pool, stop_event=stop,
        )
        try:
            assert running.wait(2)
            stop.set()
            result = batch.result(timeout=2)
            assert result["refreshed"] == 0
        finally:
            unblock.set()
    assert len(calls) == 1


def test_ready_lists_every_channel(monkeypatch):
    fetcher = _Fetcher(delay=0.01)
    monkeypatch.setattr(live_router, "kick_live_info", fetcher)
    channels = _channels()
    _ms, result = _run(4, fetcher, channels)
    assert result["ready"] == {str(ch["id"]) for ch in channels}
    assert result["refreshed"] == N
    for ch in channels:
        assert str(ch["id"]) in live_router._LIVE_STATUS_CACHE


def test_one_failing_fetch_drops_only_its_channel(monkeypatch):
    fetcher = _Fetcher(delay=0.01, fail="cb3")
    monkeypatch.setattr(live_router, "kick_live_info", fetcher)
    channels = _channels()
    _ms, result = _run(2, fetcher, channels)
    expected = {str(ch["id"]) for ch in channels if ch["id"] != "cb3"}
    assert result["ready"] == expected, result
    assert result["refreshed"] == N - 1
    assert "cb3" not in live_router._LIVE_STATUS_CACHE
    assert expected <= set(live_router._LIVE_STATUS_CACHE)
