"""Admission waits must refuse on expiry, not park an interactive caller forever."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from services import ytdlp_guard


@pytest.fixture
def gate():
    g = ytdlp_guard.priority_lock
    g.reset()
    yield g
    g.reset()


def test_wedged_gate_holder_yields_typed_refusal_inside_ceiling(gate, monkeypatch, caplog):
    monkeypatch.setattr(ytdlp_guard, "GATE_WAIT_CEILING_SEC", 0.2)
    entered = threading.Event()
    release = threading.Event()
    seen: dict = {}

    def wedged_holder() -> None:
        with gate.acquire(kind="background"):
            entered.set()
            release.wait(5.0)  # a real holder that never hands the turn back

    def waiter() -> None:
        started = time.monotonic()
        try:
            with gate.acquire(kind="interactive"):
                seen["granted"] = True
        except ytdlp_guard.YtdlpAdmissionRefused as exc:
            seen["refusal"] = str(exc)
        finally:
            seen["elapsed"] = time.monotonic() - started

    holder = threading.Thread(target=wedged_holder, daemon=True)
    holder.start()
    assert entered.wait(5.0), "holder never entered the gate"
    try:
        with caplog.at_level(logging.ERROR, logger=ytdlp_guard.logger.name):
            thread = threading.Thread(target=waiter, daemon=True)
            thread.start()
            thread.join(timeout=2.0)
        assert not thread.is_alive(), "gate waiter outlived the ceiling"
        assert "refusal" in seen, seen
        assert "granted" not in seen, seen
        assert seen["elapsed"] < 1.0, seen["elapsed"]
        assert "wait_refused" in caplog.text and "gate/interactive" in caplog.text, caplog.text
        assert "background" in caplog.text, caplog.text  # the holder is named
    finally:
        release.set()
        holder.join(timeout=5.0)
    assert not holder.is_alive(), "holder thread leaked"


def test_gate_happy_path_still_grants_after_release(gate, monkeypatch):
    monkeypatch.setattr(ytdlp_guard, "GATE_WAIT_CEILING_SEC", 2.0)
    entered = threading.Event()
    release = threading.Event()
    granted = threading.Event()
    failures: list = []

    def holder() -> None:
        with gate.acquire(kind="background"):
            entered.set()
            release.wait(5.0)

    def waiter() -> None:
        try:
            with gate.acquire(kind="interactive"):
                granted.set()
        except BaseException as exc:  # surfaced by the assert below
            failures.append(exc)

    holder_thread = threading.Thread(target=holder, daemon=True)
    holder_thread.start()
    assert entered.wait(5.0)
    waiter_thread = threading.Thread(target=waiter, daemon=True)
    waiter_thread.start()
    time.sleep(0.05)
    release.set()
    waiter_thread.join(timeout=2.0)
    holder_thread.join(timeout=5.0)
    assert not waiter_thread.is_alive() and not holder_thread.is_alive()
    assert not failures, failures
    assert granted.is_set(), "a released gate must still grant the next caller"


def test_leaked_lane_lock_yields_typed_refusal_inside_ceiling(monkeypatch, caplog):
    monkeypatch.setattr(ytdlp_guard, "LANE_LOCK_CEILING_SEC", 0.2)
    lock = threading.Lock()
    locked = threading.Event()
    release = threading.Event()

    def holder() -> None:
        lock.acquire()
        locked.set()
        release.wait(5.0)
        lock.release()

    holder_thread = threading.Thread(target=holder, daemon=True)
    holder_thread.start()
    assert locked.wait(5.0)
    try:
        with caplog.at_level(logging.ERROR, logger=ytdlp_guard.logger.name):
            started = time.monotonic()
            with pytest.raises(ytdlp_guard.YtdlpAdmissionRefused):
                ytdlp_guard._acquire_lane(lock, "lane/extract")
            elapsed = time.monotonic() - started
        assert elapsed < 1.0, elapsed
        assert "wait_refused" in caplog.text and "lane/extract" in caplog.text, caplog.text
    finally:
        release.set()
        holder_thread.join(timeout=5.0)
    assert not holder_thread.is_alive(), "holder thread leaked"
    # Happy path on the same real primitive once the holder is gone.
    ytdlp_guard._acquire_lane(lock, "lane/extract")
    lock.release()
