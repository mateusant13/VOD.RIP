"""The chat-guard lookup must stay INDEXED, and indexed must not change answers.

`archive_db.latest_job(platform, video_id, kind=...)` is the queue's hottest
read: `_backfill_youtube_chat` calls it once per chat-less stream every pass,
and so do `_backfill_twitch_chat`, `_enqueue_transcriptions`, the panel's chat
kick (routers/archive.py:373) and the preview transcribe kick
(routers/preview.py:2152).

MEASURED 2026-11-28 on the real archive (47 651 videos, 10 161 job rows),
read-only: without `idx_jobs_video_lookup` the statement plans as
`SCAN archive_jobs` + `USE TEMP B-TREE FOR ORDER BY` and costs 3 490 us/call
warm (6 100 us cold) — 5 811 candidates put that at ~20-35 s of pure table
walk per pass. With the index the plan is
`SEARCH archive_jobs USING INDEX idx_jobs_video_lookup (platform=? AND
video_id=? AND kind=?)` with no temp B-tree, at 47 us/call on the same rows.

THE DISCOVERY INVARIANT THIS FILE GUARDS. An index is free to change a plan
and must not change an ANSWER: the newest job row for a video is what decides
whether the pass still has work to enqueue. Two ways the index could silently
break discovery, each has an arm below:

  * the index makes SQLite stop preferring `created_at` order, so
    `latest_job` returns an OLDER row than the newest one — the pass then
    reads a stale 'done' and never re-enqueues a video that was retried;
  * a row shape with no `kind` (the legacy mode-B call) is served by the
    same index, so it must still be ordered newest-first.

RED PROOF: `test_the_guard_lookup_is_indexed` fails the moment the index
migration is removed from `_init_schema` (`DROP INDEX` in the fixture body, or
delete the `_ensure_jobs_video_lookup_index` call) — verified by running it
with the migration disabled.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="jobs-lookup-index-"))
os.environ.setdefault("VODRIP_ARCHIVE_DB", str(_TMP / "archive.db"))

from services import archive_db  # noqa: E402
from services import archive_scheduler  # noqa: E402

INDEX = "idx_jobs_video_lookup"
CHAT_SQL = (
    "SELECT * FROM archive_jobs WHERE platform = ? AND video_id = ? "
    "AND kind = ? ORDER BY created_at DESC LIMIT 1"
)


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    """Fresh archive DB per test, migrated by the product's own schema path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.query("SELECT 1")  # runs _init_schema -> migrations
    yield
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.close_connections()


def _plan(sql: str, params: tuple) -> str:
    rows = archive_db.query("EXPLAIN QUERY PLAN " + sql, params)
    return " | ".join(str(r["detail"]) for r in rows)


def test_the_guard_lookup_is_indexed(scratch):
    """The migration actually created the index the hot read needs.

    RED: remove `_ensure_jobs_video_lookup_index(_conn)` from `_init_schema`
    and this assertion fails (no such index), which is the whole fix."""
    names = {
        r["name"]
        for r in archive_db.query(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='archive_jobs'"
        )
    }
    assert INDEX in names, f"missing {INDEX}; archive_jobs indexes: {sorted(names)}"


def test_the_guard_lookup_plan_is_a_seek_not_a_scan(scratch):
    """`latest_job` must plan as an index SEARCH, with no temp B-tree.

    A full `SCAN archive_jobs` is the measured 20-35 s/pass cost, so this arm
    is the difference between one pass costing milliseconds and costing
    seconds. RED: DROP INDEX, and the plan reverts to SCAN + TEMP B-TREE."""
    detail = _plan(CHAT_SQL, ("youtube", "vid-1", "chat"))
    assert "SCAN archive_jobs" not in detail, f"full table walk: {detail}"
    assert INDEX in detail, f"index not used: {detail}"
    assert "TEMP B-TREE" not in detail, f"ordering not served by the index: {detail}"


