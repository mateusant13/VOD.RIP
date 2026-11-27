"""The 2026-11-26 160.9 s API silence must be named, and must not recur.

Measured from the real artifacts on that date:

  * `tmp/vodrip-devall-api.log:26477 -> 26478` — one access line at
    17:16:11.468, the next at 17:18:52.385: **160.917 s with zero output from
    the event loop** while the same process's worker threads kept logging
    `memory_ceiling` warnings on a 60 s cadence. A `POST /api/preview/session`
    opened at 17:16:11.468 answered 200 at 17:18:52.385 — 60.9 s AFTER the
    browser gave up at 60.008 s (`state/preview-timing.jsonl:6021`).
  * 2 628 polls of `GET /api/preview/warm/status` in the 32 s before the freeze;
    that route did its disk reads INLINE on the loop.
  * `backend/tmp/loop-stall.log:33636` — a dump at `age=152.08s threads=204`
    contained 100 `Thread 0x...` blocks and NO MainThread: `faulthandler.
    dump_traceback(all_threads=True)` stops at 100 threads and walks newest
    first, so it drops the oldest (loop) thread in exactly this condition.

Two arms, both of which FAIL on the pre-fix tree:

  1. The watchdog reports a >1 s beat gap as a WARNING carrying the lag in ms
     and the LOOP thread's stack, resolved by thread identity (works with 150
     other threads alive, where faulthandler would omit it).
  2. `POST /api/preview/session` runs its first DB read and its whole warm leg
     in a worker: while a leaf sleeps 1.35 s, the loop keeps beating and the
     handler answers. Pre-fix, that sleep is ON the loop, so the beat stops,
     the watchdog fires, and the request is delayed past the bound.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from services import loop_beat
from services import vod_availability

# The block is longer than the watchdog threshold (1000 ms) but shorter than
# the pytest timeout. Pre-fix it freezes the loop; post-fix it sits in a
# run_in_threadpool worker and costs the click ~1.35 s without freezing anyone.
_BLOCK_S = 1.35
_BEAT_S = 0.02
_LOOP_BUDGET_S = 0.5
_THREADS = 150


def _reset_watchdog() -> None:
    """One process-wide watchdog per app; stop the previous arm's thread."""
    stop = loop_beat._LAG_STOP
    if stop is not None:
        stop.set()
    loop_beat._LAG_WATCHDOG_STARTED = False
    loop_beat._LAG_STOP = None
    loop_beat._BEAT_AT = 0.0
    loop_beat._BEAT_COUNT = 0
    loop_beat._LOOP_THREAD_IDENT = None


@pytest.mark.asyncio
async def test_watchdog_names_the_loop_thread_under_a_thread_storm(caplog):
    """The WARNING must carry lag ms and the frame of the frozen loop thread."""
    _reset_watchdog()
    loop_thread_ident = threading.get_ident()
    park = threading.Event()
    extras = []
    for _ in range(_THREADS):
        t = threading.Thread(target=park.wait, name="stall-noise", daemon=True)
        t.start()
        extras.append(t)
    try:
        caplog.set_level(logging.WARNING, logger="VOD.RIP")
        loop_beat.install_lag_watchdog(threshold_ms=1000.0, log=logging.getLogger("VOD.RIP"))
        # This beat identity is what the watchdog resolves. Real app.py installs
        # it from the loop's own beat task, which is the same thread as here.
        loop_beat.beat()
        assert loop_beat._LOOP_THREAD_IDENT == loop_thread_ident

        def _hold_loop() -> None:
            # Deliberately ON the loop thread: this is the shape of the freeze.
            time.sleep(_BLOCK_S + 0.2)

        # Simulate the loop's own 1 Hz beat stopping while a sync call holds it.
        loop_beat.beat()
        _hold_loop()
        # Let the watchdog thread run its 250 ms sampling loop.
        await asyncio.sleep(0.8)

        records = [r for r in caplog.records if "EVENT LOOP LAG" in r.getMessage()]
        assert records, "watchdog never logged a WARNING for a >1 s beat gap"
        text = "\n".join(r.getMessage() for r in records)
        assert "EVENT LOOP LAG" in text and "ms" in text
        # sys._current_frames() identifies the loop thread even with 150 other
        # threads alive — the case where faulthandler's 100-thread cap drops it.
        assert "test_watchdog_names_the_loop_thread_under_a_thread_storm" in text, (
            "the WARNING did not name the blocked loop thread's frame:\n" + text
        )
        assert "loop-stall" not in text  # no file-only diagnostic substitute
    finally:
        park.set()
        for t in extras:
            t.join(timeout=0.2)


