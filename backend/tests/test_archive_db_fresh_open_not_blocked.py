"""A fresh archive open must never wait on somebody else's reader.

``_init_schema`` checkpoints the -wal on a fresh open so a ``-wal`` left behind
by a killed process gets folded back into the main file. It used to do that
with ``PRAGMA wal_checkpoint(TRUNCATE)``, and TRUNCATE is the one mode that
requires EVERY reader to have drained first.

A live archive always has a reader - the app's own worker thread, a second
VOD.RIP process, or a read-only probe - so the checkpoint spent the whole
busy_timeout (10 s) waiting and then gave up. Measured 2026-10-20 against the
live ``H:\\VOD.RIP-data\\archive.db``::

    PRAGMA wal_checkpoint(TRUNCATE)      10914 ms  (1, 209, 0)

``busy=1`` means the checkpoint did not run at all: eleven seconds of boot
cost, zero frames moved. That is why ``GET /api/channel/outcome-parks`` took
>60 s from the UI and the channels surface rendered "Could not read the
learned channel state" on a healthy backend.

The fix is PASSIVE, which takes whatever no reader is pinning and returns at
once. This test holds a real read transaction open on a second connection and
proves a fresh open still completes promptly - the exact shape that used to
hang. It fails against TRUNCATE with the same 10 s wait it caused in
production.
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from services import archive_db


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    archive_db.close_connections()
    yield db_path
    archive_db.close_connections()


def test_fresh_open_is_not_blocked_by_a_reader_holding_the_wal(scratch_archive):
    # 1. Build a real archive through the module's own open path.
    archive_db.query("SELECT 1")
    archive_db.execute(
        "CREATE TABLE IF NOT EXISTS t_pin (id INTEGER PRIMARY KEY, blob BLOB)"
    )
    archive_db.execute("INSERT INTO t_pin (blob) VALUES (?)", (b"x" * 4096,))

    # 2. A SECOND connection opens a read transaction and stays in it. This is
    #    the live reader that made TRUNCATE park for the whole busy timeout.
    reader = sqlite3.connect(str(scratch_archive), timeout=1.0)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t_pin").fetchone()

    try:
        # 3. Drop every connection the module holds and force a fresh open.
        archive_db.close_connections()

        started = time.perf_counter()
        rows = archive_db.query("SELECT COUNT(*) AS n FROM t_pin")
        elapsed = time.perf_counter() - started

        assert rows[0]["n"] == 1, "the read still has to work"
        # The old TRUNCATE path spent the full 10 s busy_timeout here. 3 s is a
        # generous ceiling that no correct implementation can approach.
        assert elapsed < 3.0, (
            f"fresh open blocked for {elapsed:.1f}s behind a live reader - "
            "the startup checkpoint must be PASSIVE, not TRUNCATE"
        )
    finally:
        reader.rollback()
        reader.close()


def test_a_write_sent_to_query_lands_on_the_write_path_instead_of_wedging_the_db(
    scratch_archive,
):
    """`query()` must never OPEN a transaction it cannot commit.

    MEASURED 2026-11-12 (tmp/lockprobe.py, then a module-scoped test DB): the
    read path uses a per-thread READ connection, and that connection never
    commits. A write routed to `query()` therefore leaves an open write
    transaction behind, and the NEXT honest write waits the whole 10 s
    busy_timeout and raises `database is locked`.

    Observed cost, before the fix: one
    `query("UPDATE archive_jobs SET worker_pid = ?")` (a test arranging a row)
    turned the following `execute("DELETE FROM archive_jobs")` into a 10.56 s
    failure, and every later write in that process failed too - which is how
    three arms of test_asr_stall_supervisor.py reported
    `sqlite3.OperationalError: database is locked` at fixture SETUP while two
    arms with no database at all.

    Asserting the mechanism rather than the symptom: the write must be
    VISIBLE to a second connection immediately (a committed write), and the
    write path must stay usable afterwards (no lock left behind).
    """
    archive_db.query("SELECT 1")
    archive_db.execute(
        "CREATE TABLE IF NOT EXISTS t_route (id INTEGER PRIMARY KEY, v TEXT)"
    )
    archive_db.execute("INSERT INTO t_route (id, v) VALUES (1, 'old')")

    # The exact shape that used to open an uncommittable transaction.
    archive_db.query("UPDATE t_route SET v = ? WHERE id = 1", ("new",))

    # 1. The write took effect through the write path...
    assert archive_db.query("SELECT v FROM t_route WHERE id = 1")[0]["v"] == "new"

    # 2. ...and it is COMMITTED: a second connection sees it without being
    #    told to wait for a transaction to drain. An uncommitted write on the
    #    read connection would still be invisible here (or lock this read out).
    other = sqlite3.connect(str(scratch_archive), timeout=1.0)
    try:
        assert other.execute("SELECT v FROM t_route WHERE id = 1").fetchone()[0] == "new"
    finally:
        other.close()

    # 3. The write path is still usable - the defect's real cost was the NEXT
    #    writer starving for the full busy_timeout.
    started = time.perf_counter()
    archive_db.execute("DELETE FROM t_route")
    elapsed = time.perf_counter() - started
    assert elapsed < 3.0, (
        f"the next write waited {elapsed:.1f}s behind a transaction query() left "
        "open - a write must be routed to the write path, never executed on the "
        "read connection"
    )


def test_a_fresh_db_has_the_heartbeat_pid_column_so_marks_are_observable(
    scratch_archive,
):
    """The stall watchdog's marks must be OBSERVABLE on a fresh database.

    `_progress_marks(pid)` filters `worker_heartbeats` on `pid`, and that
    column used to be created only by `worker_heartbeat()`'s self-heal ALTER -
    so on a database no process had stamped a pid into, the query raised
    `no such column: pid`, `_progress_marks`' `except` read it as "the DB is
    unreachable" and returned None ("no evidence"). A wedged transcribe child
    can never arm the stall watchdog on such a database, which is the same
    unbounded freeze the column's readers exist to prevent.

    MEASURED 2026-11-12 (tmp/marksprobe.py): a fresh DB answered
    `PRAGMA table_info(worker_heartbeats)` = ['tag','at']; `_progress_marks`
    returned None; and the module-scoped DB in test_asr_stall_supervisor.py
    then reported every later arm's setup as `database is locked`.

    Pinned as a SCHEMA contract, so a future refactor of the lazy ALTER cannot
    silently bring the unobservable reading back.
    """
    archive_db.query("SELECT 1")  # force the schema

    cols = [row[1] for row in archive_db.query("PRAGMA table_info(worker_heartbeats)")]
    assert "pid" in cols, (
        "worker_heartbeats.pid must exist on a fresh DB - without it every "
        f"_progress_marks() reads as unobservable; columns were {cols}"
    )

    # The reader that depends on it answers marks instead of None.
    import worker_server as ws

    archive_db.enqueue_job("transcribe-pid-probe", "transcribe", "twitch", "vid1")
    archive_db.update_job("transcribe-pid-probe", status="running", progress=0.1)
    archive_db.query(
        "UPDATE archive_jobs SET worker_pid = ? WHERE id = ?",
        (424242, "transcribe-pid-probe"),
    )
    marks = ws._progress_marks(424242)
    assert marks is not None, (
        "an existing pid-addressed mark set must not read as unobservable"
    )
    assert "transcribe-pid-probe" in marks
