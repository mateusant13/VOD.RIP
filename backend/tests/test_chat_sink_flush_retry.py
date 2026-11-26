"""A transient SQLite write-lock must not destroy live chat.

MEASURED 2026-11-26, ``backend/logs/background.log``:

    16:46:40,978 WARNING services.chat_sinks.base:
        chat sink irc-twitch-twitch-live- flush failed (20 rows dropped):
        database is locked

``flush()`` drained ``self._rows`` and dropped them on ANY exception. The
same day's archive was busy, so three flushes in 40 s each cost 20 live
messages. ``archive_db.insert_messages`` is documented idempotent against
replay, so requeueing and retrying is safe.

Both arms drive REAL sqlite on a scratch file — the sink's own callback is
never mocked, only its target DB. ``services.chat_sinks.base`` is imported
as shipped, including its module self-check.

Run from backend/: python -m pytest tests/test_chat_sink_flush_retry.py
"""
import logging
import sqlite3
import sys
import threading
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.chat_sinks.base import ChatSink  # noqa: E402

_SCHEMA = """
CREATE TABLE messages (
    offset_sec REAL,
    username TEXT,
    text TEXT
)
"""


def _db(tmp_path, *, schema: bool = True) -> Path:
    path = tmp_path / "scratch.sqlite"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        if schema:
            conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return path


def _insert(path: Path, rows, *, timeout: float = 0.05) -> int:
    conn = sqlite3.connect(str(path), timeout=timeout)
    try:
        conn.executemany(
            "INSERT INTO messages (offset_sec, username, text) VALUES (?, ?, ?)",
            [(r["offset_sec"], r["username"], r["text"]) for r in rows],
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def _count(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    finally:
        conn.close()


def _hold_write_lock(path: Path, hold_s: float, acquired: threading.Event,
                     release: threading.Event) -> None:
    """Hold BEGIN IMMEDIATE (write lock) until released — a real busy writer."""
    conn = sqlite3.connect(str(path), timeout=0.05)
    try:
        conn.execute("BEGIN IMMEDIATE")
        acquired.set()
        release.wait(hold_s + 5.0)
    finally:
        conn.rollback()
        conn.close()


def test_locked_db_retries_and_lands_the_row(tmp_path):
    """arm (a): the second writer's lock lasts ~1 s, the sink rides it out."""
    path = _db(tmp_path)
    acquired = threading.Event()
    release = threading.Event()
    holder = threading.Thread(
        target=_hold_write_lock, args=(path, 1.0, acquired, release), daemon=True)
    holder.start()
    assert acquired.wait(5.0), "lock holder never acquired BEGIN IMMEDIATE"

    attempts = []
    errors = []

    def callback(rows):
        attempts.append(len(rows))
        try:
            return _insert(path, rows)
        except sqlite3.OperationalError as exc:
            errors.append(str(exc))
            raise

    sink = ChatSink(video_id="__retry_arm__", channel="x",
                    flush_interval=999.0, flush_max=100, flush_cb=callback)
    sink.add_row({"offset_sec": 1.0, "username": "u", "text": "hello"})

    # Release the lock a little after the first attempt has already failed, so
    # the retry loop (not luck) is what makes the row land.
    timer = threading.Timer(1.0, release.set)
    timer.start()
    try:
        n = sink.flush()
    finally:
        release.set()
        timer.cancel()
        holder.join(5.0)

    assert n == 1, f"accepted count must be the callback's (got {n})"
    assert len(attempts) >= 2, f"expected a retry, got {attempts}"
    assert errors and "locked" in errors[0].lower(), errors
    assert _count(path) == 1, "the row must land in the real DB"
    assert sink._rows == [], "buffer must be empty after a successful retry"
    assert sink.rows_flushed == 1, "requeued rows must not be counted twice"


def test_failed_rows_stay_buffered_and_cap_drops_the_oldest(tmp_path, caplog):
    """arm (b): a permanent failure must not lose rows silently or grow forever."""
    path = _db(tmp_path, schema=False)  # real sqlite, real "no such table"

    def callback(rows):
        return _insert(path, rows)  # raises OperationalError: no such table

    sink = ChatSink(video_id="__cap_arm__", channel="x", flush_interval=999.0,
                    flush_max=1000, flush_cb=callback, buffer_cap=50)

    with caplog.at_level(logging.WARNING, logger="services.chat_sinks.base"):
        for i in range(120):
            sink.add_row({"offset_sec": float(i), "username": "u", "text": f"m{i}"})
        assert sink.flush(retries=0) == 0
        assert sink.rows_flushed == 0

    # Not lost by the failed flush: all 120 are still buffered (cap 50 > 0 rows
    # were dropped only once the buffer passed the cap).
    assert [r["text"] for r in sink._rows][-1] == "m119"
    assert len(sink._rows) == 50, f"cap must bound the buffer, got {len(sink._rows)}"
    assert sink._rows[0]["text"] == "m70", "the OLDEST rows are the ones dropped"
    assert sink._rows_dropped == 70, sink._rows_dropped

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "the cap drop must be logged"
    assert any("buffer cap" in r.getMessage() and "dropped" in r.getMessage()
               for r in warnings), [r.getMessage() for r in warnings]


def test_stop_path_requeues_then_the_final_flush_lands_it(tmp_path):
    """A flusher that sees stop() set must requeue at once, and stop()'s own
    final flush (force=True, 2 attempts) must still land the rows."""
    path = _db(tmp_path)
    acquired = threading.Event()
    release = threading.Event()
    holder = threading.Thread(
        target=_hold_write_lock, args=(path, 1.0, acquired, release), daemon=True)
    holder.start()
    assert acquired.wait(5.0)

    def callback(rows):
        return _insert(path, rows)

    sink = ChatSink(video_id="__stop_arm__", channel="x",
                    flush_interval=999.0, flush_max=1000, flush_cb=callback)
    sink.add_row({"offset_sec": 1.0, "username": "u", "text": "stop"})
    sink._stop_evt.set()
    try:
        started = time.monotonic()
        assert sink.flush() == 0
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 0.2, f"stop path slept {elapsed:.2f}s on a locked DB"
    assert len(sink._rows) == 1, "stop-path failure must requeue, not drop"
    assert sink.rows_flushed == 0

    # stop()'s final flush overrides the stop check and retries for real.
    try:
        assert sink.flush(force=True) == 1
    finally:
        holder.join(5.0)
    assert _count(path) == 1 and sink._rows == [] and sink.rows_flushed == 1
