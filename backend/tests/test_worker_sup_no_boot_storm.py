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


def test_a_killed_childs_pulled_audio_is_not_thrown_away(monkeypatch, tmp_path):
    """A transcribe dir holding a sized part is a RESUMABLE PREFIX, not garbage.

    MEASURED 2026-11-10 (worker.log, row 2912990723): a dir held 21 633.9 s of
    pulled audio, the worker crashed, this sweep removed the dir, and the next
    attempt restarted the pull at media second 0 — 3 700 s of audio lost. The
    sweep must only reclaim a transcribe dir with nothing usable in it; a sized
    prefix is left to `disk_hygiene`'s 24 h age sweep (this cache's lifetime).
    """
    import tempfile

    import worker_server

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    dead_pid = 4243

    resumable = tmp_path / "vodrip-transcribe-twitch-2900632885"
    resumable.mkdir()
    (resumable / "part-0001.flac").write_bytes(b"fLaC" + b"x" * 4096)
    (resumable / ".owner").write_text(str(dead_pid), encoding="ascii")

    empty = tmp_path / "vodrip-transcribe-kick-1"
    empty.mkdir()
    (empty / "part-0001.flac").write_bytes(b"")
    (empty / ".owner").write_text(str(dead_pid), encoding="ascii")

    removed = worker_server._sweep_child_scratch(dead_pid)

    assert resumable.exists(), "a sized part set must survive a killed child"
    assert not empty.exists(), "a dir with no usable audio is still reclaimed"
    assert removed == 1, removed

# --- the no-op pass must not import the ASR graph (2026-11-09) --------------
# Measured on this box, one real pass, psutil io_counters, 5 ms sampler:
#
#   stage (fresh process)                   read_bytes   read_ops   CPU
#   boot                                        1.45 MB       112     -
#   + import worker_server                      2.19 MB       156  0.02 s
#   + import archive_db                         5.35 MB       652  0.14 s
#   + archive_db._db_path() (deps+settings)    18.64 MB        -   1.56 s
#   + worker_live()  (the ONE row we want)     18.82 MB      1557  1.56 s
#
# and the child paid the whole ASR import (21.6 MB of module files: numpy 7.8,
# pydantic_core 5.3, sherpa/panns the rest) BEFORE its `--once` guard could
# read that row. These tests pin the fix: the cheapest instrument (stdlib
# sqlite3) answers the guards, and the expensive graph is imported only when a
# pass actually has work.


def _scratch_db_with_heartbeat(tmp_path, age_s=0.0):
    """A real sqlite DB carrying the single row worker_live() reads."""
    import datetime as _dt
    import sqlite3

    db = tmp_path / "archive.db"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE worker_heartbeats (tag TEXT PRIMARY KEY, at TEXT, pid INTEGER)"
    )
    at = (
        _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=age_s)
    ).isoformat(timespec="seconds")
    con.execute("INSERT INTO worker_heartbeats VALUES ('transcribe', ?, 424242)", (at,))
    con.commit()
    con.close()
    return db


def test_worker_live_cheap_reads_the_same_predicate(tmp_path, monkeypatch):
    import worker_server

    db = _scratch_db_with_heartbeat(tmp_path)
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    assert worker_server.worker_live_cheap(age_s=45) is True
    assert worker_server.worker_live_cheap(age_s=45, tag="nobody") is False


def test_worker_live_cheap_never_guesses_the_db_path(tmp_path, monkeypatch):
    """None, not False: an unprovable path must fall back to archive_db.

    A wrong "False" would spawn a duplicate consumer; a wrong "True" would park
    the queue. Neither is reachable because None is the only answer a missing
    path produces.
    """
    import worker_server

    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    monkeypatch.delenv("VODRIP_DATA_DIR", raising=False)
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "no-settings-here"))
    assert worker_server.queue_db_path_cheap() is None
    assert worker_server.worker_live_cheap(age_s=45) is None


def test_the_cheap_path_agrees_with_archive_db(tmp_path, monkeypatch):
    """Drift guard: the env branch must resolve to the file archive_db opens."""
    import worker_server
    from services import archive_db

    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    assert worker_server.queue_db_path_cheap() == archive_db._db_path()


def test_a_noop_pass_does_not_read_the_asr_graph(tmp_path):
    """RED before the preflight, green after — the bytes are the assertion.

    The child is spawned exactly as worker_server spawns it, with the
    VODRIP_ARCHIVE_DB it hands over, against a scratch DB whose 'transcribe'
    heartbeat is fresh. A pass that claims nothing must answer "someone else
    owns the queue" from stdlib sqlite3 and exit BEFORE numpy/pydantic/
    sherpa are imported.

    Same command, same DB, measured 2026-11-09 (suite env, so the settings
    graph is not re-read: VODRIP_ARCHIVE_DB already points at the scratch DB):
        before  10.61 MB  1 079 read ops  1.11 s CPU
        after    2.57 MB    181 read ops  0.11 s CPU
    Against the production DB (path resolved through `deps` + a 5.1 MB
    settings.json) the same pass measured 21.2 MB / 1 733 ops / 1.6 s CPU.
    The 8 MB ceiling sits below the pre-fix value in BOTH environments and 3x
    above the after value, so it cannot pass on a regression that reinstates
    the import.
    """
    import os
    import subprocess
    import sys
    import threading
    import time
    from pathlib import Path

    import psutil

    db = _scratch_db_with_heartbeat(tmp_path)
    backend = Path(__file__).resolve().parents[1]
    env = {**os.environ, "VODRIP_ARCHIVE_DB": str(db)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "services.archive_transcribe", "--once",
         "--poll-interval", "2"],
        cwd=str(backend),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    child = psutil.Process(proc.pid)
    seen = {"read": 0, "ops": 0, "cpu": 0.0}
    stop = threading.Event()

    def _sample():
        while not stop.is_set():
            try:
                io = child.io_counters()
                cpu = sum(child.cpu_times()[:2])
            except psutil.Error:
                return
            if io.read_bytes >= seen["read"]:
                seen.update(read=io.read_bytes, ops=io.read_count, cpu=cpu)
            time.sleep(0.005)

    sampler = threading.Thread(target=_sample, daemon=True)
    sampler.start()
    try:
        out, _ = proc.communicate(timeout=120)
    finally:
        stop.set()
        sampler.join(timeout=2.0)

    assert proc.returncode == 0, (proc.returncode, out[-2000:])
    assert "already running" in out, out[-2000:]
    assert seen["read"] < 8_000_000, (
        f"a no-op pass read {seen['read'] / 1e6:.2f} MB / {seen['ops']} ops "
        f"({seen['cpu']:.2f} s CPU): the ASR graph was imported to read one row"
    )
    assert seen["ops"] < 800, f"{seen['ops']} read ops: an import graph, not a sqlite row"
