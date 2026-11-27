"""One backfill batch must not own the write lock from first probe to last COMMIT.

MEASURED 2026-11-27 on the owner's live archive (read-only py-spy dumps of the
transcribe child, pid 25168): thread ``transcribe_1`` sat in
``insert_messages (archive_db.py:3453)`` / ``write_transaction (2570)`` in 40/40
dumps over 24 s while three ``execute (2511)`` threads waited on ``_lock`` and
chat sinks requeued with ``database is locked``. ``_MESSAGES_COMMIT_CHUNK``
released SQLite's lock between commits but the outer ``with _lock`` did not, so
one backfill parked every writer in the process for the whole batch.

The arms below run against a scratch WAL DB, never the owner's archive. The
first arm fails on the pre-fix bytes (one lock hold per batch); the second
proves a plain insert still lands while a backfill is in flight.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import traceback
from pathlib import Path

import pytest

from services import archive_db


@pytest.fixture()
def scratch_archive(tmp_path: Path, monkeypatch):
    """Rebind the module to a fresh WAL DB of the product's shape."""
    db = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    monkeypatch.setattr(archive_db, "_schema_ready", False)
    archive_db.close_connections()
    yield db
    archive_db.close_connections()
    monkeypatch.setattr(archive_db, "_schema_ready", False)


class _RecordingLock:
    """RLock that counts acquisitions made from inside insert_messages."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.acquisitions: list[float] = []
        self.gate = threading.Event()
        self.gate_at = 2

    def acquire(self, *args, **kwargs):
        if any(f.name == "insert_messages" for f in traceback.extract_stack(limit=16)):
            self.acquisitions.append(time.perf_counter())
            if len(self.acquisitions) == self.gate_at:
                self.gate.set()
        return self._lock.acquire(*args, **kwargs)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _rows(n: int = 6) -> list[dict]:
    return [
        {"offset_sec": float(i), "username": f"u{i}", "text": f"t{i}"}
        for i in range(n)
    ]


def test_backfill_takes_the_lock_once_per_chunk(
    scratch_archive: Path, monkeypatch
) -> None:
    """Pre-fix: one outer hold spans every chunk (2 acquisitions: the outer
    ``with _lock`` and the nested write_transaction). Post-fix: each chunk
    acquires the lock on its own, so a writer can get in between them."""
    archive_db.get_conn()
    monkeypatch.setattr(archive_db, "_MESSAGES_COMMIT_CHUNK", 2)
    rec = _RecordingLock()
    monkeypatch.setattr(archive_db, "_lock", rec)

    assert archive_db.insert_messages("twitch", "batch", _rows(6)) == 6
    assert len(rec.acquisitions) == 3, (
        "a 6-row batch with a 2-row chunk must take the lock per chunk, "
        f"not once for the whole batch: {len(rec.acquisitions)} acquisitions"
    )
    assert archive_db.query(
        "SELECT COUNT(*) AS n FROM messages WHERE video_id = 'batch'"
    )[0]["n"] == 6


def test_plain_insert_succeeds_while_a_backfill_is_running(
    scratch_archive: Path, monkeypatch
) -> None:
    """Same contention, different writer: an ordinary execute() insert must
    land while the widened backfill still has chunks left."""
    conn = archive_db.get_conn()
    monkeypatch.setattr(archive_db, "_MESSAGES_COMMIT_CHUNK", 1)
    rec = _RecordingLock()
    monkeypatch.setattr(archive_db, "_lock", rec)
    done = threading.Event()
    batch_tid = [-1]
    outcome: dict = {}

    def slow_batch_rows(sql: str) -> None:
        if (
            sql.lstrip().upper().startswith("INSERT INTO MESSAGES")
            and threading.get_ident() == batch_tid[0]
        ):
            time.sleep(0.25)

    def run_batch() -> None:
        batch_tid[0] = threading.get_ident()
        try:
            archive_db.insert_messages("twitch", "batch", _rows(6))
        finally:
            done.set()

    def run_probe() -> None:
        if not rec.gate.wait(5.0):
            outcome["error"] = "backfill never reached its second chunk"
            return
        outcome["result"] = archive_db.execute(
            "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
            "VALUES (?, ?, ?, ?, ?)",
            ("twitch", "probe", 1.0, "plain", "writer"),
        )
        outcome["before_done"] = not done.is_set()

    conn.set_trace_callback(slow_batch_rows)
    try:
        batch = threading.Thread(target=run_batch, name="batch", daemon=True)
        probe = threading.Thread(target=run_probe, name="probe", daemon=True)
        batch.start()
        probe.start()
        batch.join(10.0)
        probe.join(10.0)
        assert not batch.is_alive() and not probe.is_alive(), "a writer never returned"
        assert "error" not in outcome, outcome.get("error")
        assert outcome["result"].rowcount == 1
        assert outcome["before_done"], "the plain insert only ran after the batch ended"
    finally:
        conn.set_trace_callback(None)

    assert archive_db.query(
        "SELECT COUNT(*) AS n FROM messages WHERE video_id = 'probe'"
    )[0]["n"] == 1
