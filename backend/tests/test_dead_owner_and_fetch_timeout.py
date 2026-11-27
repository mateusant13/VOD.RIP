"""The two defects that wedged the transcribe lane on 2026-11-08.

1. A fetch timeout carried the BUILTIN TimeoutError, which the job-level retry
   guard did not recognise, so a dead VOD transcribed TWICE (1800 s each).
2. A 'running' row whose owning process was gone held the transcribe cap shut
   while a live consumer stamped the tag heartbeat; only a NEW claim could
   reclaim it, and the cap is what prevented the claim.
"""
import tempfile
import time
from datetime import datetime, timedelta, timezone

import pytest

from services import archive_db, archive_transcribe
from services.hidden_spawn import no_window_kwargs


def _iso(seconds_ago: float) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat(timespec="seconds")


def test_a_fetch_timeout_is_the_transient_class_the_retry_guard_knows(monkeypatch, tmp_path):
    """The defect was a CLASS: the fetch raised the builtin TimeoutError, which the
    job-level retry guard does not exempt, so a dead VOD transcribed twice.

    Asserted by DRIVING the function, not by reading its source: a fake spawn that
    times out must surface `_YtDownloadTimedOut`, and that class must be the one the
    guard exempts.
    """
    import subprocess as sp

    from services import archive_transcribe as at
    from services.archive_ytdlp import _YtDownloadTimedOut

    def _boom(*_a, **_k):
        raise sp.TimeoutExpired(cmd="ffmpeg", timeout=1800)

    # Drive the real function: stub only the seams around the spawn —
    # resolving the playback URL (network) and the SPAWN ITSELF. The spawn is
    # `_run_fetch_child`, not `hidden_spawn.run`: the pull goes through the
    # adopted child (see test_transcribe_fetch_child), so stubbing the bare
    # wrapper here would let the REAL ffmpeg run against a fake URL.
    monkeypatch.setattr(at, "_resolve_remote_playback", lambda *a, **k: ("http://x/a.m3u8", {}))
    monkeypatch.setattr(at, "_fetch_audio_cmd", lambda *a, **k: ["ffmpeg"])
    monkeypatch.setattr(at, "_run_fetch_child", _boom)
    monkeypatch.setattr(at, "_fetch_timeout_s", lambda *_a, **_k: 1800)

    with pytest.raises(_YtDownloadTimedOut) as excinfo:
        at._fetch_remote_audio("twitch", "1", "chan", tmp_path / "a.flac")
    assert "1800" in str(excinfo.value)

    # The retry guard must exempt exactly this class — the behaviour the old code lacked.
    assert issubclass(_YtDownloadTimedOut, RuntimeError)
    assert not issubclass(_YtDownloadTimedOut, (FileNotFoundError,))


def test_a_row_whose_owner_died_is_released_before_the_cap_counts_it(dead_pid):
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " created_at, updated_at, heartbeat, work_heartbeat, worker_pid, error)"
        " VALUES (?,?,?,?,'running',1,?,?,?,?,?,'TimeoutError: fetched too long')",
        (
            "proof-dead-owner", "transcribe", "twitch", "1", _iso(60), _iso(30),
            _iso(30), _iso(30), dead_pid,
        ),
    )
    try:
        archived = 0
        for _ in range(40):
            archived = archive_db.requeue_dead_owner_jobs()
            if archived:
                break
            time.sleep(0.1)
        row = archive_db.query(
            "SELECT status, worker_pid, attempts FROM archive_jobs WHERE id=?",
            ("proof-dead-owner",),
        )
        assert archived >= 1, "the sweep did not release the dead-owner row"
        assert row[0]["status"] == "queued", dict(row[0])
        assert row[0]["worker_pid"] is None
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id='proof-dead-owner'")


