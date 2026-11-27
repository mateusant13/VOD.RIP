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

from services import (  # noqa: E402
    archive_db, archive_scheduler, archive_transcribe, plugin_registry, queue_policy,
)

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
    # The park keeps it now, and that is the point: "not selectable" (no audio
    # to run) is not the same as "must disappear". The worker's refusal names
    # the missing file where /api/archive/jobs reads it.
    assert archive_db.park_live_placeholder_transcribe_jobs() == 0, (
        "a finished live with chat must reach the worker, not the park"
    )
    assert _jobs_for(LIVE_NO_AUDIO)[0]["status"] == "queued"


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
    refusal = archive_transcribe._live_audio_refusal(
        "twitch", LIVE_NO_AUDIO, eligible=False,
    )
    assert refusal is not None
    assert "no HLS session" in refusal.reason, refusal.reason
    assert "no VOD id" in refusal.reason, refusal.reason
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


def _tick(monkeypatch):
    """One transcribe top-up with the plugin gate open (defaults to off)."""
    monkeypatch.setattr(plugin_registry, "is_enabled", lambda pid: pid == "transcribe")
    monkeypatch.setenv(queue_policy.ENV_AUTO_TRANSCRIBE, "1")
    archive_scheduler._enqueue_transcriptions()


def _jobs_for(video_id):
    return archive_db.query(
        "SELECT id, status, priority FROM archive_jobs WHERE video_id=?", (video_id,)
    )


def test_scheduler_enqueues_finished_live_without_audio(scratch_db, monkeypatch):
    """A finished live with chat and no transcript gets a job even with no audio.

    Pre-change: zero rows — the placeholder door rejected it, so the worker's
    MissingLiveAudio refusal had nothing to act on.
    """
    _seed(scratch_db, LIVE_NO_AUDIO, kind="live", duration=40432.7, audio_path=None)
    assert _jobs_for(LIVE_NO_AUDIO) == []
    assert _candidates() == set(), "default selector still refuses no-audio work"

    _tick(monkeypatch)

    rows = _jobs_for(LIVE_NO_AUDIO)
    assert len(rows) == 1, rows
    assert rows[0]["id"] == f"transcribe-twitch-{LIVE_NO_AUDIO}"
    assert rows[0]["status"] == "queued"
    assert rows[0]["priority"] == archive_scheduler.TRANSCRIBE_PRIORITY_LOW


def test_scheduler_skips_in_progress_live(scratch_db, monkeypatch):
    """A live still being captured (no ended_at) must never be enqueued."""
    vid = "twitch-live-in-progress-2"
    archive_db.execute(
        """INSERT INTO videos
           (platform, video_id, channel, title, duration_sec, archive_path,
            status, kind, created_at, updated_at)
           VALUES ('twitch', ?, 'cellbit', ?, 120.0, NULL, 'ready', 'live', ?, ?)""",
        (vid, f"fixture {vid}", STAMP, STAMP),
    )
    archive_db.execute(
        """INSERT INTO messages
           (platform, video_id, offset_sec, username, text)
           VALUES ('twitch', ?, 1.0, 'viewer', 'hello')""",
        (vid,),
    )

    _tick(monkeypatch)

    assert _jobs_for(vid) == [], "an unfinished live is not transcribe work"


def test_scheduler_finished_live_enqueue_is_bounded(scratch_db, monkeypatch):
    """One tick creates at most the existing per-pass transcribe budget."""
    for i in range(5):
        _seed(scratch_db, f"{LIVE_NO_AUDIO}-extra-{i}", kind="live",
              duration=100.0 + i, audio_path=None)

    _tick(monkeypatch)

    jobs = archive_db.query(
        "SELECT video_id FROM archive_jobs WHERE video_id LIKE ?",
        (f"{LIVE_NO_AUDIO}-extra-%",),
    )
    assert len(jobs) == archive_scheduler._transcribe_budget(), (
        f"one tick must enqueue at most the existing budget, got {len(jobs)}"
    )


def _queue_live_job(video_id):
    archive_db.execute(
        """INSERT INTO archive_jobs
           (id, kind, platform, video_id, status, priority, created_at, updated_at, heartbeat)
           VALUES (?, 'transcribe', 'twitch', ?, 'queued', 0, ?, ?, ?)""",
        (f"transcribe-twitch-{video_id}", video_id, STAMP, STAMP, STAMP),
    )


def test_park_sweep_keeps_a_finished_live_that_has_no_audio_yet(scratch_db):
    """Mutation: keep the park's whitelist on `finished_live_eligible` (audio
    on disk) — this row is flipped to failed before the worker can name why.

    The refusal is the whole point: a job parked by the legacy sweep reports
    "a livestream row is not a transcribable VOD", which is a lie, while the
    worker's refusal names the exact missing path.
    """
    _seed(scratch_db, LIVE_NO_AUDIO, kind="live", duration=21084.0, audio_path=None)
    _queue_live_job(LIVE_NO_AUDIO)

    parked = archive_db.park_live_placeholder_transcribe_jobs()

    assert parked == 0, parked
    rows = _jobs_for(LIVE_NO_AUDIO)
    assert len(rows) == 1, rows
    assert rows[0]["status"] == "queued", rows


def test_park_sweep_still_parks_an_orphan_live_placeholder(scratch_db):
    """The narrow exception must not become a hole: a live job with no videos
    row of its own is still the 40-hour placeholder the sweep exists for."""
    _queue_live_job("twitch-live-orphan-1")

    parked = archive_db.park_live_placeholder_transcribe_jobs()

    assert parked == 1, parked
    rows = _jobs_for("twitch-live-orphan-1")
    assert rows[0]["status"] == "failed", rows
