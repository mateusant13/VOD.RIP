"""A row too long to finish leaves the ONLY transcribe slot on its first stall.

THE DEFECT THIS BINDS (measured 2026-11-12, watcher dm-7c785d4a88f3a83f87ee):
a Twitch row of 172 799 s (48 h) owned the single transcribe slot
(`transcribe_job_concurrency` defaults to 1) for 158 minutes. It had pulled
94 781 s (26 h) of audio and its pull was stalled, retrying the same span, while
the child parked 4.51 -> 4.84 GB of private commit at 0.0 % CPU.

The existing stall budget counts STALLS (`_STALL_PARK_AFTER = 3`), so an
overlong row has to stall three separate times — hours of paying for the same
span — before it leaves the queue. A row that cannot fit one sitting must leave
on the FIRST stall instead: that is "do less work", where a cap on it would be
the worst available answer.

The witnessed red: with `_park_overlong_row` returning False unconditionally,
`test_overlong_row_parks_on_first_stall` fails — the row stays `running`.
"""
from __future__ import annotations

import pytest

from services import archive_db
from services import archive_transcribe as at


def _seed_row(video_id: str, duration_sec: float) -> None:
    """Index the media row and a RUNNING transcribe job for it."""
    archive_db.upsert_channel_video({
        "platform": "twitch",
        "video_id": video_id,
        "channel": "titiltei",
        "title": f"row {video_id}",
        "kind": "vod",
        "duration_sec": duration_sec,
    })
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status,"
        " progress, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (f"transcribe-twitch-{video_id}", "transcribe", "twitch", video_id,
         "running", 0.0, "2026-11-12T00:00:00+00:00", "2026-11-12T00:00:00+00:00"),
    )


def _job(job_id: str) -> dict:
    rows = archive_db.query(
        "SELECT status, next_retry_at, error FROM archive_jobs WHERE id=?", (job_id,)
    )
    assert rows, job_id
    return dict(rows[0])


def test_overlong_row_parks_on_first_stall():
    """48 h in, 0 stalls spent -> parked, not charged and retried."""
    vid = "2913431098"
    _seed_row(vid, 172_799.0)
    job_id = f"transcribe-twitch-{vid}"

    assert at._park_overlong_row(job_id, "twitch", vid, "no new audio for 120s") is True

    row = _job(job_id)
    assert row["status"] == "queued", row
    assert row["next_retry_at"], row
    assert "overlong" in (row["error"] or ""), row
    # The bytes already pulled stay usable: the scratch dir is the resume cache,
    # so the park must NOT spend the attempt budget that a verdict would.
    assert "172799" in (row["error"] or "") or "172799s" in (row["error"] or ""), row


def test_a_row_that_fits_is_left_to_the_ordinary_stall_path():
    """A 90-minute row must not be parked by this rule."""
    vid = "9999999999"
    _seed_row(vid, 5_400.0)
    job_id = f"transcribe-twitch-{vid}"

    assert at._park_overlong_row(job_id, "twitch", vid, "no new audio for 120s") is False
    assert _job(job_id)["status"] == "running"


def test_unknown_duration_is_not_treated_as_overlong():
    """duration_sec 0 means 'unrecorded', not 'short' — keep the stall path."""
    vid = "8888888888"
    _seed_row(vid, 0.0)
    job_id = f"transcribe-twitch-{vid}"

    assert at._park_overlong_row(job_id, "twitch", vid, "stall") is False
    assert _job(job_id)["status"] == "running"


def test_the_threshold_is_a_sitting_not_a_short_vod():
    assert at._LONG_ROW_PULL_PARK_S == 4 * 3600.0
