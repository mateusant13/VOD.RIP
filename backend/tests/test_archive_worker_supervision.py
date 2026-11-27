"""The archive worker's supervision contract, pinned at its chokepoints.

Three measured defects, one story (2026-11-09):

* The detached supervisor was adopted into the app's kill-on-close job object
  (`hidden_spawn.Popen` without `detach=True`), so a dev reload killed the
  supervisor and its archive_transcribe child mid-job. Measured on this box:
  `IsProcessInJob` answered True for supervisor pid 18732 and child 53004 while
  the app held no other job, and every reload in tmp/devall-detached.log was
  followed by "released 1 'running' row(s) whose owning process is gone".
* The app's watchdog read a stale heartbeat as "the detached worker exited"
  and started a SECOND, in-process consumer while the supervisor was alive and
  polling (12:56:50Z, supervisor pid 48556). The next reload killed that
  in-process consumer mid-job and orphaned transcribe-twitch-2913537299.
* A row whose owner had died stayed 'running' because nothing settled it: the
  release lived only inside a consumer's claim loop, and the cap is what stops
  that claim, so with no consumer alive the row was immortal (12:48Z-12:57Z:
  transcribe-kick-5a2327ef, progress 0.1015, psutil census: no process). The
  boot caller now settles provably-dead owners before it decides which
  consumer to start.

The release test below is the one that must FAIL on the pre-fix tree.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="archive-worker-supervision-")) / "archive.db")

import pytest  # noqa: E402

from services import archive_db, hidden_spawn  # noqa: E402  (env must be set first)
from services.hidden_spawn import no_window_kwargs


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="archive-worker-supervision-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False


def _stamp(seconds_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat(
        timespec="seconds"
    )


def _row(job_id: str) -> dict:
    return archive_db.query("SELECT * FROM archive_jobs WHERE id = ?", (job_id,))[0]


def _running_row(job_id: str, *, worker_pid: int, seconds_ago: int) -> None:
    """The exact shape a dead worker leaves: running + an old stamp."""
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "v-" + job_id)
    archive_db.execute(
        "UPDATE archive_jobs SET status='running', progress=0.42, worker_pid=?, "
        "heartbeat=?, work_heartbeat=? WHERE id=?",
        (worker_pid, _stamp(seconds_ago), _stamp(seconds_ago), job_id),
    )


def _forget_snapshot() -> None:
    """worker_heartbeat_owner is snapshot-cached for 2 s; tests must not inherit."""
    with archive_db._snapshot_lock:
        archive_db._snapshot.clear()


# --- the spawn: a supervisor must not be a child of the app's job -----------


def test_the_supervisor_is_spawned_detached_from_the_app_job(monkeypatch):
    """detach=True is what keeps a reload from killing the worker mid-job.

    Without it `hidden_spawn.Popen` adopts the launcher into this process's
    kill-on-close job, and Windows gives the launcher's children the same
    membership — the supervisor and its transcribe child die with the app.
    """
    import app

    captured: dict = {}

    class _FakeProc:
        pid = 4242

    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.delenv("VODRIP_NO_DAEMONS", raising=False)  # conftest guards daemons
    monkeypatch.setattr(app.hidden_spawn, "mutex_exists", lambda name: False)
    monkeypatch.setattr(app.hidden_spawn, "Popen", fake_popen)

    assert app._spawn_detached_worker() == 4242
    assert captured["kwargs"].get("detach") is True, (
        "the worker supervisor must not be adopted into the app's kill-on-close "
        "job; measured: a reload killed it mid-transcription"
    )


def test_a_live_supervisor_is_read_from_its_mutex(monkeypatch):
    import app

    monkeypatch.setattr(
        app.hidden_spawn,
        "mutex_exists",
        lambda name: name == hidden_spawn.WORKER_SERVER_MUTEX,
    )
    assert app._detached_supervisor_alive() is True

    monkeypatch.setattr(app.hidden_spawn, "mutex_exists", lambda name: False)
    assert app._detached_supervisor_alive() is False


def test_the_boot_route_never_doubles_the_consumer():
    """A live supervisor's mutex must beat "the spawn returned None"."""
    import app

    assert app._worker_boot_route(spawned_pid=None, supervisor_alive=True) == "detached"
    assert app._worker_boot_route(spawned_pid=1234, supervisor_alive=False) == "detached"
    assert app._worker_boot_route(spawned_pid=None, supervisor_alive=False) == "inprocess"