def test_a_live_owner_is_never_stolen(monkeypatch):
    import os

    # The test process is alive, and the row is mid-fetch (heartbeat 4 min
    # old is INSIDE the fetch watchdog interval) — it must be left alone.
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " created_at, updated_at, heartbeat, work_heartbeat, worker_pid)"
        " VALUES (?,?,?,?,'running',1,?,?,?,?,?)",
        (
            "proof-live-owner", "transcribe", "twitch", "2", _iso(120), _iso(240),
            _iso(240), _iso(240), os.getpid(),
        ),
    )
    try:
        archive_db.requeue_dead_owner_jobs()
        row = archive_db.query(
            "SELECT status, worker_pid FROM archive_jobs WHERE id=?",
            ("proof-live-owner",),
        )
        assert row[0]["status"] == "running", dict(row[0])
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id='proof-live-owner'")

def test_a_dead_owner_release_spends_the_relaunch_budget(dead_pid):
    """A release is a RELAUNCH, so it must cost an attempt.

    The immortal-job defect (measured 2026-11-09 on the live archive):
    `transcribe-twitch-2900632885` kept `attempts 0/3` while its owning pid
    changed 6408 -> 3820 in six minutes and 21 releases were logged in 14 h.
    Nothing charged the budget — the release CAS left `attempts` untouched and
    the queued claim never touched it either — so the supervisor restarted
    forever at 36 creations/s and 8.6 MB/s of disk, which is the interactive
    stutter the watcher measured.
    """
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, created_at, updated_at, heartbeat, work_heartbeat,"
        " worker_pid, progress)"
        " VALUES (?,?,?,?,'running',1,3,?,?,?,?,?,0.42)",
        (
            "proof-dead-budget", "transcribe", "twitch", "3", _iso(60), _iso(30),
            _iso(30), _iso(30), dead_pid,
        ),
    )
    try:
        assert archive_db.requeue_dead_owner_jobs() >= 1
        row = archive_db.query(
            "SELECT status, attempts, next_retry_at, progress, worker_pid"
            " FROM archive_jobs WHERE id=?",
            ("proof-dead-budget",),
        )[0]
        # 1 -> 2: charged. The row is still retryable, so it is QUEUED (not
        # parked) and carries a backoff, and its real progress is preserved
        # (rewinding it to 0 made every relaunch look like fresh work).
        assert row["status"] == "queued", dict(row)
        assert int(row["attempts"]) == 2, dict(row)
        assert row["next_retry_at"], dict(row)
        assert float(row["progress"] or 0) == pytest.approx(0.42)
        assert row["worker_pid"] is None
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id='proof-dead-budget'")


def test_a_dead_owner_past_budget_is_parked_not_relaunched(dead_pid):
    """At `max_attempts` the release PARKS the row: that is the only way the
    restart loop can end, and a budget verdict never invents a user cause."""
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, created_at, updated_at, heartbeat, work_heartbeat, worker_pid)"
        " VALUES (?,?,?,?,'running',2,3,?,?,?,?,?)",
        (
            "proof-dead-parked", "transcribe", "twitch", "4", _iso(60), _iso(30),
            _iso(30), _iso(30), dead_pid,
        ),
    )
    try:
        assert archive_db.requeue_dead_owner_jobs() >= 1
        row = archive_db.query(
            "SELECT status, attempts, error, next_retry_at FROM archive_jobs WHERE id=?",
            ("proof-dead-parked",),
        )[0]
        assert row["status"] == "failed", dict(row)
        assert int(row["attempts"]) == 3, dict(row)
        assert row["next_retry_at"] is None, dict(row)
        assert "parked" in str(row["error"]), dict(row)
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id='proof-dead-parked'")


def test_the_fetch_argv_bounds_a_stalled_socket(tmp_path):
    """The fetch argv must carry ffmpeg's per-read stall bound.

    Measured 2026-11-09: a Kick HLS URL the live-status gate reported as
    `kick_blocked` (Cloudflare) held the child + ffmpeg + ~1.9 GB of private
    commit for 17 minutes at 0 % CPU. The only bound was the whole-fetch
    budget (~38 min for a 6.5 h VOD at 12x), so a socket that never answers
    looked exactly like a slow download. `-rw_timeout` is the missing bound:
    with it, a stalled socket fails in seconds (see the test below).
    """
    cmd = archive_transcribe._fetch_audio_cmd(
        "ffmpeg", "http://127.0.0.1:1/x.m3u8", {}, tmp_path / "a.flac",
    )
    assert "-rw_timeout" in cmd, cmd
    value = cmd[cmd.index("-rw_timeout") + 1]
    assert value == str(archive_transcribe._FETCH_RW_TIMEOUT_US), cmd
    # It must be an INPUT option: ffmpeg reads it before `-i`, or it is ignored.
    assert cmd.index("-rw_timeout") < cmd.index("-i"), cmd
    assert 0 < archive_transcribe._FETCH_RW_TIMEOUT_US <= 60_000_000, cmd


