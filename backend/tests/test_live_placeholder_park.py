"""Legacy live-placeholder transcribe jobs are parked, never claimed.

The door check in ``archive_db.enqueue_job`` only rejects NEW rows. The rows
already in the table came from before that guard and nothing swept them, so
each claim spent an attempt downloading a 40-hour livestream before ASR.

Measured 2026-11-09 on the live archive (12 GB, ``H:/VOD.RIP-data/archive.db``):
896 transcribe jobs queued, 284 of them ``<platform>-live-<...>`` ids, the
oldest dated 2026-10-04, and the lane did 1 done / 3 failed in 24 h.

Env note: VODRIP_ARCHIVE_DB must be set before the first services.archive_db
import (the module binds its connection at import).

Run from backend/:  python -m pytest tests/test_live_placeholder_park.py -q
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="lph-park-")) / "archive.db")

import pytest  # noqa: E402

from services import archive_db, archive_transcribe  # noqa: E402

STAMP = "2026-10-04T00:00:00+00:00"


def _insert(job_id: str, video_id: str, *, status: str = "queued",
            platform: str = "twitch", attempts: int = 0, max_attempts: int = 3,
            priority: int = 0) -> None:
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, priority,"
        " created_at, updated_at, heartbeat, attempts, max_attempts)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, "transcribe", platform, video_id, status, priority,
         STAMP, STAMP, STAMP, attempts, max_attempts),
    )


def test_park_is_terminal_and_touches_only_queued_live_placeholders():
    archive_db.execute("DELETE FROM archive_jobs")
    _insert("live-1", "twitch-live-xqc-1791059792000")
    _insert("live-2", "kick-live-titiltei-1785860")
    _insert("real-1", "2367209774")  # Twitch VOD id: legitimately transcribable
    _insert("done-1", "twitch-live-xqc-1", status="failed", attempts=3)

    assert archive_db.park_live_placeholder_transcribe_jobs(dry_run=True) == 2, (
        "the dry run must count exactly the two queued live rows"
    )
    assert archive_db.park_live_placeholder_transcribe_jobs() == 2

    rows = {
        r["id"]: r
        for r in archive_db.query(
            "SELECT id, status, attempts, max_attempts, error FROM archive_jobs"
        )
    }
    for job in ("live-1", "live-2"):
        assert rows[job]["status"] == "failed"
        assert rows[job]["attempts"] == rows[job]["max_attempts"], (
            "the park must be TERMINAL: the TASK10 immortal retry requeues a "
            "failed row with attempts left, and the row would come back"
        )
        assert rows[job]["error"].startswith("live placeholder:")
    assert rows["real-1"]["status"] == "queued", "a real VOD id must not be touched"
    assert rows["done-1"]["attempts"] == 3, "an already-failed row keeps its budget"


def test_claim_sweeps_legacy_rows_before_selecting():
    archive_db.execute("DELETE FROM archive_jobs")
    _insert("live-9", "twitch-live-xqc-1791059792000", priority=5)
    _insert("real-9", "2367209774")

    archive_transcribe._live_placeholder_swept = False
    try:
        claimed = archive_transcribe._claim_next_job()
        assert claimed is not None and claimed["id"] == "real-9", (
            f"the live row must be parked, not claimed, got {claimed and claimed['id']}"
        )
    finally:
        archive_transcribe._live_placeholder_swept = True

    assert archive_db.query(
        "SELECT status FROM archive_jobs WHERE id='live-9'"
    )[0]["status"] == "failed"
