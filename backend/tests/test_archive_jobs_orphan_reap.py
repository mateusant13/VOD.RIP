"""Orphaned 'running' jobs — the reaper that only boot can perform.

Measured 2026-11-01 on this box's archive DB (11.6 GB): seven rows sat in
'running', two of them with a work stamp from 2026-10-30 that never moved.
A worker that dies mid-job leaves its claim on the row for good:
`latest_job` treats queued/running work as already handled (search
enrichment skips it), and /api/health answers `queue_pending: true` with no
live worker behind it. The stall watchdog cannot see this — it runs inside
the worker it is meant to police.

Two arms, and the second is the control: a job still inside its lease must
NOT be touched, or the reaper would requeue live work every boot.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="archive-jobs-orphan-")) / "archive.db")

import pytest  # noqa: E402

from services import archive_db  # noqa: E402  (env must be set first)


@pytest.fixture(scope="module", autouse=True)
def _orphan_scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="archive-jobs-orphan-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False


def _stamp(seconds_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat(
        timespec="seconds"
    )


def _claim_as_running(job_id: str, seconds_ago: int) -> None:
    """Put the row in the exact shape a dead worker leaves: running + stamp."""
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "v-" + job_id)
    archive_db.execute(
        "UPDATE archive_jobs SET status='running', progress=0.42, "
        "heartbeat=?, work_heartbeat=? WHERE id=?",
        (_stamp(seconds_ago), _stamp(seconds_ago), job_id),
    )


def _row(job_id: str) -> dict:
    return archive_db.query("SELECT * FROM archive_jobs WHERE id = ?", (job_id,))[0]


def test_a_job_left_running_past_its_lease_is_requeued():
    _claim_as_running("orphan-old", 2 * 24 * 3600)  # two days, like the real rows

    reaped = archive_db.reap_orphaned_running_jobs(lease_sec=900)

    assert reaped >= 1, "the reaper must claim the row it found"
    row = _row("orphan-old")
    assert row["status"] == "queued", (
        "a dead worker's job goes back to the queue - it did not fail"
    )
    assert row["next_retry_at"] is None, "a requeue by death must not carry a backoff"
    assert row["attempts"] == 0, "the job was never attempted to completion"
    assert "requeued" in (row["error"] or ""), (
        "the row must say why it moved, so the UI is not a mystery"
    )


def test_a_job_inside_its_lease_is_left_alone():
    _claim_as_running("orphan-fresh", 30)  # a worker is demonstrably working

    archive_db.reap_orphaned_running_jobs(lease_sec=900)

    row = _row("orphan-fresh")
    assert row["status"] == "running", (
        "requeueing live work would run the same video twice"
    )
    assert float(row["progress"] or 0) == pytest.approx(0.42), (
        "an untouched row keeps its progress"
    )