def test_a_stalled_socket_fails_within_the_rw_timeout(monkeypatch, tmp_path):
    """Drive the real fetch against a server that ACCEPTS and never answers.

    Before the bound this call sat on the socket until the whole-fetch budget
    expired; now ffmpeg gives up after `_FETCH_RW_TIMEOUT_US` and the failure
    comes out as the ordinary fetch RuntimeError, which the job-level guard
    requeues (never an engine retry). Asserted on the wall clock: a test that
    passes only because the budget was short is exactly the defect.
    """
    import socket
    import threading

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    held: list = []

    def _accept_forever() -> None:
        srv.settimeout(30.0)
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                return
            except OSError:
                return
            held.append(conn)  # accepted, never writes a byte: a stalled read

    threading.Thread(target=_accept_forever, daemon=True).start()
    try:
        monkeypatch.setattr(
            archive_transcribe, "_FETCH_RW_TIMEOUT_US", 2_000_000
        )
        monkeypatch.setattr(
            archive_transcribe, "_resolve_remote_playback",
            lambda *a, **k: (f"http://127.0.0.1:{port}/x.m3u8", {}),
        )
        monkeypatch.setattr(archive_transcribe, "_fetch_timeout_s", lambda *_a, **_k: 600)
        t0 = time.monotonic()
        with pytest.raises(RuntimeError) as excinfo:
            archive_transcribe._fetch_remote_audio(
                "twitch", "1", "chan", tmp_path / "a.flac"
            )
        elapsed = time.monotonic() - t0
        assert "ffmpeg HLS audio fetch failed" in str(excinfo.value), excinfo.value
        assert elapsed < 20.0, f"stalled socket held the fetch for {elapsed:.1f}s"
    finally:
        srv.close()
        for conn in held:
            try:
                conn.close()
            except OSError:
                pass


