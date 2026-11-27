"""Waiters must be woken by an event, never by a timer (audit PS10/PS11).

TWO MEASURED WAITS, both replaced by a single event wait on 2026-11-05:

  * ``ytdlp_guard._PriorityGate.acquire`` polled ``self._cond.wait(0.02)``.
    Every state change that can grant a turn already calls ``notify_all()``, so
    the 20 ms timer only burned CPU: 395 wakeups across the five guard test
    files (37 tests, 14.0 s) for zero extra grants.
  * ``ytdlp_hls.wait_cached_extract_info`` polled
    ``inflight[0].wait(min(0.2, remaining))``. The event IS the leader's
    completion signal, so the poll re-read the same answer: 8 wakeups for a
    1.5 s extract, and 117 230 wakeups in 0.5 s once the event was already set
    (``wait`` returns instantly, so the loop spun).

WHAT IS PINNED HERE, and it is behaviour not shape where it can be:

  * a parked waiter performs exactly ONE wait and does not re-run its loop
    (the counting ``Condition`` probe -- RED on the 20 ms poll),
  * it is released promptly by the holder's ``notify_all()``,
  * the priority order survives being event-driven (FIFO within a class),
  * an early ``_Grant.release()`` (the byte-transfer path) wakes a waiter,
  * the join waits ONCE for the whole remaining budget (RED on the 200 ms poll),
  * the join still times out when nobody sets the event,
  * the join still returns the leader's cached answer.
"""
from __future__ import annotations

import threading
import time

import pytest

from services import ytdlp_guard, ytdlp_hls

#: Generous: these tests assert ORDERING and wake COUNTS, not speed. The box is
#: known to throttle (a sibling suite recorded threads in Wait/Suspended for
#: seconds), so only the wake COUNT is tight and every wall-clock bound here is
#: a "did not hang / did not spin" bound.
_BOUND = 20.0


@pytest.fixture
def gate():
    g = ytdlp_guard.priority_lock
    g.reset()
    yield g
    g.reset()


class _CountingCond:
    """Transparent proxy for the gate's Condition that counts ``wait()`` calls."""

    def __init__(self, real) -> None:
        self._real = real
        self.waits = 0
        self.timeouts: list = []

    def __enter__(self):
        return self._real.__enter__()

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def wait(self, timeout=None):
        self.waits += 1
        self.timeouts.append(timeout)
        return self._real.wait(timeout)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _parked(gate, probe=None, bound: float = _BOUND) -> None:
    """Block until one caller is parked on the gate (asserted, never assumed)."""
    deadline = time.monotonic() + bound
    while time.monotonic() < deadline:
        with gate._cond:
            if len(gate._waiters) >= 1:
                return
        time.sleep(0.01)
    raise AssertionError("no caller ever parked on the gate")


def test_a_parked_waiter_waits_once_and_is_woken_by_notify(gate) -> None:
    """RED on the 20 ms poll: ~8 waits per 160 ms, i.e. waits != 1."""
    probe = _CountingCond(gate._cond)
    entered = threading.Event()
    release = threading.Event()
    acquired = threading.Event()
    failures: list = []

    def holder() -> None:
        with gate.acquire(kind="background"):
            entered.set()
            assert release.wait(_BOUND), "holder was never released"

    def waiter() -> None:
        try:
            with gate.acquire(kind="interactive"):
                acquired.set()
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assert
            failures.append(exc)

    gate._cond = probe
    try:
        holder_thread = threading.Thread(target=holder, daemon=True)
        holder_thread.start()
        assert entered.wait(_BOUND), "holder never entered the gate"

        waiter_thread = threading.Thread(target=waiter, daemon=True)
        waiter_thread.start()
        _parked(gate)

        time.sleep(0.16)
        assert probe.waits == 1, (
            f"a parked waiter ran {probe.waits} waits in 160 ms -- it is polling"
        )

        woke_from = time.monotonic()
        release.set()
        assert acquired.wait(_BOUND), "the waiter was never woken by notify_all()"
        latency = time.monotonic() - woke_from

        assert not failures, failures
        assert probe.waits == 1, "the waiter re-entered wait() after being granted"
        # One event-driven wait, but bounded so a wedged holder cannot
        # park this caller forever.
        assert len(probe.timeouts) == 1, probe.timeouts
        assert probe.timeouts[0] is not None, probe.timeouts
        assert latency < 2.0, f"waiter took {latency:.2f}s to wake after notify"
    finally:
        release.set()
        gate._cond = probe._real


def test_an_early_grant_release_wakes_a_waiter(gate) -> None:
    """The byte-transfer path gives the turn back early; a waiter must see it."""
    entered = threading.Event()
    release = threading.Event()
    handed_back = threading.Event()

    holder_grant: list = []

    def holder() -> None:
        with gate.acquire(kind="background") as grant:
            holder_grant.append(grant)
            entered.set()
            assert release.wait(_BOUND), "holder was never released"

    def waiter(acquired: threading.Event) -> None:
        with gate.acquire(kind="interactive"):
            acquired.set()

    holder_thread = threading.Thread(target=holder, daemon=True)
    holder_thread.start()
    assert entered.wait(_BOUND), "holder never entered the gate"

    acquired = threading.Event()
    threading.Thread(target=waiter, args=(acquired,), daemon=True).start()
    _parked(gate)

    woke_from = time.monotonic()
    holder_grant[0].release()  # early release, before the ``with`` ends
    assert acquired.wait(_BOUND), "early release never woke the waiter"
    assert time.monotonic() - woke_from < 2.0

    release.set()
    holder_thread.join(_BOUND)