@pytest.mark.asyncio
async def test_preview_session_blocking_leaf_runs_off_the_loop(caplog):
    """The POST answers while a leaf blocks; the loop never goes silent."""
    _reset_watchdog()
    caplog.set_level(logging.WARNING, logger="VOD.RIP")
    loop_beat.install_lag_watchdog(threshold_ms=1000.0, log=logging.getLogger("VOD.RIP"))
    loop_beat.beat()

    caller_threads: list[str] = []

    def _blocking_verdict(url: str):
        caller_threads.append(threading.current_thread().name)
        time.sleep(_BLOCK_S)
        return None

    original = vod_availability.fresh_verdict
    vod_availability.fresh_verdict = _blocking_verdict  # type: ignore[assignment]
    try:
        gaps: list[float] = []
        running = True

        async def _beat() -> None:
            last = time.monotonic()
            while running:
                await asyncio.sleep(_BEAT_S)
                now = time.monotonic()
                gaps.append(now - last)
                last = now
                # THE WATCHDOG'S CONTRACT: a live loop stamps `beat()`. In the
                # app the lifespan's beat task does this; `ASGITransport` never
                # runs lifespan, so without this line `last_beat` stays at the
                # install instant and the watchdog fires on its own clock
                # (MEASURED: 1 250 ms, `beats=1`, a stack made of `_pytest/*`
                # frames and no request running) — a false red that says nothing
                # about the handler.
                loop_beat.beat()

        beat_task = asyncio.create_task(_beat())
        t0 = time.monotonic()
        # The watchdog samples from its install, which happens before pytest's
        # fixtures run: measured, a 1 250 ms hook block fired the WARNING with a
        # stack made of `_pytest/*` frames and `beats=1` — a measurement of
        # pytest's setup, not of the handler. Only records emitted from here on
        # can be attributed to the request below.
        caplog.clear()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/preview/session",
                json={"url": "https://www.twitch.tv/videos/1", "prefer_height": 360},
             timeout=10.0)
        elapsed = time.monotonic() - t0
        running = False
        await beat_task
        actual_gaps = gaps[2:]  # skip startup jitter

        assert resp.status_code in (200, 400, 404, 500), resp.text[:200]
        assert caller_threads, "the handler never reached fresh_verdict"
        assert "MainThread" not in caller_threads, (
            "fresh_verdict ran ON the event loop thread: " + str(caller_threads)
        )
        worst_gap = max(actual_gaps) if actual_gaps else 0.0
        assert worst_gap < _LOOP_BUDGET_S, (
            f"loop went silent for {worst_gap * 1000:.0f} ms during the click "
            f"(elapsed {elapsed:.2f}s)"
        )
        lags = [r for r in caplog.records if "EVENT LOOP LAG" in r.getMessage()]
        assert not lags, (
            "watchdog fired: the loop was blocked during the request "
            f"(elapsed {elapsed:.2f}s):\n" + "\n---\n".join(r.getMessage() for r in lags)
        )
    finally:
        vod_availability.fresh_verdict = original  # type: ignore[assignment]
        _reset_watchdog()


if __name__ == "__main__":
    assert _THREADS > 100  # the exact condition that hid MainThread from faulthandler
