"""The queue owner reaps a dead predecessor's claim instead of starving.

Measured 2026-11-07 22:16-23:00 local on this box: a transcribe child died
holding `transcribe-twitch-2922352955` in 'running'. The row's `work_heartbeat`
froze at 01:16:04Z while a LIVE worker stamped the `transcribe` heartbeat every
~30 s, so `worker_live()` was true, `_claim_next_job()` skipped the row and four
queued jobs waited — every dispatcher logging "another consumer owns the queue".
`reap_orphaned_running_jobs` existed but was only called from
`app._boot_maintenance`, i.e. once per app boot, so the starvation lasted until
a restart.
"""
import threading
import time

import pytest

from services import archive_transcribe as at


def test_the_idle_path_reaps_orphans_but_not_once_per_poll(monkeypatch):
    calls = []

    # The worker's stop flag is PROCESS-GLOBAL by design (a real shutdown latches
    # it), so a test that inherits an already-set flag returns from _run_worker
    # before its first pass ever reaps — measured as this test failing only in a
    # full-suite run while green in its own file. The test owns its own Event
    # instead of assuming the module's is clear.
    monkeypatch.setattr(at, "_WORKER_STOP", threading.Event())
    monkeypatch.setattr(at, "_last_reap_at", 0.0)
    monkeypatch.setattr(
        at.archive_db, "reap_orphaned_running_jobs",
        lambda **kw: calls.append(kw) or 0,
    )
    monkeypatch.setattr(at, "_reap_lease_seconds", lambda: 600.0)
    # Stop on LOOP PROGRESS, not on sleep calls: `_run_worker` now performs a
    # bounded POT-provider boot that sleeps 0.2 s and 15 s several times BEFORE
    # the loop (MEASURED 2026-11-28: a sleep-counting fake consumed its budget
    # during boot, so the loop never ran and the arm read "reap got 0" while
    # the product was fine). One stamp proves the loop started.
    stamps = []

    def fake_heartbeat(tag, pid=None):
        stamps.append((tag, pid))
        if len(stamps) >= 3:
            at._WORKER_STOP.set()

    monkeypatch.setattr(at.archive_db, "worker_heartbeat", fake_heartbeat)
    # `_run_worker` now calls `_claim_next_job(..., network_only=...)`
    # (archive_transcribe.py:11914). A zero-kwarg fake raised TypeError inside the
    # loop, so the reap arm "got 0" and the pid arm never reached its assertion.
    monkeypatch.setattr(
        at, "_claim_next_job",
        lambda exclude_ids=None, *, allow_chat=True, network_only=False: None,
    )
    monkeypatch.setattr(at.time, "sleep", lambda s: None)

    clock = [1000.0]

    def fake_monotonic():
        clock[0] += 5.0
        return clock[0]

    monkeypatch.setattr(at.time, "monotonic", fake_monotonic)

    # Three loop passes, each advancing the fake clock 5 s: the first reaps,
    # the next two are inside the 60 s interval and must NOT touch the DB.
    monkeypatch.setattr(at.time, "sleep", lambda _s: None)
    try:
        at._run_worker(once=False, poll_interval=2.0, max_workers=1)
    finally:
        at._WORKER_STOP.clear()

    assert len(calls) == 1, f"expected exactly one reap in the interval, got {len(calls)}"
    assert calls[0].get("lease_sec") == 600, "the reap must use the owner-aware lease"


def test_the_reap_lease_is_still_the_two_hour_default_for_a_live_foreign_owner(
    monkeypatch, live_foreign_pid
):
    """A periodic reap MUST NOT shorten the lease while another consumer lives."""
    from services import archive_db

    assert archive_db.ORPHANED_JOB_LEASE_SEC >= 3600
    # The wiring (does the loop USE this lease?) is proved by behaviour in
    # `test_the_idle_path_reaps_orphans_but_not_once_per_poll`, which patches
    # `_reap_lease_seconds` and reads the value that reaches the reap. A
    # `inspect.getsource` check on top of that one only guards the TEXT, and it
    # went falsely red the day a lane edited the module while the suite ran
    # (measured 2026-11-10: linecache handed back stale line offsets).

    monkeypatch.setattr(archive_db, "worker_heartbeat_owner", lambda tag: live_foreign_pid)
    assert at._reap_lease_seconds() == archive_db.ORPHANED_JOB_LEASE_SEC


def test_a_dead_owners_claim_is_reaped_with_the_short_lease(monkeypatch):
    """The 2h lease only guards a row ANOTHER live consumer may own."""
    monkeypatch.setattr(at.archive_db, "ORPHANED_JOB_LEASE_SEC", 7200)
    monkeypatch.setattr(at.archive_db, "worker_heartbeat_owner", lambda tag: None)
    assert at._reap_lease_seconds() == at._REAP_LEASE_S

    monkeypatch.setattr(at.archive_db, "worker_heartbeat_owner", lambda tag: at.os.getpid())
    assert at._reap_lease_seconds() == at._REAP_LEASE_S, "our own stamp cannot own a row we do not run"

    monkeypatch.setattr(at.archive_db, "worker_heartbeat_owner", lambda tag: 2 ** 22)
    assert at._reap_lease_seconds() == at._REAP_LEASE_S, (
        "a DEAD foreign owner proves the claim is orphaned, so the short lease is safe"
    )

    def boom(tag):
        raise RuntimeError("db gone")

    monkeypatch.setattr(at.archive_db, "worker_heartbeat_owner", boom)
    assert at._reap_lease_seconds() == 7200, "an unreadable owner must fall back to the safe lease"


def test_the_transcribe_heartbeat_carries_its_pid(monkeypatch):
    """Without the pid, the owner-aware lease cannot tell live from dead.

    Runs the REAL loop for two idle passes and records what it stamped: a
    pid-less stamp would make every live consumer look dead, which shortens
    the reap lease to 10 min and can requeue a healthy silent download.
    """
    stamps = []

    def fake_heartbeat(tag, pid=None):
        stamps.append((tag, pid))
        if len(stamps) >= 2:
            at._WORKER_STOP.set()

    monkeypatch.setattr(at.archive_db, "worker_heartbeat", fake_heartbeat)
    monkeypatch.setattr(at.archive_db, "reap_orphaned_running_jobs", lambda **kw: 0)
    monkeypatch.setattr(at, "_last_reap_at", 0.0)
    # `_run_worker` now calls `_claim_next_job(..., network_only=...)`
    # (archive_transcribe.py:11914). A zero-kwarg fake raised TypeError inside the
    # loop, so the reap arm "got 0" and the pid arm never reached its assertion.
    monkeypatch.setattr(
        at, "_claim_next_job",
        lambda exclude_ids=None, *, allow_chat=True, network_only=False: None,
    )
    monkeypatch.setattr(at.time, "monotonic", lambda: 1e9)

    monkeypatch.setattr(at.time, "sleep", lambda _s: None)
    try:
        at._run_worker(once=False, poll_interval=0.1, max_workers=1)
    finally:
        at._WORKER_STOP.clear()

    assert stamps, "the loop must stamp liveness"
    assert all(tag == "transcribe" for tag, _ in stamps)
    assert all(pid == at.os.getpid() for _, pid in stamps), f"pid-less stamp: {stamps}"
