"""A FINISHED live with chat and audio on disk is a real transcribe candidate.

The old selector threw away every ``twitch-live-*`` row by ID shape alone, on
three separate layers: the candidate SQL (queue_policy), the scheduler's
enqueue skip, and the worker's legacy-placeholder park. Measured 2026-11-27 on
the live archive (read-only): twitch-live-cellbit-1795289737000 has ended_at,
40 432.7 s and 112 825 chat rows but 0 transcripts and NO audio file on disk —
so the eligibility gate must check the file, never invent a download.

Every arm below drives the REAL functions over a temp SQLite DB built here;
no function under test is mocked.

Run from the worktree root:
  python -m pytest backend/tests/test_archive_transcribe_selection.py -q
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cellbit-asr-selection-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(_TMP / "VOD.RIP")

import pytest  # noqa: E402

from services import archive_db, archive_transcribe, queue_policy  # noqa: E402

STAMP = "2026-11-22T06:49:29+00:00"
LIVE = "twitch-live-cellbit-1795289737000"
LIVE_NO_AUDIO = "twitch-live-cellbit-1794690014000"
CLIP = "twitch-live-cellbit-400s-clip"


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "VOD.RIP"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield tmp_path
    archive_transcribe._live_placeholder_swept = True
    archive_db._conn = None
    archive_db._schema_ready = False


def _seed(scratch, video_id, *, kind, duration, audio_path):
    """One real videos row + one real chat row in the scratch archive."""
    archive_db.execute(
        """INSERT INTO videos
           (platform, video_id, channel, title, started_at, ended_at,
            duration_sec, archive_path, status, kind, created_at, updated_at)
           VALUES ('twitch', ?, 'cellbit', ?, ?, ?, ?, ?, 'ready', ?, ?, ?)""",
        (video_id, f"fixture {video_id}", STAMP, STAMP, duration,
         str(audio_path) if audio_path else None, kind, STAMP, STAMP),
    )
    archive_db.execute(
        """INSERT INTO messages
           (platform, video_id, offset_sec, username, text)
           VALUES ('twitch', ?, 1.0, 'viewer', 'hello')""",
        (video_id,),
    )


def _candidates():
    return {row["video_id"] for row in archive_db.finished_live_candidates()}


def test_finished_live_with_audio_is_selected(scratch_db):
    audio = scratch_db / "cellbit.flac"
    audio.write_bytes(b"fLaC" + b"\x00" * 32)
    _seed(scratch_db, LIVE, kind="live", duration=40432.7, audio_path=audio)

    assert archive_db.finished_live_eligible("twitch", LIVE), (
        "a finished live with chat and a REAL audio file must be eligible"
    )
    assert _candidates() == {LIVE}
    assert LIVE in {
        row["video_id"] for row in
        queue_policy.latest_per_channel_candidates(include_live_ids=[LIVE])
    }

    job_id = f"transcribe-twitch-{LIVE}"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", LIVE)
    assert archive_db.query("SELECT status FROM archive_jobs WHERE id=?", (job_id,))[0]["status"] == "queued"
    assert archive_db.park_live_placeholder_transcribe_jobs(dry_run=True) == 0

    archive_transcribe._live_placeholder_swept = False
    claimed = archive_transcribe._claim_next_job()
    assert claimed is not None and claimed["id"] == job_id, (
        f"the claim must pick the finished live, got {claimed and claimed['id']}"
    )


def test_finished_live_without_audio_is_not_selected(scratch_db):
    missing = scratch_db / "never-downloaded.flac"
    _seed(scratch_db, LIVE_NO_AUDIO, kind="live", duration=40432.7,
          audio_path=missing)
    assert not missing.exists()

    assert not archive_db.finished_live_eligible("twitch", LIVE_NO_AUDIO)
    assert _candidates() == set()
    with pytest.raises(ValueError):
        archive_db.enqueue_job(
            f"transcribe-twitch-{LIVE_NO_AUDIO}", "transcribe",
            "twitch", LIVE_NO_AUDIO,
        )
    archive_db.execute(
        """INSERT INTO archive_jobs
           (id, kind, platform, video_id, status, priority, created_at, updated_at, heartbeat)
           VALUES ('legacy-live', 'transcribe', 'twitch', ?, 'queued', 0, ?, ?, ?)""",
        (LIVE_NO_AUDIO, STAMP, STAMP, STAMP),
    )
    assert archive_db.park_live_placeholder_transcribe_jobs() == 1, (
        "an unfinished/incomplete live must still be parked terminally"
    )


def test_400s_clip_with_audio_is_not_selected(scratch_db):
    audio = scratch_db / "clip.flac"
    audio.write_bytes(b"fLaC" + b"\x00" * 8)
    _seed(scratch_db, CLIP, kind="clip", duration=400.0, audio_path=audio)

    assert not archive_db.finished_live_eligible("twitch", CLIP)
    assert _candidates() == set(), "a 400 s clip is not a finished live"


def test_pre_fix_shape_filter_is_caught_red(scratch_db):
    """The OLD shape-only filter excludes this row; the fixed gate includes it."""
    audio = scratch_db / "cellbit.flac"
    audio.write_bytes(b"fLaC" + b"\x00" * 32)
    _seed(scratch_db, LIVE, kind="live", duration=40432.7, audio_path=audio)

    assert archive_db.is_live_placeholder(LIVE), "the id's shape is still live"
    pre_fix = {
        row["video_id"] for row in queue_policy.latest_per_channel_candidates()
    }
    fixed = {
        row["video_id"] for row in
        queue_policy.latest_per_channel_candidates(include_live_ids=[LIVE])
    }
    assert LIVE not in pre_fix, "pre-fix filter: live rows were never candidates"
    assert LIVE in fixed, "fixed filter: finished live with audio is a candidate"
