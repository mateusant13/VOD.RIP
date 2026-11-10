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


def test_a_terminated_child_is_not_a_crash():
    """rc=15 / 0x40010004 is somebody ENDING the process, not a fault.

    MEASURED 2026-11-09 in `backend/logs/worker.log`: `rc=15` at 19:43:21 was
    logged as `crash #1/3` and `rc=1073807364` (`0x40010004`,
    DBG_TERMINATE_PROCESS) at 16:25:14 as `crash #3/3`. Three of those give up
    the only queue consumer for 15 min on a worker that never failed — the same
    class the `database is locked` branch closed. Exit code 1 (a real fault)
    must still count.
    """
    from worker_server import _child_exit_was_a_termination

    for rc in (15, -15, 0x40010004, 1073807364):
        assert _child_exit_was_a_termination(rc) is True, rc
    for rc in (0, 1, 2, 3221225477):        # 0xC0000005: access violation
        assert _child_exit_was_a_termination(rc) is False, rc


def test_the_termination_branch_runs_before_the_crash_counter():
    """Wiring, not intent: the branch must `continue` BEFORE `crashes += 1`.

    The counter is a local in `main()`, so its movement is only observable in
    the source order: a predicate called AFTER the increment would leave the
    strike spent and the log sentence false.
    """
    import inspect

    from worker_server import main

    src = inspect.getsource(main)
    branch_at = src.index("_child_exit_was_a_termination(rc)")
    increment_at = src.index("crashes += 1")
    assert branch_at < increment_at, "the termination branch sits after the crash counter"
    assert "continue" in src[branch_at:increment_at], (
        "the termination branch falls through into the crash counter"
    )
    assert src.count("crashes += 1") == 1, "a second crash counter site appeared"
