"""Queue progress must survive a crash AT a transition (report.md #16).

The queue used to be flushed only through a 15 s throttle
(``_QUEUE_PERSIST_INTERVAL``), so a crash lost up to 15 s of state — and a
whole transition (Starting -> Downloading, Downloading -> Encoding, ...) that
landed inside the window was dropped outright. Transitions are now written
before the call returns; only percentage/ETA ticks inside the same phase stay
throttled.

Clock is faked at ``services.download_persistence.time``: no sleeps, no
wall-clock flakiness. Disk assertions read the real ``queue.json``.
"""

from __future__ import annotations

import json
import types

import pytest

import services.download_persistence as dp_mod
from models.schemas import DownloadState
from services.download_persistence import DownloadPersistence
from services.download_utils import _QUEUE_PERSIST_INTERVAL

VOD_URL = "https://kick.com/realchannel/videos/123456"


class _Clock:
    """Monotonic clock under test control."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(
        dp_mod, "time", types.SimpleNamespace(monotonic=fake.monotonic)
    )
    return fake


def _state(download_id: str, status: str, progress: int = 0) -> DownloadState:
    return DownloadState(
        download_id=download_id, url=VOD_URL, status=status, progress=progress
    )


def _queue_on_disk(db: DownloadPersistence) -> list[dict]:
    return json.loads(db._queue_file.read_text(encoding="utf-8"))


def _entry_on_disk(db: DownloadPersistence, download_id: str) -> dict:
    for entry in _queue_on_disk(db):
        if entry.get("download_id") == download_id:
            return entry
    raise AssertionError(f"{download_id} missing from queue.json")


def test_transition_is_on_disk_before_the_throttle_window_expires(clock):
    """Starting -> Downloading is written NOW, not 15 s later."""
    db = DownloadPersistence()
    state = _state("dl-transition", "Starting...")
    db.maybe_persist_queue_progress("dl-transition", state, {"url": VOD_URL})
    assert _entry_on_disk(db, "dl-transition")["status"] == "Starting..."

    # Well inside the 15 s window, and the clock never advances again before
    # the assertion: the transition itself must have forced the write.
    clock.advance(_QUEUE_PERSIST_INTERVAL / 5)
    state.status = "Downloading 1%"
    state.progress = 1
    db.maybe_persist_queue_progress("dl-transition", state, {"url": VOD_URL})

    entry = _entry_on_disk(db, "dl-transition")
    assert entry["status"] == "Downloading 1%"
    assert entry["progress"] == 1


def test_percentage_tick_inside_the_window_does_not_write(clock):
    """Same-phase progress ticks stay throttled — the throttle is not gone."""
    db = DownloadPersistence()
    state = _state("dl-tick", "Downloading 1%", progress=1)
    db.maybe_persist_queue_progress("dl-tick", state, {"url": VOD_URL})
    before_bytes = db._queue_file.read_bytes()
    before_mtime = db._queue_file.stat().st_mtime_ns

    clock.advance(_QUEUE_PERSIST_INTERVAL / 2)
    state.status = "Downloading 2%"
    state.progress = 2
    db.maybe_persist_queue_progress("dl-tick", state, {"url": VOD_URL})

    assert db._queue_file.stat().st_mtime_ns == before_mtime
    assert db._queue_file.read_bytes() == before_bytes

    # Past the window the tick does land — throttling, not silencing.
    clock.advance(_QUEUE_PERSIST_INTERVAL)
    db.maybe_persist_queue_progress("dl-tick", state, {"url": VOD_URL})
    assert _entry_on_disk(db, "dl-tick")["status"] == "Downloading 2%"


def test_reload_reproduces_the_paused_transition(clock):
    """A crash right after Paused reloads that exact state from disk."""
    db = DownloadPersistence()
    state = _state("dl-reload", "Downloading 40%", progress=40)
    db.maybe_persist_queue_progress("dl-reload", state, {"url": VOD_URL})
    clock.advance(_QUEUE_PERSIST_INTERVAL / 3)
    state.status = "Paused"
    db.maybe_persist_queue_progress("dl-reload", state, {"url": VOD_URL})

    # Fresh instance = process restart reading the same queue.json.
    reloaded = DownloadPersistence()
    entry = _entry_on_disk(reloaded, "dl-reload")
    assert entry["status"] == "Paused"
    assert entry["url"] == VOD_URL
    assert entry["progress"] == 40
    state_back = reloaded.queue_entry_to_state(entry)
    assert state_back is not None
    assert (state_back.download_id, state_back.status) == ("dl-reload", "Paused")


def test_two_rapid_transitions_leave_the_newer_state_on_disk(clock):
    """Downloading -> Encoding inside one window: the LAST state wins, not dropped."""
    db = DownloadPersistence()
    state = _state("dl-rapid", "Starting...")
    db.maybe_persist_queue_progress("dl-rapid", state, {"url": VOD_URL})

    clock.advance(0.2)
    state.status = "Downloading 5%"
    state.progress = 5
    db.maybe_persist_queue_progress("dl-rapid", state, {"url": VOD_URL})

    clock.advance(0.2)
    state.status = "Encoding 91%"
    state.progress = 91
    db.maybe_persist_queue_progress("dl-rapid", state, {"url": VOD_URL})

    assert _entry_on_disk(db, "dl-rapid")["status"] == "Encoding 91%"
    assert _entry_on_disk(db, "dl-rapid")["progress"] == 91


def test_transition_never_writes_a_completed_entry(clock):
    """Completed is handled by history, never left behind in the queue."""
    db = DownloadPersistence()
    state = _state("dl-done", "Downloading 99%", progress=99)
    db.maybe_persist_queue_progress("dl-done", state, {"url": VOD_URL})

    state.status = "Completed"
    db.maybe_persist_queue_progress("dl-done", state, {"url": VOD_URL})
    assert all(
        entry.get("download_id") != "dl-done" or entry.get("status") != "Completed"
        for entry in _queue_on_disk(db)
    )
