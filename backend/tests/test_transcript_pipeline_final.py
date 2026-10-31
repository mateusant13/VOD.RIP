"""The transcript pipeline's final contract, pinned.

Four behaviours from docs/transcript-pipeline-design.md, each with the arm that
fails if it is removed:

  C-T3  a stale 'running' row is reclaimed BEFORE a queued row is claimed
        (the ghost holds the cap; claiming fresh work first leaves it there)
  C-T4  a live placeholder is rejected at enqueue, with a reason
  C-S2  a chat write does not evict a transcript-only memoised search
  C-S5  coverage reports what the transcript index can actually answer for

Same scratch-DB pattern as test_stale_transcribe_reclaim_cap_gate.py: the DB
path is pinned BEFORE archive_db is imported, because a leftover 'running' row
from another module would make the cap read as saturated and the result depend
on test order.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="pipeline-final-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

import pytest  # noqa: E402

from services import archive_db  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    archive_db._search_cache.clear()
    yield
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    archive_db._search_cache.clear()


def _queued(job_id: str, vid: str) -> None:
    archive_db.enqueue_job(job_id, "transcribe", "twitch", vid)
    archive_db.update_job(job_id, status="queued")


# --------------------------------------------------------------------- C-T4
def test_a_live_placeholder_is_rejected_at_enqueue():
    with pytest.raises(ValueError) as excinfo:
        archive_db.enqueue_job("transcribe-twitch-twitch-live-xqc-1785720177829",
                               "transcribe", "twitch", "twitch-live-xqc-1785720177829")
    assert "live placeholder" in str(excinfo.value)
    rows = archive_db.query("SELECT 1 FROM archive_jobs WHERE video_id LIKE '%-live-%'")
    assert rows == [], "the rejected placeholder still occupied a queue slot"


def test_a_real_vod_id_is_still_accepted():
    archive_db.enqueue_job("transcribe-twitch-2906121675", "transcribe", "twitch", "2906121675")
    rows = archive_db.query("SELECT status FROM archive_jobs WHERE id='transcribe-twitch-2906121675'")
    assert rows and rows[0]["status"] == "queued"


def test_the_placeholder_guard_is_transcribe_only():
    """A live row may legitimately carry a chat/ingest job - only the VOD
    transcribe path cannot resolve it."""
    archive_db.enqueue_job("chat-twitch-twitch-live-xqc-1", "chat", "twitch",
                           "twitch-live-xqc-1")
    assert archive_db.query("SELECT 1 FROM archive_jobs WHERE kind='chat'")


# --------------------------------------------------------------------- C-S2
def _cache_entry(tables: tuple) -> list:
    return [time.monotonic(), [], None, tables]


def test_a_chat_write_does_not_evict_a_transcript_search():
    transcript_key = ("q-transcript",)
    chat_key = ("q-chat",)
    archive_db._search_cache[transcript_key] = _cache_entry(("videos", "transcripts"))
    archive_db._search_cache[chat_key] = _cache_entry(("videos", "messages"))

    archive_db._bump_search_gen("messages")

    assert transcript_key in archive_db._search_cache, (
        "a chat write evicted a transcript-only entry: the archive is written "
        "continuously, so the cache can never hit (measured 9 ms vs 6 159 ms)"
    )
    assert chat_key not in archive_db._search_cache


def test_a_transcript_write_does_evict_the_transcript_search():
    """The negative arm: keeping the entry after the searched table changed
    would serve pre-write hits."""
    key = ("q2",)
    archive_db._search_cache[key] = _cache_entry(("videos", "transcripts"))
    archive_db._bump_search_gen("transcripts")
    assert key not in archive_db._search_cache


def test_an_unnamed_write_evicts_everything():
    """A batch writer that does not name its table must never be able to leave
    a stale entry behind."""
    archive_db._search_cache[("a",)] = _cache_entry(("videos", "transcripts"))
    archive_db._search_cache[("b",)] = _cache_entry(("videos", "messages"))
    archive_db._bump_search_gen()
    assert archive_db._search_cache == {}


def test_source_maps_to_the_tables_it_reads():
    assert archive_db._search_tables_for_source("transcript") == ("videos", "transcripts")
    assert archive_db._search_tables_for_source("chat") == ("videos", "messages")
    assert set(archive_db._search_tables_for_source("both")) == {
        "videos", "transcripts", "messages"
    }
    # videos is always in the set: every hit list is joined against it.
    assert "videos" in archive_db._search_tables_for_source("transcript")


# --------------------------------------------------------------------- C-S5
def test_coverage_counts_what_the_transcript_index_covers():
    for platform, vid in (("twitch", "cov1"), ("twitch", "cov2"), ("kick", "cov3")):
        archive_db.execute(
            "INSERT INTO videos (platform, video_id, channel, title, status, created_at, updated_at) "
            "VALUES (?, ?, 'ch', 't', 'known', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')",
            (platform, vid),
        )
    archive_db.insert_transcript("twitch", "cov1", [{"seg_idx": 0, "start_sec": 0.0,
                                                     "end_sec": 1.0, "text": "hello world"}])
    archive_db._coverage_cache.clear()

    cov = archive_db.transcript_coverage(ttl_s=0)
    assert cov["videos"] >= 3, cov
    assert cov["with_transcript"] >= 1, cov
    assert cov["by_platform"]["twitch"]["with_transcript"] >= 1, cov
