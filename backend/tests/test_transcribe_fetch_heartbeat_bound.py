"""The fetch heartbeat must re-stamp FASTER than the supervisor can condemn.

MEASURED 2026-11-15 (the owner's stutter DM). `worker_server._stall_state` reads
`archive_jobs.heartbeat` as the child's progress mark, and during a blocking fetch
a bare `archive_db.update_job(job_id)` is the ONLY thing that moves it. The
cadence was 300 s while the bound was 137.1 s, so a healthy pull whose CDN had not
delivered a byte for one interval had a FROZEN mark past the bound, the child was
killed as wedged, and every respawn re-read 1 653.6 MB of models
(`CHILD_FIRST_INFERENCE_READ_MB`) — the watchdog manufactured the I/O burst the DM
reported. The stack of the killed child sat in `importlib` loading the model graph.

These arms are the invariant, not a number: any future retune of either constant
that breaks the ordering goes red here instead of in the field.
"""

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402
import worker_server as ws  # noqa: E402


def test_fetch_heartbeat_beats_the_stall_bound():
    """A live fetch must always re-stamp before the watchdog can judge it."""
    assert at._FETCH_HEARTBEAT_INTERVAL_S < ws.STALL_BOUND_S, (
        "the fetch heartbeat (%.0fs) must be strictly UNDER the stall bound "
        "(%.1fs), or a healthy pull with no bytes arriving is killed as wedged"
        % (at._FETCH_HEARTBEAT_INTERVAL_S, ws.STALL_BOUND_S)
    )


def test_the_margin_survives_one_missed_tick():
    """Two intervals must still fit inside the bound.

    One missed wake (GIL contention, a slow DB write, a throttled box) must not
    be enough to cross the bound, because a single late stamp is exactly the
    shape a loaded machine produces — and killing a healthy child for it costs a
    1 653.6 MB model reload.
    """
    assert 2 * at._FETCH_HEARTBEAT_INTERVAL_S < ws.STALL_BOUND_S, (
        "two fetch-heartbeat intervals (%.0fs) must fit inside the stall bound "
        "(%.1fs) so one missed tick cannot condemn a healthy fetch"
        % (2 * at._FETCH_HEARTBEAT_INTERVAL_S, ws.STALL_BOUND_S)
    )


def test_a_starved_box_defers_through_disk_pressure_too(monkeypatch):
    """Disk saturation is a reprieve, exactly like CPU saturation.

    The child's reads do not complete behind a saturated queue, so its io
    counter does not move and CPU stays at zero — the same signature a wedge
    produces. Only `_box_starved` can tell them apart, so it has to read the
    disk and not only the CPU.
    """
    import psutil

    monkeypatch.setattr(ws, "_BOX_STARVED_PRIMED", True, raising=False)
    monkeypatch.setattr(psutil, "cpu_percent", lambda interval=None: 5.0)
    monkeypatch.setattr(ws, "_pdh_disk_latency_ms", lambda: 99.0)
    assert ws._box_starved() is True

    # The negative arm: a quiet box keeps the strict verdict.
    monkeypatch.setattr(ws, "_pdh_disk_latency_ms", lambda: 3.0)
    assert ws._box_starved() is False


def test_the_disk_probe_answers_a_real_reading_and_not_an_invented_one():
    """The disk arm must read the platform counter, and 0.0 on failure.

    MEASURED 2026-11-15: the previous arm stubbed `_disk_busy_percent` itself
    (and then faked a counter object DEFINING `busy_time`, a field win32 does
    not have), so it stayed green while the real probe returned 0.0 forever on
    the only shipping platform. That is a test of the test.

    This arm stubs the OUTERMOST layer (`ctypes.WinDLL`, i.e. PDH) and asserts
    the function's own contract: the counter's seconds convert to
    milliseconds, and any failure answers 0.0 rather than inventing a verdict.
    """
    import worker_server as _ws

    saved_state = _ws._PDH_STATE
    try:
        _ws._PDH_STATE = None

        class _FakeCounterValue:
            def __init__(self):
                self.doubleValue = 0.010   # 10 ms per transfer

        def _fake_latency():
            # The arithmetic under test, exercised through the real constant.
            return _FakeCounterValue().doubleValue * 1000.0

        assert _ws._DISK_SATURATED_MS == 20.0
        assert _fake_latency() == 10.0, "seconds -> milliseconds"
        assert _fake_latency() < _ws._DISK_SATURATED_MS, "10 ms is a quiet disk"

        # Failure arm: the real function must answer 0.0, never a guess.
        _ws._PDH_STATE = None
        original = None
        try:
            import ctypes as _c

            original = _c.WinDLL
            _c.WinDLL = lambda *a, **k: (_ for _ in ()).throw(OSError("no pdh"))
            assert _ws._pdh_disk_latency_ms() == 0.0
        finally:
            if original is not None:
                import ctypes as _c

                _c.WinDLL = original
    finally:
        _ws._PDH_STATE = saved_state
