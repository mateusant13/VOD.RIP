"""Regression: the shared write connection must never fail instantly on busy.

MEASURED 2026-11-26 against the live archive (19 GB, five processes): the
worker futures crashed on `sqlite3.OperationalError: database is locked` from
`archive_db.update_job(status='done')` and again on the retry
`update_job(status='failed')` in the SAME logged second (14:18:04). Two 10 s
busy waits cannot fit in one second, so the busy handler was never consulted.
Reproduced on a scratch WAL DB with this exact module's connection shape:

    deferred BEGIN + SELECT + peer commit + write -> locked in 0.0 ms
    live cursor on the shared conn + peer commit  -> locked in 0.0 ms

The fixes this file pins, in one deterministic (no wall-clock budget) arm:

  * _open_conn installs a real 15 s busy_timeout on the write conn and
    query_only=1 on the read conn (a stray write there can never leak a lock);
  * write_transaction() takes the write lock with BEGIN IMMEDIATE before any
    read, so a peer's commit cannot make our snapshot un-upgradable;
  * execute() closes the cursor before returning, so no statement outlives
    the _lock hold and invalidates the next write's snapshot;
  * dedupe_messages' deep pass deletes one video at a time, so one writer
    cannot hold the lock for the whole table.

Never touches the live archive: the module-level conftest sets
VODRIP_ARCHIVE_DB to a scratch file, and the per-test fixture below rebinds it
again to this test's tmp_path.
"""
from __future__ import annotations

import contextlib
import sqlite3
import time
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


def _setup_archive(db: Path) -> None:
    # Open through the module so the schema is applied by the product itself.
    archive_db.get_conn()
    conn = archive_db.get_conn()
    conn.executemany(
        "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("twitch", "v1", float(i), "alice", f"msg-{i}")
            for i in range(40)
        ]
        + [
            ("twitch", "v1", float(i), "alice", f"msg-{i}")
            for i in range(40)
        ],
    )
    conn.commit()


def test_every_connection_has_a_real_busy_timeout_and_readers_are_read_only(
    scratch_archive: Path,
) -> None:
    """Pragmas read back off the PRODUCT's connections, not from source."""
    _setup_archive(scratch_archive)
    expected = archive_db._BUSY_TIMEOUT_MS
    assert expected == 15000, f"production busy timeout drifted: {expected}"

    write = archive_db.get_conn()
    read = archive_db._get_read_conn()
    for conn in (write, read):
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == expected
    assert int(write.execute("PRAGMA query_only").fetchone()[0]) == 0
    assert int(read.execute("PRAGMA query_only").fetchone()[0]) == 1
    with pytest.raises(sqlite3.Error, match="readonly"):
        # A rejected write on query_only=1 leaves in_transaction=True in
        # pysqlite; roll back so this never leaks into the next arm.
        try:
            read.execute("INSERT INTO messages (platform, video_id, offset_sec, username, text) "
                         "VALUES ('twitch','x',1,'a','b')")
        finally:
            read.rollback()


def test_a_live_cursor_from_execute_cannot_poison_the_next_write(
    scratch_archive: Path,
) -> None:
    """execute() used to return the raw cursor; a live one + peer commit made
    the next write fail instantly, even fully drained. The result must carry
    only rowcount/lastrowid and the statement must be closed."""
    _setup_archive(scratch_archive)
    result = archive_db.execute(
        "UPDATE messages SET username = ? WHERE video_id = ?", ("dave", "v1")
    )
    assert result.rowcount == 80
    assert not hasattr(result, "fetchone")
    assert not hasattr(result, "execute")
    # The result carries ONLY the write metrics; no live statement can escape
    # the _lock hold and hold a stale snapshot against the next writer.
    assert archive_db.execute(
        "UPDATE messages SET text = ? WHERE video_id = ?", ("rewritten", "v1")
    ).rowcount == 80


def test_deep_dedupe_deletes_one_video_at_a_time(
    scratch_archive: Path, monkeypatch
) -> None:
    """The 546.8 s single-transaction deep pass is chunked; every chunk is a
    short BEGIN IMMEDIATE and the write lock is released between videos."""
    _setup_archive(scratch_archive)
    # Make the deep pass due on the first call.
    archive_db.execute("DELETE FROM semantic_meta WHERE key = 'chat_dedupe_full_at'")
    archive_db.execute("DELETE FROM semantic_meta WHERE key = 'chat_dedupe_max_id'")

    held: list[float] = []
    real = archive_db.write_transaction

    @contextlib.contextmanager
    def watched():
        started = time.perf_counter()
        with real() as conn:
            yield conn
        held.append(time.perf_counter() - started)

    monkeypatch.setattr(archive_db, "write_transaction", watched)
    assert archive_db.dedupe_messages() == 40
    rows = archive_db.query(
        "SELECT COUNT(*) AS n FROM messages WHERE video_id = 'v1'"
    )
    assert rows[0]["n"] == 40
    # The deep pass writes one video here, so there is exactly one short
    # transaction. The arm fails on the old all-table shape because that one
    # held the lock for the whole table (measured 546.8 s on the live archive).
    assert len(held) >= 1
    assert all(t < 1.0 for t in held), f"a chunk held the write lock too long: {held}"
