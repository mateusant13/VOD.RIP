"""A Twitch backfill waiter must take the busy path, not wait on a wedged slot."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from services import archive_twitch


@pytest.fixture
def no_db(monkeypatch):
    monkeypatch.setattr(archive_twitch.archive_db, "worker_live", lambda: True)
    monkeypatch.setattr(archive_twitch.archive_db, "update_job", lambda *a, **k: None)


def _hold_all_slots(release: threading.Event) -> threading.Thread:
    sem = archive_twitch._BACKFILL_SEM
    held = threading.Event()

    def holder() -> None:
        for _ in range(2):
            assert sem.acquire(timeout=5.0), "semaphore was not free at test start"
        held.set()
        release.wait(5.0)
        for _ in range(2):
            sem.release()

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5.0), "holder never took both slots"
    return thread


def test_both_slots_wedged_yields_busy_refusal_inside_ceiling(no_db, monkeypatch, caplog):
    monkeypatch.setattr(archive_twitch, "_BACKFILL_SLOT_WAIT_CEILING_SEC", 0.2)
    release = threading.Event()
    holder = _hold_all_slots(release)
    try:
        with caplog.at_level(logging.ERROR, logger=archive_twitch.logger.name):
            started = time.monotonic()
            busy = archive_twitch._take_backfill_slot(
                "job-1", "vid-1", "chan-1", interactive=False,
            )
            elapsed = time.monotonic() - started
        assert busy is not None and busy["stopped"] == "busy", busy
        assert elapsed < 1.0, elapsed
        assert "wait_refused" in caplog.text, caplog.text
        assert "backfill/vid-1" in caplog.text, caplog.text
        assert "another-backfill" in caplog.text, caplog.text
    finally:
        release.set()
        holder.join(timeout=5.0)
    assert not holder.is_alive(), "holder thread leaked"


def test_free_slot_happy_path_still_returns_none(no_db, monkeypatch):
    monkeypatch.setattr(archive_twitch, "_BACKFILL_SLOT_WAIT_CEILING_SEC", 2.0)
    sem = archive_twitch._BACKFILL_SEM
    assert sem.acquire(timeout=5.0)  # 1 of 2 slots used
    try:
        started = time.monotonic()
        result = archive_twitch._take_backfill_slot(
            "job-2", "vid-2", "chan-2", interactive=False,
        )
        elapsed = time.monotonic() - started
        assert result is None, result
        assert elapsed < 1.0, elapsed
        assert sem._value == 0, f"expected both slots taken, value={sem._value}"
    finally:
        for _ in range(2):
            sem.release()
