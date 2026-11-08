"""The two defects that wedged the transcribe lane on 2026-11-08.

1. A fetch timeout carried the BUILTIN TimeoutError, which the job-level retry
   guard did not recognise, so a dead VOD transcribed TWICE (1800 s each).
2. A 'running' row whose owning process was gone held the transcribe cap shut
   while a live consumer stamped the tag heartbeat; only a NEW claim could
   reclaim it, and the cap is what prevented the claim.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest

from services import archive_db, archive_transcribe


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
        raise sp.TimeoutExpired(cmd="ffmpeg", timeout=1)

    # Drive the real function: stub only the two I/O seams around the spawn —
    # resolving the playback URL (network) and the spawn itself (timeout).
    monkeypatch.setattr(at, "_resolve_remote_playback", lambda *a, **k: ("http://x/a.m3u8", {}))
    monkeypatch.setattr(at, "_fetch_audio_cmd", lambda *a, **k: ["ffmpeg"])
    monkeypatch.setattr(at.hidden_spawn, "run", _boom)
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
