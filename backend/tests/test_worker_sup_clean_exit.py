"""A clean child exit must not end the supervisor while rows are open.

The failure this pins (measured 2026-10-23): the one-pass transcribe child
exited rc=0 saying "queue drained" while 643 rows sat 'queued'. Nothing was
claimable - the transcribe cap was held - so the child was right about what it
saw, but the supervisor read rc=0 as "empty" and stopped being the process that
could reclaim the stale 'running' row holding the cap. Queue frozen for 8 h,
/api/health answering queue_pending=true with worker_alive=false.

The negative arms matter as much as the positive one: a predicate that treats a
'queued' row as open but a 'running' row as not would reintroduce exactly the
deadlock, because the stale 'running' row IS the reclaimable work.
"""
import pytest

from services import archive_db
from worker_server import _queue_has_open_rows, _should_stop_after_clean_exit


def test_open_rows_keep_the_supervisor_polling(monkeypatch):
    monkeypatch.setattr(archive_db, "query", lambda sql, params=(): [{"one": 1}])
    assert _queue_has_open_rows() is True
    assert _should_stop_after_clean_exit() is False


def test_an_empty_queue_stops_the_supervisor(monkeypatch):
    monkeypatch.setattr(archive_db, "query", lambda sql, params=(): [])
    assert _queue_has_open_rows() is False
    assert _should_stop_after_clean_exit() is True


def test_an_unreadable_queue_keeps_polling(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(archive_db, "query", boom)
    assert _queue_has_open_rows() is True, "a read failure must never idle the queue out"


def test_the_predicate_asks_for_queued_AND_running(monkeypatch):
    seen = {}

    def capture(sql, params=()):
        seen["sql"] = " ".join(sql.split())
        return []

    monkeypatch.setattr(archive_db, "query", capture)
    _queue_has_open_rows()
    sql = seen["sql"]
    assert "'queued'" in sql and "'running'" in sql, sql
    # A stale 'running' transcribe row is the thing that holds the cap and the
    # thing a live child reclaims - it must keep the supervisor alive.
    assert "kind IN ('transcribe','events','chat')" in sql, sql
