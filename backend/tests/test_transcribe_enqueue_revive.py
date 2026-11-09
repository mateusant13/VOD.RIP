"""A 'failed' transcribe row must be revivable by a plain enqueue.

Measured 2026-11-09 on the live archive: 460 transcribe rows sat at
``attempts >= max_attempts`` and NOTHING could make them run again — no path
resets a transcribe job's attempts, and ``enqueue_job`` raised IntegrityError
on the existing id, which every caller reads as "already queued" (the 409, the
scheduler's producer-race backstop, ``maybe_enqueue_transcribe``'s False). So
fixing the CAUSE — an engine installed, VRAM freed, a wrong channel language
corrected, a signed URL refreshed — left the job dead.

``enqueue_job`` now revives a 'failed' row in place (attempts=0,
status='queued', error/next_retry_at cleared, priority never demoted) and
keeps the IntegrityError for every other existing state, so the dedupe
contract the callers were built on is unchanged.

No network, no models: fresh temp VODRIP_ARCHIVE_DB per test.
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="archive-enqueue-revive-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db  # noqa: E402


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _row(job_id: str) -> dict:
    rows = archive_db.query("SELECT * FROM archive_jobs WHERE id = ?", (job_id,))
    assert rows, f"{job_id} disappeared"
    return dict(rows[0])


def _spend(job_id: str) -> None:
    """Drive one transcribe job to the state the live archive shows: failed
    at max_attempts, with the error still stored."""
    archive_db.update_job(job_id, status="running", progress=0.4)
    for _ in range(3):
        archive_db.update_job(
            job_id, status="failed",
            error="ASR unavailable: free VRAM is below the parakeet floor",
        )


def test_a_spent_failed_row_is_revived_in_place(scratch_db):
    job_id = "transcribe-twitch-2921250988"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "2921250988", priority=200)
    _spend(job_id)

    spent = _row(job_id)
    assert spent["status"] == "failed", spent
    assert int(spent["attempts"]) >= int(spent["max_attempts"]), spent

    archive_db.enqueue_job(job_id, "transcribe", "twitch", "2921250988", priority=200)

    revived = _row(job_id)
    assert revived["status"] == "queued", revived
    assert int(revived["attempts"]) == 0, "a revived job starts with a fresh budget"
    assert revived["error"] is None, "the old verdict must not follow the retry"
    assert revived["next_retry_at"] is None
    assert float(revived["progress"] or 0) == 0.0
    assert int(revived["priority"]) == 200, "priority is preserved on a revive"


def test_a_revive_never_demotes_priority(scratch_db):
    """A background re-enqueue (priority 0) must not push a search-kicked row
    back into the default tier."""
    job_id = "transcribe-twitch-kicked"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "kicked", priority=300)
    _spend(job_id)
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "kicked", priority=0)
    assert int(_row(job_id)["priority"]) == 300


def test_a_queued_row_is_not_disturbed(scratch_db):
    """The dedupe contract: an id that is already queued still raises, and
    its row is untouched."""
    job_id = "transcribe-youtube-abc"
    archive_db.enqueue_job(job_id, "transcribe", "youtube", "abc", priority=100)
    before = _row(job_id)
    with pytest.raises(sqlite3.IntegrityError):
        archive_db.enqueue_job(job_id, "transcribe", "youtube", "abc", priority=0)
    after = _row(job_id)
    assert after["status"] == "queued"
    assert int(after["priority"]) == int(before["priority"]) == 100
    assert after["updated_at"] == before["updated_at"]


def test_a_running_row_is_not_disturbed(scratch_db):
    job_id = "transcribe-twitch-running"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "running")
    archive_db.update_job(job_id, status="running", progress=0.5)
    before = _row(job_id)
    with pytest.raises(sqlite3.IntegrityError):
        archive_db.enqueue_job(job_id, "transcribe", "twitch", "running")
    after = _row(job_id)
    assert after["status"] == "running"
    assert float(after["progress"]) == float(before["progress"])


def test_a_live_placeholder_is_still_refused(scratch_db):
    with pytest.raises(ValueError):
        archive_db.enqueue_job(
            "transcribe-twitch-twitch-live-x-1785813429319",
            "transcribe", "twitch", "twitch-live-x-1785813429319",
        )
    assert not archive_db.query(
        "SELECT 1 FROM archive_jobs WHERE id LIKE '%twitch-live-x%'"
    )


def test_a_plain_insert_still_stores_priority(scratch_db):
    """Guard against the ON CONFLICT form swallowing the fresh INSERT."""
    archive_db.enqueue_job("transcribe-youtube-p", "transcribe", "youtube", "p",
                           priority=7)
    row = _row("transcribe-youtube-p")
    assert int(row["priority"]) == 7
    assert row["status"] == "queued"
    assert int(row["attempts"] or 0) == 0
