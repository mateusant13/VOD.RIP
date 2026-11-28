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


def test_the_child_env_pins_the_blas_arenas_even_when_the_db_path_is_known(monkeypatch):
    """The arena reservation is paid whether or not the path shortcut returns.

    Measured 2026-11-10 (watcher dm-ce527bc2007c160bbb84 / dm-dfbed8775a2c01ff4361):
    the transcribe child held 5.51 GB of private commit against 0.03 GB of
    resident memory, 183.7x its working set, and the lever named by the DMs is
    the launch-time thread pin. The path shortcut below used to be the FIRST
    statement and returned early, so an env built with VODRIP_ARCHIVE_DB already
    set carried no pin at all - the branch this arm takes.
    """
    from worker_server import _BLAS_THREADS, _BLAS_THREAD_VARS, _child_env

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", r"H:\VOD.RIP-data\archive.db")
    for var in _BLAS_THREAD_VARS:
        monkeypatch.delenv(var, raising=False)

    env = _child_env()

    missing = [v for v in _BLAS_THREAD_VARS if env.get(v) != _BLAS_THREADS]
    assert not missing, f"unpinned BLAS vars on the early-return branch: {missing}"


def test_an_inherited_ceiling_never_wins_over_the_child_pin(monkeypatch):
    """ASSIGNED, not `setdefault` - an inherited value must not survive.

    This arm used to assert the opposite ("a caller that already chose a ceiling
    keeps it; setdefault, not assign") and it was red on every frozen tree from
    2026-11-26 on, because `_child_env` deliberately overrides all five vars with
    `_BLAS_THREADS`: the arena is sized from the thread count at import, and the
    SAME 20-core box measured the child at 5.51 GB of pagefile-backed private
    commit against 0.03 GB resident when the inherited sizing won (dm-ce527bc2).
    Reading the old arm's own values shows why it rotted silently: it set the
    first var to "2", equal to `_BLAS_THREADS`, so only the second could ever bite.
    """
    from worker_server import _BLAS_THREADS, _BLAS_THREAD_VARS, _child_env

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", r"H:\VOD.RIP-data\archive.db")
    monkeypatch.setenv(_BLAS_THREAD_VARS[0], _BLAS_THREADS)   # inherited value that agrees
    monkeypatch.setenv(_BLAS_THREAD_VARS[1], "1")             # inherited value that must lose

    env = _child_env()

    inherited = env[_BLAS_THREAD_VARS[1]]
    assert inherited == _BLAS_THREADS, (
        "an inherited OMP ceiling survived the child pin: "
        f"{_BLAS_THREAD_VARS[1]}={inherited!r}, expected {_BLAS_THREADS!r}"
    )
    wrong = [v for v in _BLAS_THREAD_VARS if env.get(v) != _BLAS_THREADS]
    assert not wrong, f"child BLAS vars not pinned to {_BLAS_THREADS}: {wrong}"