def test_no_daemons_skips_the_inprocess_consumer(monkeypatch):
    """`VODRIP_NO_DAEMONS=1` must not leave a consumer inside the API process.

    MEASURED 2026-11-24 on a stack started with the flag: the detached spawn
    honoured it and returned None, the route fell through to 'inprocess', and
    the "daemon-free" API ran three transcribe/download threads plus two
    ffmpeg children — 8.9 % of one core and 10.3 MB written in 45 idle
    seconds. The flag now answers 'skipped' before any queue probe.
    """
    import app

    assert (
        app._worker_boot_route(
            spawned_pid=None, supervisor_alive=False, daemons_disabled=True
        )
        == "skipped"
    ), "the flag alone must decide the route, no supervisor required"
    assert (
        app._worker_boot_route(
            spawned_pid=1234, supervisor_alive=True, daemons_disabled=True
        )
        == "skipped"
    ), "a daemon-free stack owns no consumer even when a mutex looks alive"

    import inspect

    src = inspect.getsource(app._app_lifespan)
    boot = src[src.index("def _boot_archive_worker"):]
    assert 'VODRIP_NO_DAEMONS") == "1"' in boot.split("spawned_pid = _spawn_detached_worker")[0], (
        "the skip must run before the queue probe/spawn, not after it"
    )


def test_the_watchdog_consults_the_mutex_before_taking_over():
    """The handover decision must not rest on a 45 s heartbeat alone.

    The pre-fix loop only asked `worker_live(45)`, so a supervisor that was
    still sampling VRAM (first stamp lands ~60 s after boot) read as gone and
    a second consumer started inside the app.
    """
    import inspect

    import app

    src = inspect.getsource(app._app_lifespan)
    loop = src[src.index("def _watch_detached_worker"):]
    loop = loop[: loop.index("if getattr(sys, \"frozen\"")]
    assert "_detached_supervisor_alive()" in loop, (
        "the watchdog must treat the worker mutex as liveness, not a heartbeat"
    )
    assert loop.index("_detached_supervisor_alive()") < loop.index(
        "archive_db.worker_live(age_s=45)"
    ), "the mutex check must come first"


# --- the release: only a provably dead owner is settled ---------------------


def test_a_live_pid_is_left_to_the_cap_window():
    """A live recorded pid is NOT settled here, on purpose.

    Windows recycles pids, so "alive" is not proof of an owner — but a row
    whose stamp is still inside the cap's 45 min window is exactly what
    `test_stale_transcribe_reclaim_cap_gate` pins as LIVE work (a slow decode
    chunk may legitimately go up to the 1350 s job-liveness bound without a
    stamp). The sweep therefore settles only the fact it can prove, and the
    stale window reclaims the recycled-pid case at the next claim. Measured
    2026-11-09 12:56Z: the recycled-pid row was skipped and the SAME sweep
    settled it 65 s later, inside the window, without any extra rule.
    """
    _forget_snapshot()
    _running_row("recycled-pid", worker_pid=os.getpid(), seconds_ago=2 * 24 * 3600)

    archive_db.requeue_dead_owner_jobs()

    assert _row("recycled-pid")["status"] == "running", (
        "an alive pid inside the stale window must not be settled early: the "
        "cap counts it as live work"
    )


def test_a_dead_pid_is_settled_and_becomes_reclaimable():
    """The fact the sweep can prove: the recorded pid is gone.

    The boot caller runs this before it decides which consumer to start, so
    the row is reclaimable on the NEXT START even when no claim ever happens
    (the cap is what stops the claim that used to do the reclaiming).
    """
    _forget_snapshot()
    import subprocess as sp
    import sys

    done = sp.Popen([sys.executable, "-c", "pass"], **no_window_kwargs())
    done.wait(timeout=30)
    _running_row("dead-pid", worker_pid=done.pid, seconds_ago=2 * 24 * 3600)

    settled = archive_db.requeue_dead_owner_jobs()

    row = _row("dead-pid")
    assert settled >= 1, "a dead owner must be settled"
    assert row["status"] == "queued", dict(row)
    assert row["worker_pid"] is None, "a released row must not keep a stale pid"
    assert "owning process is gone" in (row["error"] or "")


def test_a_live_consumer_keeps_its_running_row():
    """The control: a fresh 'transcribe' heartbeat names a real owner."""
    _forget_snapshot()
    _running_row("live-consumer", worker_pid=os.getpid(), seconds_ago=2 * 24 * 3600)
    archive_db.worker_heartbeat("transcribe", pid=os.getpid())
    _forget_snapshot()

    archive_db.requeue_dead_owner_jobs()

    assert _row("live-consumer")["status"] == "running", (
        "stealing a row from a live consumer would transcribe the VOD twice"
    )


def test_a_row_inside_the_silence_window_is_left_alone():
    """No consumer + a recent stamp is a worker that just claimed the row."""
    _forget_snapshot()
    _running_row("fresh-claim", worker_pid=os.getpid(), seconds_ago=30)

    archive_db.requeue_dead_owner_jobs()

    row = _row("fresh-claim")
    assert row["status"] == "running", "a claim younger than the lease is live work"
    assert float(row["progress"] or 0) == pytest.approx(0.42)
