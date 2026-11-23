"""/api/health must expose per-pool backlog (audit PS28).

Every pool in ``deps.py`` exists because a measured starvation event named it
(the preview-stream split, the health split, the gesture-warm split…), and none
of them exposed its own backlog: the first visible symptom of a saturated pool
was a user miss, and a click that WAITED looked exactly like a click that was
SLOW. ``executor_pressure()`` is the numerator; these tests prove it moves.
"""
from __future__ import annotations

import asyncio
import threading
import time

import deps
from routers import system

_POOLS = {
    "info",
    "channel",
    # The 2026-11-20 split: user-initiated channel browsing must not share a
    # pool with the background crawl that lives on "channel" (see deps.py).
    "channel-user",
    "channel-clip",
    "preview",
    "preview-stream",
    "panel",
    "live",
    "warm",
    "warm-gesture",
    "os",
    "liveness",
    "health",
}


def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


def test_every_pool_is_reported_with_its_ceiling():
    got = deps.executor_pressure()
    assert set(got) == _POOLS
    for name, row in got.items():
        assert set(row) == {"queued", "busy", "max"}, name
        assert row["max"] > 0 and row["queued"] >= 0 and row["busy"] >= 0


def test_the_backlog_counter_can_actually_fire():
    """RED against a field wired to something that never moves: four parked
    tasks fill the 4-worker liveness pool, so a fifth must be seen QUEUED."""
    gate = threading.Event()
    parked = [deps.LIVENESS_EXECUTOR.submit(gate.wait, 10) for _ in range(4)]
    extra = None
    try:
        _wait_until(lambda: deps.executor_pressure()["liveness"]["busy"] == 4)
        extra = deps.LIVENESS_EXECUTOR.submit(lambda: None)
        _wait_until(lambda: deps.executor_pressure()["liveness"]["queued"] >= 1)
        row = deps.executor_pressure()["liveness"]
        assert row["queued"] >= 1, row
        assert row["busy"] == 4 and row["max"] == 4, row
    finally:
        gate.set()
        for future in parked:
            future.result(timeout=10)
        if extra is not None:
            extra.result(timeout=10)
    _wait_until(lambda: deps.executor_pressure()["liveness"]["queued"] == 0)


def test_the_health_payload_carries_the_field():
    """The route, not just the helper: a helper nobody calls answers nothing."""
    payload = asyncio.run(system.health())
    assert set(payload["executors"]) == _POOLS
    assert payload["executors"]["preview-stream"]["max"] == 32
