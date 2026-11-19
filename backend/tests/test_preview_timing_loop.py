"""The event loop must never wait on the preview-timing ledger lock.

WHY THIS TEST EXISTS (measured 2026-11-19 08:12:09Z)
`log_preview_timing` is called ON THE LOOP (`POST /api/preview/timing` — the
client's beacon on every milestone — plus `preview_session_seek` and
`preview_create_session`). It used to write `state/preview-timing.jsonl` under a
process-wide `threading.Lock` that every proxy/hls/warm worker thread also takes,
so a slow worker write made THE LOOP the waiter:

    kill log: 08:11:35.637 strike 1/3 verdict=silent loop_beat=307->307
              08:11:52.638 strike 2/3 verdict=silent loop_beat=307->307
              08:12:09.652 ERROR nothing is listening on 127.0.0.1:7897 - exiting
    same window: 28 s with no log line from any thread, then 12
    `VOD.RIP.preview_timing` lines inside 322 ms (the queued writers released)

`run.py`'s watchdog is right to exit a process whose loop never beats; the fix is
that the loop stops doing file I/O for a measurement. Two arms, so this file can
never pass while the defect is present:

  * loop arm   — a thread holds the lock; the loop's emit must return immediately
                 and a 100 ms ticker must keep ticking;
  * direct arm — the same hold on the pre-fix shape (`_emit_now`) MUST block the
                 ticker, which proves the first arm is measuring something.
"""
import asyncio
import threading
import time

import pytest

from services import preview_timing

HOLD_S = 0.6


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """Point the module at a tmp ledger so the real one is never touched."""
    path = tmp_path / "preview-timing.jsonl"
    monkeypatch.setattr(preview_timing, "_TIMING_LEDGER", path)
    return path


def _hold_lock_in_thread() -> tuple[threading.Thread, threading.Event, threading.Event]:
    taken = threading.Event()
    stop = threading.Event()

    def _hold() -> None:
        with preview_timing._TIMING_LEDGER_LOCK:
            taken.set()
            deadline = time.monotonic() + HOLD_S
            while time.monotonic() < deadline and not stop.is_set():
                time.sleep(0.01)

    thread = threading.Thread(target=_hold, name="test-ledger-holder", daemon=True)
    thread.start()
    assert taken.wait(5.0), "the test could not take the ledger lock"
    return thread, taken, stop


async def _emit_with_ticker(emit) -> tuple[float, float]:
    """Run `emit` on the loop while a 100 ms ticker measures the worst gap."""
    gaps = []

    async def ticker() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.15)  # ticker warm
    t0 = time.monotonic()
    emit()
    emit_ms = (time.monotonic() - t0) * 1000
    await asyncio.sleep(0.15)
    task.cancel()
    return emit_ms, max(gaps or [0.0])


def _wait_for_ledger(path, want: int, timeout_s: float = 5.0) -> int:
    deadline = time.monotonic() + timeout_s
    lines = 0
    while time.monotonic() < deadline:
        if path.exists():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines >= want:
                return lines
        time.sleep(0.02)
    return lines


def test_loop_emit_does_not_wait_on_the_ledger_lock(ledger):
    """The fixed path: the emit returns at once, the line still lands later."""
    thread, _taken, stop = _hold_lock_in_thread()

    def _emit() -> None:
        preview_timing.log_preview_timing(
            platform="twitch", surface="server", event="loop_arm", server_ms=1.0,
        )

    emit_ms, worst_gap = asyncio.run(_emit_with_ticker(_emit))
    stop.set()
    thread.join(timeout=HOLD_S + 2)

    assert emit_ms < 200, f"the loop waited {emit_ms:.0f} ms on the ledger lock"
    assert worst_gap < 0.3, f"the loop ticker stalled for {worst_gap:.2f}s"
    assert _wait_for_ledger(ledger, 1) == 1, "the line never reached the ledger"


def test_direct_write_arm_does_block_the_loop(ledger):
    """The control bites: the pre-fix shape must stall the same ticker."""
    thread, _taken, stop = _hold_lock_in_thread()

    def _emit() -> None:
        preview_timing._emit_now(
            "PREVIEW_TIMING platform=Twitch surface=server event=direct_arm",
            {"ts": "test", "platform": "twitch", "surface": "server",
             "event": "direct_arm", "open_ms": None, "seek_ms": None,
             "server_ms": 1, "sid": "", "detail": "test"},
        )

    emit_ms, worst_gap = asyncio.run(_emit_with_ticker(_emit))
    stop.set()
    thread.join(timeout=HOLD_S + 2)

    assert emit_ms > 300, (
        f"the direct write returned in {emit_ms:.0f} ms while a thread held the "
        "lock - the control no longer bites, so the other arm proves nothing"
    )
    assert worst_gap > 0.3, f"the direct write did not stall the ticker ({worst_gap:.2f}s)"