def test_index_does_not_change_which_row_is_newest(scratch):
    """Discovery reads the NEWEST job row; the index must preserve that.

    Without this, a video whose old job is 'done' and whose retry is a newer
    'failed' would look retired forever and never be discovered again."""
    archive_db.upsert_video({
        "platform": "youtube", "video_id": "aaaaaaaaaaa", "channel": "c",
        "title": "t", "started_at": "2026-08-01T00:00:00Z", "kind": "stream",
    })
    archive_db.enqueue_job("chat-youtube-old", "chat", "youtube", "aaaaaaaaaaa", priority=0)
    archive_db.update_job("chat-youtube-old", status="done")
    archive_db.execute(
        "UPDATE archive_jobs SET created_at = ? WHERE id = ?",
        ("2026-08-01T00:00:00Z", "chat-youtube-old"),
    )
    archive_db.enqueue_job("chat-youtube-new", "chat", "youtube", "aaaaaaaaaaa", priority=0)
    archive_db.update_job("chat-youtube-new", status="failed",
                          error="FileNotFound: archive evicted")  # terminal
    archive_db.execute(
        "UPDATE archive_jobs SET created_at = ? WHERE id = ?",
        ("2026-09-01T00:00:00Z", "chat-youtube-new"),
    )
    latest = archive_db.latest_job("youtube", "aaaaaaaaaaa", kind="chat")
    assert latest["id"] == "chat-youtube-new", latest
    assert latest["status"] == "failed"


def test_legacy_no_kind_lookup_still_orders_newest_first(scratch):
    """The older call shape (no kind filter) shares the same index.

    The plan becomes a SEARCH plus a temp B-tree over that video's few rows —
    still exact, still newest-first."""
    archive_db.upsert_video({
        "platform": "kick", "video_id": "vid-requeue", "channel": "c",
        "title": "t", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
    })
    archive_db.enqueue_job("ingest-old", "ingest", "kick", "vid-requeue", priority=0)
    archive_db.update_job("ingest-old", status="done")
    archive_db.execute(
        "UPDATE archive_jobs SET created_at = ? WHERE id = ?",
        ("2026-08-01T00:00:00Z", "ingest-old"),
    )
    archive_db.enqueue_job("ingest-new", "ingest", "kick", "vid-requeue", priority=0)
    archive_db.update_job("ingest-new", status="failed",
                          error="FileNotFound: archive evicted")  # terminal
    archive_db.execute(
        "UPDATE archive_jobs SET created_at = ? WHERE id = ?",
        ("2026-09-01T00:00:00Z", "ingest-new"),
    )
    latest = archive_db.latest_job("kick", "vid-requeue")
    assert latest["id"] == "ingest-new", latest


def test_chatless_stream_still_discovered_after_index(scratch):
    """The end-to-end discovery path: a chat-less stream gets a chat job.

    This is the behaviour the index touches — the pass must still enqueue for
    a video with no chat and no covering job."""
    archive_db.upsert_video({
        "platform": "youtube", "video_id": "aaaaaaaaaaa", "channel": "titiltei",
        "title": "s", "started_at": "2026-08-01T00:00:00Z", "kind": "stream",
    })
    archive_scheduler._backfill_youtube_chat()
    queued = [
        j["video_id"] for j in archive_db.list_jobs(limit=200)
        if j["kind"] == "chat" and j["status"] == "queued"
    ]
    assert queued == ["aaaaaaaaaaa"], queued


def test_covered_video_is_not_rediscovered(scratch):
    """A 'done' chat job retires the video: the index must not resurrect it."""
    archive_db.upsert_video({
        "platform": "youtube", "video_id": "aaaaaaaaaaa", "channel": "titiltei",
        "title": "s", "started_at": "2026-08-01T00:00:00Z", "kind": "stream",
    })
    archive_db.enqueue_job("chat-youtube-aaaaaaaaaaa", "chat", "youtube",
                           "aaaaaaaaaaa", priority=0)
    archive_db.update_job("chat-youtube-aaaaaaaaaaa", status="done")
    archive_scheduler._backfill_youtube_chat()
    queued = [
        j["video_id"] for j in archive_db.list_jobs(limit=200)
        if j["kind"] == "chat" and j["status"] == "queued"
    ]
    assert queued == [], queued
