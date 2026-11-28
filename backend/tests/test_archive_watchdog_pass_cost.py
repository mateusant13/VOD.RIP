"""Watchdog pass-cost arms: the reconcile loop must use its bounded pool.
"""
from __future__ import annotations

import threading
import time

import pytest

from services import archive_watchdog as wd

CHANNELS8 = [{"id": f"cost{i}", "twitchSlug": f"cost{i}"} for i in range(8)]
ENTRY = {"platform": "twitch", "title": "Live", "started_at": "2026-08-02T10:00:00Z"}


class _Sink:
    def __init__(self, channel_id):
        self.channel_id = channel_id
        self.disconnect_reason = None
        self._alive = True

    def start(self):
        pass

    def stop(self):
        self._alive = False

    def is_alive(self):
        return self._alive


@pytest.fixture(autouse=True)
def _isolated_watchdog(monkeypatch):
    # Never call stop_archive_watchdog() here: it sets the module's OWN event,
    # and a later monkeypatch restore then handed every subsequent test a
    # watchdog that could never pass again - measured as
    # `stats["lookups"] == 0` in test_watchdog_batched_lookup.py when this file
    # ran first. A unit test process has no daemon thread to join, so a fresh
    # event plus a cleared handle IS the isolation.
    monkeypatch.setattr(wd, "_stop", threading.Event())
    monkeypatch.setattr(wd, "_thread", None)
    with wd._lock:
        saved = (dict(wd._captures), dict(wd._last_start), dict(wd._restart_fails))
        wd._captures.clear()
        wd._last_start.clear()
        wd._restart_fails.clear()
    yield
    for cap in list(wd._captures.values()):
        try:
            cap.sink.stop()
        except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT - a test sink must never fail a teardown
            pass
    with wd._lock:
        wd._captures.clear()
        wd._captures.update(saved[0])
        wd._last_start.clear()
        wd._last_start.update(saved[1])
        wd._restart_fails.clear()
        wd._restart_fails.update(saved[2])


def _elapsed(run):
    t0 = time.monotonic()
    stats = run()
    return (time.monotonic() - t0) * 1000.0, stats


def _slow_poll(_channel):
    time.sleep(1.0)
    return []


def test_eight_one_second_lookups_use_the_pool(monkeypatch):
    monkeypatch.setenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "4")
    ms, stats = _elapsed(lambda: wd._run_pass(
        CHANNELS8, _slow_poll, lambda *a, **k: None, 0.0))
    assert stats["lookups"] == len(CHANNELS8), stats
    assert ms < 6000.0, f"8 x 1s lookups took {ms:.0f}ms - the pass is serial"


def test_eight_one_second_lookups_are_serial_when_bound_is_one(monkeypatch):
    monkeypatch.setattr(wd, "max_lookups_in_flight", lambda: 1)
    ms, stats = _elapsed(lambda: wd._run_pass(
        CHANNELS8, _slow_poll, lambda *a, **k: None, 0.0))
    assert stats["lookups"] == len(CHANNELS8), stats
    assert ms >= 8000.0, f"forced-serial control took only {ms:.0f}ms"


def test_start_budget_holds_with_concurrent_reconciles(monkeypatch):
    monkeypatch.setenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "8")
    monkeypatch.setenv("VODRIP_CHAT_STARTS_PER_PASS", "2")
    channels = [{"id": f"budget{i}", "twitchSlug": f"b{i}"} for i in range(8)]
    started = []
    lock = threading.Lock()

    def factory(_platform, channel, *_args):
        with lock:
            started.append(channel["id"])
        return _Sink(channel["id"])

    stats = wd._run_pass(channels, lambda _ch: [ENTRY], factory, 0.0)
    with lock:
        seen = list(started)
    assert stats["lookups"] == len(channels), stats
    assert len(seen) <= wd.max_starts_per_pass() == 2, seen
    assert len(set(seen)) == len(seen), f"a channel was double-started: {seen}"
    assert len(wd.active_captures()) == len(seen)


def test_stop_requested_mid_pass_prevents_all_capture_side_effects(monkeypatch):
    monkeypatch.setenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "4")
    monkeypatch.setenv("VODRIP_CHAT_STARTS_PER_PASS", "8")
    # A PRIVATE stop event: setting the module's own leaves it set for every
    # later pass in the same process, which turned a green slice of this file
    # into `stats["lookups"] == 0` in test_watchdog_batched_lookup.py.
    monkeypatch.setattr(wd, "_stop", threading.Event())
    visited = []
    created = []
    lock = threading.Lock()

    def poll(channel):
        with lock:
            visited.append(channel["id"])
            first = len(visited) == 1
        if first:
            wd._stop.set()
        time.sleep(0.05)
        return [ENTRY]

    def factory(_platform, channel, *_args):
        with lock:
            created.append(channel["id"])
        return _Sink(channel["id"])

    wd._run_pass(CHANNELS8, poll, factory, 0.0)
    assert visited, "the first lookup must have run"
    assert len(visited) <= 4, f"queued reconciles ran after stop: {visited}"
    assert created == [], f"a capture started after stop: {created}"
    assert wd.active_captures() == []


def test_ended_stream_stops_its_capture_even_with_parallel_reconciles(monkeypatch):
    monkeypatch.setenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "8")
    monkeypatch.setenv("VODRIP_CHAT_STARTS_PER_PASS", "8")
    state = {"on": True}
    sinks = []

    def poll(_channel):
        return [ENTRY] if state["on"] else []

    def factory(_platform, channel, *_args):
        sink = _Sink(channel["id"])
        sinks.append(sink)
        return sink

    wd._run_pass(CHANNELS8, poll, factory, 0.0)
    assert len(wd.active_captures()) == len(CHANNELS8)
    state["on"] = False
    wd._run_pass(CHANNELS8, poll, factory, 0.0)
    assert wd.active_captures() == []
    assert all(not sink.is_alive() for sink in sinks)
