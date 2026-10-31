"""Liveness must not depend on readiness.

Measured 2026-10-14: 5 of 40 /api/health probes timed out (12.5% failure rate).
The probe runs four sqlite reads plus a JSONL parse in ONE worker thread, and
those reads can block for the full sqlite busy_timeout (10s) - 4x the dev
supervisor's own 2.5s probe timeout (scripts/dev-all.mjs:215). Three missed
probes in a row and the watchdog taskkills a LIVE api mid-request.

The supervisor only needs the 200; every field in the answer is already
best-effort and documented to degrade to None/False.

RED ARM: change _HEALTH_PROBE_BUDGET_SEC to something above the supervisor
timeout (e.g. 30) and test_budget_is_short_of_the_supervisor_timeout fails.
"""
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent


def _budget():
    text = (BACKEND / "routers" / "system.py").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("_HEALTH_PROBE_BUDGET_SEC"):
            return float(line.split("=")[1].strip())
    raise AssertionError("_HEALTH_PROBE_BUDGET_SEC is not defined in system.py")


def test_budget_is_short_of_the_supervisor_timeout():
    """RED: set the budget to 30 and this fails - the supervisor kills first."""
    supervisor_timeout = 2.5
    budget = _budget()
    assert budget < supervisor_timeout, (
        "health probe budget %.1fs is not under the supervisor probe timeout"
        " %.1fs - three misses and the watchdog kills a live API"
        % (budget, supervisor_timeout)
    )


def test_the_probe_is_wrapped_in_a_deadline():
    """RED: drop the wait_for and the budget is a knob that never fires."""
    text = (BACKEND / "routers" / "system.py").read_text(encoding="utf-8")
    assert "asyncio.wait_for(" in text and "HEALTH_EXECUTOR, _probe" in text
    assert "except asyncio.TimeoutError:" in text


def test_a_timeout_degrades_instead_of_raising():
    """The degraded tuple is the documented contract: None/False, never 500."""
    text = (BACKEND / "routers" / "system.py").read_text(encoding="utf-8")
    i = text.find("except asyncio.TimeoutError:")
    assert i > 0
    tail = text[i: i + 600]
    assert "None, False, False, None, None" in tail


# --- single flight (added 2026-10-26) -----------------------------------------
#
# The deadline above bounds how long /api/health WAITS. It does not bound how long
# a HEALTH_EXECUTOR worker is OCCUPIED, and that is the failure that took the API
# down: measured 2026-10-26 the supervisor restarted the API every 25-90 s
# ("API silent on :7897 for 60s"), a stall used 0.04 cores against 2.4 when healthy
# (blocked, not spinning), and `_probe`'s four sqlite reads on the 9.6 GB archive
# can block for the full busy_timeout. Six timed-out probes exhausted the pool, and
# from then on the supervisor's own probe queued behind them.


def _system_module():
    import importlib

    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    return importlib.import_module("routers.system")


def _reset_probe_state(system):
    with system._probe_state_lock:
        system._probe_inflight = False
        system._probe_cached = None
        system._probe_cached_at = 0.0


def test_one_stalled_read_occupies_one_executor_slot_not_six():
    """RED ARM: delete the `if _probe_inflight:` guard and 8 concurrent callers all
    enter read_fn (seen == 8), which is exactly how six workers get stuck and the
    liveness endpoint stops answering."""
    import threading
    import time as _time

    system = _system_module()
    _reset_probe_state(system)

    seen = []
    barrier = threading.Barrier(8)

    def slow_read():
        seen.append(_time.monotonic())
        _time.sleep(0.25)  # stand-in for the sqlite busy_timeout
        return ("pending", True, True, 3, None)

    out = []

    def call():
        barrier.wait()
        out.append(system._probe_single_flight(slow_read))

    threads = [threading.Thread(target=call) for _ in range(8)]
    t0 = _time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    elapsed = _time.monotonic() - t0

    assert not any(t.is_alive() for t in threads), "a probe caller blocked forever"
    assert len(seen) == 1, "expected ONE read into the stalled DB, saw %d" % len(seen)
    assert len(out) == 8
    assert elapsed < 1.5, "callers queued behind the read for %.2fs" % elapsed


def test_a_second_probe_inside_the_ttl_does_not_touch_the_db():
    """The supervisor, the browser and tooling all poll; the TTL keeps that flat."""
    system = _system_module()
    _reset_probe_state(system)

    calls = []

    def read():
        calls.append(1)
        return (1, True, True, 1, None)

    assert system._probe_single_flight(read) == (1, True, True, 1, None)
    assert system._probe_single_flight(read) == (1, True, True, 1, None)
    assert len(calls) == 1, "the TTL did not serve the cached probe (%d reads)" % len(calls)


def test_health_wires_the_single_flight_probe():
    text = (BACKEND / "routers" / "system.py").read_text(encoding="utf-8")
    assert "_probe_single_flight(_probe_reads)" in text
    assert "HEALTH_EXECUTOR, _probe" in text
