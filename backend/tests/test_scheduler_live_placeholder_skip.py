"""One live placeholder must not take down a whole scheduler pass.

Measured 2026-10-28 (twice in three minutes) on the live app:

    ERROR services.archive_scheduler: archive scheduler pass failed
    ValueError: live placeholder 'twitch-live-kingsman265_twitch-1793148843000'
    cannot be transcribed as a VOD - the VOD id must be enqueued once the stream ends

`enqueue_job` refuses a live placeholder by RAISING, and that exception escaped
`_run_pass`, so the transcription top-up enqueued nothing at all while a single
placeholder sat in the candidate window. The fix filters before enqueueing and
downgrades any remaining door rejection to "skip this row".
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from services import archive_db, archive_scheduler


PLACEHOLDER = "twitch-live-kingsman265_twitch-1793148843000"


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="sched-placeholder-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False


def _row(vid: str, plat: str = "twitch") -> dict:
    return {"video_id": vid, "platform": plat, "channel": "kingsman265"}


def _transcribe_jobs(vid: str):
    return archive_db.query(
        "SELECT id FROM archive_jobs WHERE kind='transcribe' AND video_id=?", (vid,)
    )


def test_is_live_placeholder_matches_every_platform_prefix():
    for vid in ("twitch-live-x-1", "kick-live-x-1", "youtube-live-x-1", "YOUTUBE-LIVE-x"):
        assert archive_db.is_live_placeholder(vid), vid
    for vid in ("2908288176", "twitch-vod-1", "live-x", ""):
        assert not archive_db.is_live_placeholder(vid), vid


def test_a_live_placeholder_candidate_is_skipped_not_raised():
    # The DOOR must never be reached for a placeholder. Asserting only "no job
    # appeared" is not enough: the `except ValueError` guard would also produce
    # that outcome, so the assertion has to name which layer skipped it (§59.3 -
    # a test that only checks the outcome cannot see HOW it got there).
    with patch.object(archive_scheduler.queue_policy, "latest_per_channel_candidates",
                      return_value=[_row(PLACEHOLDER)]),          patch.object(archive_scheduler.archive_db, "enqueue_job") as door:
        archive_scheduler._enqueue_transcriptions()  # must not raise

    assert not door.called, "the placeholder reached enqueue_job, which raises"
    assert _transcribe_jobs(PLACEHOLDER) == []


def test_the_pass_still_enqueues_the_rows_after_a_bad_one():
    rows = [_row(PLACEHOLDER), _row("2901723660")]
    # The box's own setting decides whether pass 2 runs at all; the arm is about
    # what the pass does with the rows, so the gate is pinned open here.
    with patch.object(archive_scheduler.queue_policy, "auto_transcribe_enabled",
                      return_value=True), \
         patch.object(archive_scheduler.queue_policy, "latest_per_channel_candidates",
                      return_value=rows), \
         patch.object(archive_scheduler.queue_policy, "transcript_route_verdict",
                      return_value="asr"), \
         patch.object(archive_scheduler, "_requeue_failed_transcribe_job",
                      return_value=False):
        archive_scheduler._enqueue_transcriptions()

    assert _transcribe_jobs("2901723660"), "the good candidate must still be enqueued"


def test_an_unknown_door_rejection_skips_one_row_instead_of_failing_the_pass():
    rows = [_row("1111111111"), _row("2222222222")]
    real = archive_db.enqueue_job

    def _fake(job_id, kind, platform, video_id, **kw):
        if video_id == "1111111111":
            raise ValueError("some future door rule")
        return real(job_id, kind, platform, video_id, **kw)

    with patch.object(archive_scheduler.queue_policy, "auto_transcribe_enabled",
                      return_value=True), \
         patch.object(archive_scheduler.queue_policy, "latest_per_channel_candidates",
                      return_value=rows), \
         patch.object(archive_scheduler.queue_policy, "transcript_route_verdict",
                      return_value="asr"), \
         patch.object(archive_scheduler.archive_db, "enqueue_job", side_effect=_fake):
        archive_scheduler._enqueue_transcriptions()  # must not raise

    assert _transcribe_jobs("2222222222")
