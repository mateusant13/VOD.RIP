"""A 'queued' chat row must not silence the kick forever.

MEASURED 2026-11-23: `chat-twitch-2935500902` sat `queued` since
2026-11-21T02:07 (two days). The worker was alive the whole time, transcribing
VODs, and the refill loop's `while len(pending) < budget` gate never gave chat a
slot — see tests/test_chat_backfill_concurrency.py::
test_chat_is_not_starved_by_a_single_transcribe_lane for that half.

The other half lives in the producer guard: `_chat_job_guard` answered "already
covered" for ANY queued/running row, so every preview kick and every scheduler
pass became a no-op and the panel answered `backfill: "running"` at 0.0 from the
row itself. A row the worker never claims is an abandoned row, not a promise.

RED ARM: restore `if latest and latest["status"] in ("queued","running"):
return True` and `test_an_old_queued_row_is_not_coverage` fails.
"""
from __future__ import annotations

import os
import pathlib
import tempfile
from datetime import datetime, timedelta, timezone

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="chat-guard-stale-"))
os.environ.setdefault("VODRIP_ARCHIVE_DB", str(_TMP / "archive.db"))

import pytest  # noqa: E402

from services import archive_db  # noqa: E402
from services import archive_scheduler as sched  # noqa: E402


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.query("SELECT 1")
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _video(vid: str) -> None:
    archive_db.execute(
        "INSERT INTO videos (platform, video_id, channel, title, kind, "
        "canonical_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("twitch", vid, "chan", "t", "vod", f"key-{vid}",
         "2026-11-20T00:00:00+00:00", "2026-11-20T00:00:00+00:00"),
    )


def _chat_job(vid: str, status: str, age_sec: float) -> None:
    job_id = f"chat-twitch-{vid}"
    archive_db.enqueue_job(job_id, "chat", "twitch", vid)
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_sec)).isoformat()
    archive_db.execute(
        "UPDATE archive_jobs SET status = ?, updated_at = ? WHERE id = ?",
        (status, stamp, job_id),
    )


def test_an_old_queued_row_is_not_coverage(scratch):
    """Two days queued == abandoned; the guard must let a kick through.

    RED: the pre-fix guard answers True here and nothing ever fetches."""
    _video("stale1")
    _chat_job("stale1", "queued", age_sec=2 * 86400)
    assert sched._chat_job_guard("twitch", "stale1") is False, (
        "a queued row older than STALE_QUEUED_JOB_S silenced every kick"
    )


def test_a_fresh_queued_row_is_still_coverage(scratch):
    """Young queued rows keep the dedupe: the worker may still be a poll away."""
    _video("fresh1")
    _chat_job("fresh1", "queued", age_sec=5.0)
    assert sched._chat_job_guard("twitch", "fresh1") is True


def test_a_running_row_is_always_coverage(scratch):
    """'running' means something holds it — age does not make it abandoned."""
    _video("run1")
    _chat_job("run1", "running", age_sec=3 * 86400)
    assert sched._chat_job_guard("twitch", "run1") is True


def test_the_interactive_kick_is_not_blocked_by_a_fresh_queued_row(scratch):
    """Opening the panel must fetch even if a YOUNG row is queued.

    A queued row means nobody started it. With 2 475 chat rows queued behind a
    transcribing worker, a fresh queued row would otherwise freeze the user's
    own click for up to STALE_QUEUED_JOB_S. The interactive lane (the user asked
    NOW) ignores queued rows; only 'running' blocks it.

    RED ARM: drop the `if retry_fresh_failed: return False` branch and a fresh
    queued row answers True -> the panel answers "fetching" and never fetches."""
    _video("fresh2")
    _chat_job("fresh2", "queued", age_sec=5.0)
    assert sched._chat_job_guard("twitch", "fresh2", retry_fresh_failed=True) is False


def test_a_stale_queued_row_is_reclaimed_in_place(scratch):
    """The stable 'tw-backfill-<vid>' id must be reclaimable when it went stale.

    MEASURED 2026-11-23: backfill_chat returned stopped='queued', inserted=0,
    because `_enqueue_chat_job` only requeued failed/done rows in place and the
    stable row had been 'queued' since 2026-11-20 — so the interactive fetch was
    a permanent no-op and the panel answered 'running' with zero rows.

    RED ARM: drop the `status='queued' AND updated_at < cutoff` arm — this test
    returns False and the row stays abandoned."""
    job_id = "tw-backfill-stale9"
    archive_db.enqueue_job(job_id, "chat", "twitch", "stale9")
    old = (datetime.now(timezone.utc) - timedelta(seconds=2 * 86400)).isoformat()
    archive_db.execute(
        "UPDATE archive_jobs SET status='queued', updated_at=? WHERE id=?", (old, job_id)
    )

    ok = sched._enqueue_chat_job(
        "twitch", "stale9", job_id=job_id, retry_fresh_failed=True
    )
    assert ok is True, "a stale queued row was not reclaimed; the fetch is a no-op"
    row = dict(archive_db.query("SELECT status FROM archive_jobs WHERE id=?", (job_id,))[0])
    assert row["status"] == "queued"


def test_a_fresh_queued_row_is_left_to_the_worker(scratch):
    """A young queued row is a promise: the interactive lane must not duplicate it."""
    job_id = "tw-backfill-fresh9"
    archive_db.enqueue_job(job_id, "chat", "twitch", "fresh9")

    ok = sched._enqueue_chat_job(
        "twitch", "fresh9", job_id=job_id, retry_fresh_failed=True
    )
    assert ok is False, "a fresh queued row must be left for the worker, not re-kicked"
