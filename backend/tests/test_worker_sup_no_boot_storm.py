"""A supervisor must not boot a child to be told someone else is draining.

Measured 2026-11-07 on this box: `backend/worker_server.py` spawned
`python -m services.archive_transcribe --once` every 30 s (43 boots/hour, 3 055
logged since 2026-10-13, median gap 32 s). Every one of those boots imported
the whole ASR graph (~1.7 s of interpreter + module work, plus the yt-dlp
guard's remote-challenge setup) and exited rc=0 "archive worker already
running", because the app's in-process worker held the 'transcribe' heartbeat.
The watcher's relief actuator named that tree the top producer of an
interactive stutter (io 16 MB/s over 2 processes, disk 71 ms/op).

The guard is: before EVERY spawn, ask the same predicate the startup guard and
the child's own belt ask (`worker_live(45)`). While another consumer owns the
queue, wait instead of booting, and back off so a redundant supervisor costs a
few sqlite reads per 20 minutes rather than 20 boots.

This is behaviour-equivalent to the old code in the ONE case that matters:
with a live heartbeat the child refused to claim either way, so nothing
drained before and nothing drains now. What is removed is the boot.
"""
from services import archive_db
from worker_server import (
    CONSUMER_LIVE_AGE_S,
    CONSUMER_WAIT_MAX_S,
    EMPTY_PASS_PAUSE_S,
    IDLE_BACKOFF_MAX_S,
    _live_consumer_present,
)


def test_a_live_heartbeat_reads_as_a_live_consumer(monkeypatch):
    seen = {}

    def capture(age_s=30, tag="transcribe"):
        seen["age_s"] = age_s
        seen["tag"] = tag
        return True

    monkeypatch.setattr(archive_db, "worker_live", capture)
    assert _live_consumer_present() is True
    assert seen["age_s"] == CONSUMER_LIVE_AGE_S
    assert seen["tag"] == "transcribe"


def test_no_heartbeat_reads_as_no_consumer(monkeypatch):
    monkeypatch.setattr(archive_db, "worker_live", lambda age_s=30, tag="transcribe": False)
    assert _live_consumer_present() is False


def test_a_broken_db_never_parks_the_supervisor(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(archive_db, "worker_live", boom)
    # False, not True: an unreadable heartbeat must fall through to the spawn
    # (the child re-checks and exits rc=0 if a consumer really is live), never
    # hold the supervisor idle on a database it cannot read.
    assert _live_consumer_present() is False


def test_the_wait_backs_off_and_stops_at_the_ceiling():
    wait = EMPTY_PASS_PAUSE_S
    waits = []
    for _ in range(12):
        waits.append(wait)
        wait = min(CONSUMER_WAIT_MAX_S, wait * 2)
    assert waits == sorted(waits), waits
    # 30 s -> 60 -> 120 -> 240 -> 480 -> 600: five growth steps, then a floor
    # of 10 minutes between checks (6 sqlite reads/hour instead of 120 boots).
    assert waits[:6] == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0], waits
    assert waits[-1] == CONSUMER_WAIT_MAX_S, waits


def test_the_spawn_loop_consults_the_guard():
    """The guard is in the loop, not only at startup (the defect)."""
    import inspect

    import worker_server

    src = inspect.getsource(worker_server.main)
    loop = src[src.index("while True:") :]
    guard_at = loop.index("_live_consumer_present()")
    spawn_at = loop.index("spawn: {' '.join(cmd)}")
    assert guard_at < spawn_at, "the consumer check must precede the spawn"
    assert "continue" in loop[guard_at:spawn_at], "a live consumer must skip the spawn"