def test_notify_keeps_the_priority_order(gate) -> None:
    """Event-driven wakes must not hand the turn to whoever happens to run."""
    order: list = []
    lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with gate.acquire(kind="background"):
            entered.set()
            assert release.wait(_BOUND)

    threading.Thread(target=hold, daemon=True).start()
    assert entered.wait(_BOUND)

    walker = threading.Event()

    def background_walk() -> None:
        walker.set()  # queued first...
        with gate.acquire(kind="background"):
            with lock:
                order.append("background")

    def preview() -> None:
        with gate.acquire(kind="interactive"):
            with lock:
                order.append("interactive")

    threading.Thread(target=background_walk, daemon=True).start()
    assert walker.wait(_BOUND)
    _parked(gate)
    time.sleep(0.05)
    threading.Thread(target=preview, daemon=True).start()
    deadline = time.monotonic() + _BOUND
    while time.monotonic() < deadline:
        with gate._cond:
            if len(gate._waiters) >= 2:
                break
        time.sleep(0.01)

    release.set()
    deadline = time.monotonic() + _BOUND
    while time.monotonic() < deadline and len(order) < 2:
        time.sleep(0.01)
    assert order == ["interactive", "background"], order


# --- wait_cached_extract_info ------------------------------------------------


class _FakeEvent:
    """Minimal stand-in for the inflight Event, recording each wait call."""

    def __init__(self) -> None:
        self.calls: list = []
        self._set = threading.Event()

    def wait(self, timeout=None):
        self.calls.append(timeout)
        return self._set.wait(timeout)

    def set(self) -> None:
        self._set.set()

    def is_set(self) -> bool:
        return self._set.is_set()


@pytest.fixture
def inflight():
    """Register one in-flight extract for a fixed key, clean up after."""
    url = "https://example.com/v/ps10-ps11"
    opts = {"quiet": True}
    key = ytdlp_hls._extract_cache_key(url, opts)
    event = _FakeEvent()
    box: dict = {"result": None, "error": None}
    with ytdlp_hls._EXTRACT_CACHE_LOCK:
        ytdlp_hls._EXTRACT_INFLIGHT[key] = (event, box)
    try:
        yield url, opts, key, event, box
    finally:
        with ytdlp_hls._EXTRACT_CACHE_LOCK:
            ytdlp_hls._EXTRACT_INFLIGHT.pop(key, None)
            ytdlp_hls._EXTRACT_INFO_CACHE.pop(key, None)
        event.set()


def test_the_join_waits_once_for_the_whole_budget(inflight) -> None:
    """RED on the 200 ms poll: the timeout recorded would be <= 0.2."""
    url, opts, key, event, _box = inflight
    leader_done = threading.Event()

    def leader() -> None:
        time.sleep(1.0)
        ytdlp_hls._cache_extract_result(key, {"formats": [{"a": 1}, {"b": 2}]})
        with ytdlp_hls._EXTRACT_CACHE_LOCK:
            ytdlp_hls._EXTRACT_INFLIGHT.pop(key, None)
        leader_done.set()
        event.set()

    threading.Thread(target=leader, daemon=True).start()
    started = time.monotonic()
    got = ytdlp_hls.wait_cached_extract_info(url, opts, timeout=1.6)
    elapsed = time.monotonic() - started

    assert leader_done.is_set(), "the join returned before the leader finished"
    assert got is not None
    assert len(event.calls) == 1, f"{len(event.calls)} waits -- it is polling"
    assert event.calls[0] is not None and event.calls[0] > 1.0, event.calls
    assert elapsed >= 0.9, f"returned after {elapsed:.3f}s, before the leader finished"


def test_the_join_times_out_when_nobody_notifies(inflight) -> None:
    """Nobody ever sets the event: the deadline must still fire, exactly once."""
    url, opts, _key, event, _box = inflight
    started = time.monotonic()
    result = ytdlp_hls.wait_cached_extract_info(url, opts, timeout=0.4)
    elapsed = time.monotonic() - started

    assert result is None
    assert 0.35 <= elapsed < 2.0, f"timed out after {elapsed:.3f}s for a 0.4s budget"
    assert len(event.calls) <= 2, f"{len(event.calls)} waits -- it is polling"


def test_a_finished_leader_never_spins_the_join(inflight) -> None:
    """A set event with no cached answer means "done": no wait, no spin.

    ``Event.wait`` returns instantly on a set event, so the old loop re-ran
    ``peek -> wait`` for the whole budget (measured 117 230 iterations in 0.5 s
    at 100% CPU). The leader has finished; there is nothing to join.
    """
    url, opts, _key, event, _box = inflight
    event.set()
    started = time.monotonic()
    result = ytdlp_hls.wait_cached_extract_info(url, opts, timeout=0.5)
    elapsed = time.monotonic() - started

    assert result is None
    assert elapsed < 0.2, f"returned after {elapsed:.3f}s -- it spun the loop"
    assert len(event.calls) == 0, event.calls


def test_the_join_returns_the_leaders_answer(inflight) -> None:
    """Completion still returns the cached payload, unchanged."""
    url, opts, key, event, _box = inflight
    info = {"id": "x", "formats": [{"a": 1}, {"b": 2}]}

    def leader() -> None:
        time.sleep(0.15)
        ytdlp_hls._cache_extract_result(key, info)
        with ytdlp_hls._EXTRACT_CACHE_LOCK:
            ytdlp_hls._EXTRACT_INFLIGHT.pop(key, None)
        event.set()

    threading.Thread(target=leader, daemon=True).start()
    got = ytdlp_hls.wait_cached_extract_info(url, opts, timeout=3.0)
    assert got is info
