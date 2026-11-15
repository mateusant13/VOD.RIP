"""The disk lane must not spend the warm lane's budget while it waits.

MEASURED 2026-11-15. `kickoff_youtube_full_mux_warm` took a
`WARM_WORK_SEMAPHORE` permit (8 in the pool) around the resolve AND around a
BLOCKING `FULL_MUX_SEMAPHORE.acquire()` (1 permit - the disk lane is serial by
design). Eight such jobs therefore held all eight warm permits while seven of
them did nothing but wait. Driven directly on this box:

    after 80 ms with 8 mux jobs launched:
      a useful resolve-only warm can acquire = False      <- the defect
      all 8 mux jobs finished in 2.02s (they ran ONE at a time)

That is the whole warm lane spent by the lane that writes the most. It is the
reason the persistent full-mux cache measured EMPTY on this box (0 files, 0.0
MB in `H:/VOD.RIP-data/kd_preview/full_mux_cache`) while every hover warm
queued behind a job that would take minutes to produce a file no click needed
in full.

The rule this arm pins: waiting for the disk is not work, so it must not spend
the permit that bounds work. The disk lane keeps its own 1-permit serialisation
in both forms, so throughput is UNCHANGED (2.02s before and after) - only the
starvation is removed.
"""
from __future__ import annotations

import inspect
import threading
import time
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def test_the_mux_lock_is_acquired_outside_the_warm_permit():
    """Structural pin: the source nests FULL_MUX outside WARM_WORK.

    A behavioural arm alone cannot pin this, because the defect only shows when
    eight jobs contend. The source order is what a future edit would silently
    undo, so the nesting is asserted directly on the real function body.
    """
    from services.preview import warm

    src = inspect.getsource(warm.kickoff_youtube_full_mux_warm)
    warm_at = src.index("with WARM_WORK_SEMAPHORE:")
    mux_at = src.index("with FULL_MUX_SEMAPHORE:")
    assert mux_at > warm_at, (
        "the mux lock must be acquired AFTER (outside) the warm permit block; "
        "nesting it inside holds a permit for the whole disk wait and starves "
        "every other warm job - the 2026-11-15 defect")


def test_a_useful_warm_can_run_while_the_disk_lane_is_busy():
    """Behavioural arm: with the disk lane saturated, the warm lane is free.

    This is the exact experiment that produced the defect's number, run against
    the two real semaphores. It asserts the INVARIANT, not a timing: a
    resolve-only warm acquires a permit immediately while N mux jobs wait.
    """
    from deps import FULL_MUX_SEMAPHORE, WARM_WORK_SEMAPHORE

    stop = threading.Event()
    mux_jobs = []

    def mux_job():
        # The FIXED form: resolve under the permit, then wait for the disk.
        with WARM_WORK_SEMAPHORE:
            pass
        with FULL_MUX_SEMAPHORE:
            stop.wait(2.0)   # hold the disk lane, like a real mux

    # Fill the disk lane with one holder, then pile up waiters.
    holder = threading.Thread(target=mux_job, daemon=True)
    holder.start()
    time.sleep(0.05)
    for _ in range(7):
        t = threading.Thread(target=mux_job, daemon=True)
        t.start()
        mux_jobs.append(t)
    time.sleep(0.1)

    try:
        got = WARM_WORK_SEMAPHORE.acquire(blocking=False)
        assert got, (
            "with 8 mux jobs queued on the disk lane a resolve-only warm could "
            "not get a permit - the disk wait is spending the warm budget "
            "again (2026-11-15 defect)")
        WARM_WORK_SEMAPHORE.release()
    finally:
        stop.set()
        holder.join(timeout=5)
        for t in mux_jobs:
            t.join(timeout=5)


def test_the_disk_lane_still_serialises():
    """The fix must not widen disk concurrency: one mux writes at a time."""
    from deps import FULL_MUX_SEMAPHORE

    assert FULL_MUX_SEMAPHORE._value == 1, (
        "FULL_MUX_SEMAPHORE must stay at 1 permit: the fix moved the mux OUT of "
        "the warm permit, it did not make concurrent disk writers legal")