def test_importing_the_events_module_does_not_import_numpy():
    """A fetch-only transcribe child must not pay numpy's commit charge.

    `services.archive_events` used to run its module self-check at import;
    that check calls `extract_events`, which imports numpy, and numpy commits
    ~620 MB of OpenBLAS thread-pool arena with no resident pages (measured
    2026-11-09: `import services.archive_events` 10 MB -> 644 MB private,
    RSS 40 MB). `archive_transcribe` imports that module at load time, so
    every child paid it before fetching a byte. The self-check now runs only
    under `python -m services.archive_events`.
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(backend_dir)
    # The child is a FETCH-ONLY production child, and backend/conftest.py sets
    # VODRIP_ARCHIVE_SELFCHECK=1 to make the suite exercise archive_db's
    # import-time self-check.  That self-check legitimately runs the fuzzy
    # title fold, which imports numpy - so copying the flag made this arm
    # measure the test harness instead of the child it exists to protect
    # (MEASURED 2026-11-27: numpy imported from the selfcheck path, not from
    # archive_events/archive_transcribe load).
    env.pop("VODRIP_ARCHIVE_SELFCHECK", None)
    code = (
        "import sys\n"
        "import services.archive_events\n"
        "import services.archive_transcribe\n"
        # Name WHERE numpy came from: "it is imported" alone leaves the
        # offender unnamed, and this arm has failed for a reason nobody could
        # see (2026-11-27, numpy present with no top-level import in either
        # module).
        "np = sys.modules.get('numpy')\n"
        "assert np is None, 'numpy imported at load from %s' % getattr(np, '__file__', '?')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(backend_dir), env=env,
        capture_output=True, text=True, timeout=120,
     **no_window_kwargs(),)
    assert proc.returncode == 0, proc.stderr[-800:]



def test_a_row_parks_after_k_stalls_and_stops_blocking_the_queue(monkeypatch, tmp_path):
    """After `k` stalls a row is PARKED hours out, so it cannot block the queue.

    MEASURED DEFECT (2026-11-09): 1 285 rows queued, 1 running, 0 done per
    hour. One trickling pull owned the only fetch slot and the generic failure
    path requeued it on the 60 s-doubling curve, so the same dead row kept
    coming back to the head of the queue. `k = _STALL_PARK_AFTER` (3): the
    first stalls back off 15 min, the third parks the row `_STALL_PARK_S`
    (6 h) out — and the claim returns the NEXT row instead.

    RED before the fix: the third stall spent `max_attempts` and landed
    'failed' with `next_retry_at = NULL` (and there was no stall counter at
    all), so the park-with-hours-out contract did not exist.
    """
    import os

    from services import archive_db

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM user_focus")
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, priority, created_at, updated_at) VALUES"
        " ('proof-park-a','transcribe','twitch','parkvid-a','running',0,3,100,?,?)",
        (now, now),
    )
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, priority, created_at, updated_at) VALUES"
        " ('proof-park-b','transcribe','twitch','parkvid-b','queued',0,3,90,?,?)",
        (now, now),
    )
    try:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(archive_transcribe, "_job_engine", lambda *_a, **_k: "parakeet")
        monkeypatch.setattr(
            archive_transcribe, "_prefetch_next_row", lambda *_a, **_k: None,
            raising=False,
        )
        monkeypatch.setattr(
            archive_transcribe, "_resolve_remote_playback",
            lambda *_a, **_k: ("http://fake/x.m3u8", {}),
        )
        monkeypatch.setattr(
            archive_transcribe, "_video_duration_sec", lambda *_a, **_k: 0.0
        )
        monkeypatch.setattr(
            archive_transcribe, "_fetch_audio_cmd", lambda *a, **k: ["ffmpeg"]
        )
        monkeypatch.setattr(
            archive_transcribe, "_run_fetch_child",
            lambda *a, **k: (_ for _ in ()).throw(
                archive_transcribe._FetchStalled(["ffmpeg"], 120.0)
            ),
        )
        # The cap is a claim-time gate set by run_worker; this test drives the
        # claim directly and wants the default (no cap).
        monkeypatch.setattr(archive_transcribe, "_transcribe_cap", [0])

        job = {"id": "proof-park-a", "kind": "transcribe", "platform": "twitch",
               "video_id": "parkvid-a"}
        k = getattr(archive_transcribe, "_STALL_PARK_AFTER", 3)
        for stall in range(1, k + 1):
            # Simulate the claim: the row is queued between rounds.
            archive_db.execute(
                "UPDATE archive_jobs SET status='running', next_retry_at=NULL "
                "WHERE id='proof-park-a'"
            )
            archive_transcribe._process_job(dict(job))
            row = archive_db.query(
                "SELECT * FROM archive_jobs WHERE id='proof-park-a'"
            )[0]
            assert int(row["attempts"]) == stall, dict(row)
            assert row["status"] == "queued", dict(row)
            assert row["next_retry_at"], dict(row)
            if "stall_count" in row.keys():
                assert int(row["stall_count"] or 0) == stall, dict(row)
            if stall < k:
                assert "parked" not in (row["error"] or ""), dict(row)

        parked = archive_db.query(
            "SELECT * FROM archive_jobs WHERE id='proof-park-a'"
        )[0]
        assert parked["status"] == "queued", dict(parked)
        assert "parked after 3 stalls" in (parked["error"] or ""), dict(parked)
        parked_at = datetime.fromisoformat(parked["next_retry_at"])
        hours_out = (parked_at - datetime.now(timezone.utc)).total_seconds() / 3600.0
        assert hours_out > 1.0, (
            f"the parked row is due in {hours_out:.2f}h — it can still block the "
            f"queue: {dict(parked)}"
        )

        # THE PROPERTY: the parked row cannot block the claim.
        claimed = archive_transcribe._claim_next_job()
        assert claimed is not None, "the queue stalled on the parked row"
        assert claimed["id"] == "proof-park-b", (
            f"the claim returned {claimed['id']!r} while proof-park-a was parked"
        )
    finally:
        archive_db.execute("DELETE FROM archive_jobs")
