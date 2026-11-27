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


def _tempdir_as(scratch):
    """Keep every scratch audio path inside the test's own temp directory."""
    archive_db.tempfile.gettempdir = lambda: str(scratch)


def test_finished_live_with_scratch_audio_adopts_without_a_fetch(scratch_db, monkeypatch):
    """The worker half of the finished-live promise: real audio, no VOD id."""
    _tempdir_as(scratch_db)
    _seed(scratch_db, LIVE, kind="live", duration=40432.7, audio_path=None)
    scratch = archive_db.transcribe_scratch_path("twitch", LIVE)
    scratch.mkdir(parents=True, exist_ok=True)
    audio = scratch / archive_db.LIVE_AUDIO_NAME
    audio.write_bytes(b"fLaC" + b"\x00" * 32)

    assert archive_db.finished_live_eligible("twitch", LIVE)
    assert archive_transcribe._live_audio_refusal(
        "twitch", LIVE, eligible=True,
    ) is None

    def _no_network(*_args, **_kwargs):
        raise AssertionError("finished live tried to resolve a VOD with audio on disk")

    monkeypatch.setattr(archive_transcribe, "_fetch_remote_audio", _no_network)
    stash = {}
    adopted = archive_transcribe._prefetch_twitch_kick_audio(
        "twitch", LIVE, stash,
    )
    assert adopted == audio and stash["wav"] == audio


def test_finished_live_without_audio_is_a_typed_refusal(scratch_db):
    """The silent skip becomes a reason on the job, naming the exact path."""
    _tempdir_as(scratch_db)
    _seed(scratch_db, LIVE_NO_AUDIO, kind="live", duration=40432.7,
          audio_path=None)
    expected = (archive_db.transcribe_scratch_path("twitch", LIVE_NO_AUDIO)
                / archive_db.LIVE_AUDIO_NAME)
    assert not expected.exists()
    job_id = f"transcribe-twitch-{LIVE_NO_AUDIO}"
    archive_db.execute(
        """INSERT INTO archive_jobs
           (id, kind, platform, video_id, status, priority, created_at, updated_at, heartbeat)
           VALUES (?, 'transcribe', 'twitch', ?, 'queued', 0, ?, ?, ?)""",
        (job_id, LIVE_NO_AUDIO, STAMP, STAMP, STAMP),
    )

    result = archive_transcribe._process_job({
        "id": job_id, "kind": "transcribe", "platform": "twitch",
        "video_id": LIVE_NO_AUDIO,
    })
    assert result["refused"] == "missing-live-audio"
    assert result["path"] == str(expected), (
        f"the refusal must name the file it looked for: {result}"
    )
    row = archive_db.query(
        "SELECT status, error FROM archive_jobs WHERE id=?", (job_id,),
    )[0]
    assert row["status"] == "failed", "a skipped live must not masquerade as done"
    assert str(expected) in row["error"], (
        "/api/archive/jobs must carry the missing path in error"
    )


def test_in_progress_live_keeps_the_captioner_skip(scratch_db):
    """Negative control: the untouched branch still speaks the old verdict."""
    vid = "twitch-live-in-progress-1"
    archive_db.execute(
        """INSERT INTO videos
           (platform, video_id, channel, title, duration_sec, archive_path,
            status, kind, created_at, updated_at)
           VALUES ('twitch', ?, 'cellbit', ?, NULL, NULL, 'ready', 'live', ?, ?)""",
        (vid, f"fixture {vid}", STAMP, STAMP),
    )
    archive_db.execute(
        """INSERT INTO messages
           (platform, video_id, offset_sec, username, text)
           VALUES ('twitch', ?, 1.0, 'viewer', 'hello')""",
        (vid,),
    )
    job_id = f"transcribe-twitch-{vid}"
    archive_db.execute(
        """INSERT INTO archive_jobs
           (id, kind, platform, video_id, status, priority, created_at, updated_at, heartbeat)
           VALUES (?, 'transcribe', 'twitch', ?, 'queued', 0, ?, ?, ?)""",
        (job_id, vid, STAMP, STAMP, STAMP),
    )
    result = archive_transcribe._process_job({
        "id": job_id, "kind": "transcribe", "platform": "twitch",
        "video_id": vid,
    })
    assert result["skipped"] == "live-stream", (
        "an OPEN live is still the captioner's, not a missing-audio refusal"
    )