def _drive_main(
    monkeypatch, consumer_live, max_spawns, max_waits, log_path, finished=0, open_rows=True
):
    """Run the REAL spawn loop with a fake child and a scripted heartbeat.

    `finished` stands in for `_finished_job_count()`: a constant means "the
    queue is standing still", a callable means "the queue is (or is not)
    advancing".

    Unwinds `main()` with KeyboardInterrupt once `max_spawns` boots or
    `max_waits` waits have happened, so a regression cannot hang the suite.
    """
    import worker_server

    state = {"spawns": 0, "slept": []}

    def stop():
        raise KeyboardInterrupt

    class _FakeProc:
        pid = 1
        returncode = 0
        stdout = None

        def wait(self, timeout=None):
            if state["spawns"] >= max_spawns:
                stop()
            return 0

        def poll(self):
            return 0

        def terminate(self):
            return None

        def kill(self):
            return None

    def fake_sleep(seconds):
        state["slept"].append(seconds)
        if len(state["slept"]) >= max_waits:
            stop()

    def fake_popen(cmd, **kwargs):
        state["spawns"] += 1
        return _FakeProc()

    monkeypatch.setattr(worker_server, "_singleton_mutex_held", lambda: False)
    monkeypatch.setattr(worker_server, "_live_consumer_present", lambda: consumer_live)
    monkeypatch.setattr(worker_server, "_takeover_requested", lambda: False)
    monkeypatch.setattr(worker_server, "_await_pressure_clear", lambda *a, **k: None)
    monkeypatch.setattr(worker_server, "_queue_has_open_rows", lambda: open_rows)
    monkeypatch.setattr(
        worker_server,
        "_finished_job_count",
        finished if callable(finished) else (lambda: finished),
    )
    monkeypatch.setattr(worker_server, "_should_stop_after_clean_exit", lambda: False)
    monkeypatch.setattr(worker_server, "_pump", lambda *a, **k: None)
    monkeypatch.setattr(worker_server, "_resource_watchdog", lambda *a, **k: None)
    monkeypatch.setattr(worker_server, "_stall_watchdog", lambda *a, **k: None)
    monkeypatch.setattr(worker_server, "_job_liveness_reaper", lambda *a, **k: None)
    monkeypatch.setattr(worker_server, "open_rotating", lambda path: open(log_path, "a", encoding="utf-8"))
    monkeypatch.setattr(worker_server, "LOG_DIR", log_path.parent)
    monkeypatch.setattr(worker_server.hidden_spawn, "Popen", fake_popen)
    monkeypatch.setattr(worker_server, "_sleep", fake_sleep)
    monkeypatch.setattr(worker_server, "_empty_pass_pause", fake_sleep)
    try:
        worker_server.main()
    except KeyboardInterrupt:
        pass
    return state


def test_a_live_consumer_stops_the_boots(monkeypatch, tmp_path):
    """The defect at the loop: six re-checks must cost ZERO interpreter boots."""
    state = _drive_main(
        monkeypatch, consumer_live=True, max_spawns=6, max_waits=6, log_path=tmp_path / "w.log"
    )
    assert state["spawns"] == 0, f"{state['spawns']} boot(s) while another consumer owned the queue"
    # 30 -> 60 -> 120 -> 240 -> 480 -> 600: six re-checks cost ~21 min of wall
    # time and ONE sqlite read each, never a 1.7 s interpreter boot.
    assert state["slept"] == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0], state["slept"]


def test_the_boots_resume_when_the_consumer_goes_away(monkeypatch, tmp_path):
    """A stale heartbeat must return the supervisor to spawning, not park it."""
    state = _drive_main(
        monkeypatch, consumer_live=False, max_spawns=3, max_waits=99, log_path=tmp_path / "w.log"
    )
    assert state["spawns"] == 3, state["spawns"]
    # Each rc=0 pass with open rows waits the IDLE pause before the next
    # spawn, and that pause GROWS: 30 s then 60 s. A queue that stands still
    # must not cost an interpreter boot every 30 s (the measured 120 boots/h).
    assert state["slept"] == [EMPTY_PASS_PAUSE_S, 2 * EMPTY_PASS_PAUSE_S], state["slept"]


def test_a_pass_that_finishes_a_row_resets_the_idle_backoff(monkeypatch, tmp_path):
    """Progress snaps the wait back to the floor — the queue is moving again."""
    # before/after pairs per pass: four passes stand still, then one finishes
    # a row (0 -> 1), then the next one advances again (1 -> 2).
    counts = iter([0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1])

    def finished():
        return next(counts, 2)

    state = _drive_main(
        monkeypatch,
        consumer_live=False,
        max_spawns=6,
        max_waits=99,
        log_path=tmp_path / "w.log",
        finished=finished,
    )
    # Standing still: 30, 60, 120, 240. Then a row finishes -> back to 30, and
    # the next pass finishes another -> another 30.
    assert state["slept"] == [30.0, 60.0, 120.0, 240.0, 30.0], state["slept"]


def test_the_idle_wait_never_passes_its_declared_ceiling(monkeypatch, tmp_path):
    state = _drive_main(
        monkeypatch, consumer_live=False, max_spawns=12, max_waits=99, log_path=tmp_path / "w.log"
    )
    assert max(state["slept"]) == IDLE_BACKOFF_MAX_S, state["slept"]
    assert state["slept"][:7] == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0, 300.0], state["slept"]


def test_an_empty_queue_ends_the_supervisor_without_a_boot(monkeypatch, tmp_path):
    """A boot is the expensive way to ask "is anything claimable?"."""
    state = _drive_main(
        monkeypatch,
        consumer_live=False,
        max_spawns=6,
        max_waits=6,
        log_path=tmp_path / "w.log",
        open_rows=False,
    )
    assert state["spawns"] == 0, "an empty queue must not cost an interpreter boot"
    assert state["slept"] == [], state["slept"]


def test_the_daemon_does_not_boot_a_supervisor_that_would_exit(monkeypatch):
    """A live supervisor's mutex is readable without paying a boot for it.

    Measured 2026-11-08: 61 "another worker supervisor already owns the mutex —
    exiting" lines in one hour while one supervisor was alive the whole time —
    each line a full Python start-up plus an ASR import, on a 60 s tick.
    """
    import background_server as bs
    from services import archive_db, hidden_spawn

    booted = []
    monkeypatch.setattr(archive_db, "has_pending_jobs", lambda: True)
    monkeypatch.setattr(archive_db, "worker_live", lambda *a, **k: False)
    monkeypatch.setattr(
        hidden_spawn, "mutex_exists", lambda name: name == hidden_spawn.WORKER_SERVER_MUTEX
    )
    monkeypatch.setattr(hidden_spawn, "Popen", lambda *a, **k: booted.append(a))
    bs._maybe_spawn_worker()
    assert booted == [], "a live supervisor's mutex must stop the boot, not just be ignored"


def test_the_daemon_still_boots_when_no_supervisor_is_up(monkeypatch):
    import background_server as bs
    from services import archive_db, hidden_spawn

    booted = []
    monkeypatch.setattr(archive_db, "has_pending_jobs", lambda: True)
    monkeypatch.setattr(archive_db, "worker_live", lambda *a, **k: False)
    monkeypatch.setattr(hidden_spawn, "mutex_exists", lambda name: False)
    monkeypatch.setattr(hidden_spawn, "Popen", lambda *a, **k: booted.append(a))
    bs._maybe_spawn_worker()
    assert len(booted) == 1, booted


def test_the_background_mutex_name_matches_the_app_probe():
    """The daemon's ctypes literal and the app's probe must name one object.

    background_server cannot import `services` at module scope without paying
    the tree it is guarding against, so the name is duplicated; this keeps the
    two copies honest (a mismatch would let every app boot spawn a daemon that
    the probe no longer recognises).
    """
    import background_server as bs
    from services import hidden_spawn

    assert bs.MUTEX_NAME == hidden_spawn.BACKGROUND_SERVER_MUTEX


def test_a_killed_childs_scratch_is_reclaimed(monkeypatch, tmp_path):
    """A hard kill skips the child's `finally`, so the parent sweeps by owner pid.

    Measured 2026-11-07: 5 152.9 MB of orphaned job scratch on G:
    (3 104.7 MB shards + 2 048.2 MB transcribe dirs) left by killed children.
    Ownership is the `.owner` marker, never the directory mtime: a dir's mtime
    freezes at creation while a fetch appends to one file for half an hour.
    """
    import tempfile

    import worker_server

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    dead_pid = 4242

    ours = tmp_path / "vodrip-shards-dead01"
    ours.mkdir()
    (ours / "shard_000000.i16").write_bytes(b"x" * 32)
    (ours / ".owner").write_text(str(dead_pid), encoding="ascii")

    live = tmp_path / "vodrip-transcribe-twitch-1-live"
    live.mkdir()
    (live / "audio.flac").write_bytes(b"x")
    (live / ".owner").write_text(str(dead_pid + 1), encoding="ascii")

    unmarked = tmp_path / "vodrip-transcribe-old-no-marker"
    unmarked.mkdir()
    (unmarked / "audio.flac").write_bytes(b"x")

    removed = worker_server._sweep_child_scratch(dead_pid)

    assert removed == 1, removed
    assert not ours.exists(), "the killed child's own scratch must be gone"
    assert live.exists(), "another pid's scratch is not ours to delete"
    assert unmarked.exists(), "no marker means unknown owner: leave it to disk_hygiene"
