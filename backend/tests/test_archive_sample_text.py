"""GET /api/archive/sample-text — real rows + 60s cache, scratch archive DB.

Two arms against a temp DB built here: empty -> nulls, seeded -> newest rows
and a proven cache hit (the query helper must NOT run a second time).
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="archive-sample-text-"))
_DB = _TMP / "archive.db"

# Empty scratch DB: the app's own DDL is applied on first connect.
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

import pytest  # noqa: E402

from services import archive_db  # noqa: E402  (env must be set first)


@pytest.fixture(scope="module", autouse=True)
def _sample_text_scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    archive_db.invalidate_sample_text_cache()
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.invalidate_sample_text_cache()


def _empty_tables():
    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM transcripts")
    archive_db.invalidate_sample_text_cache()


def _seed_cue(platform: str, video_id: str, start: float, text: str) -> None:
    archive_db.execute(
        "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, end_sec, text) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (platform, video_id, 0, start, start + 1.0, text),
    )


def test_empty_archive_returns_nulls():
    """Arm (a): no rows -> both null, never an error."""
    from routers.archive import archive_sample_text

    _empty_tables()
    assert archive_sample_text() == {"chat": None, "transcript": None}


def test_rows_return_newest_and_60s_cache():
    """Arm (b): newest real rows come back; second call does NOT re-query."""
    from routers.archive import archive_sample_text, router

    _empty_tables()
    assert any(
        getattr(r, "path", "") == "/api/archive/sample-text" for r in router.routes
    )

    archive_db.insert_messages("twitch", "vod-old", [
        {"offset_sec": 1.0, "username": "olduser", "text": "old chat", "badges": []},
    ])
    archive_db.insert_messages("twitch", "vod-new", [
        {"offset_sec": 12.5, "username": "newuser", "text": "new chat",
         "badges": ["moderator/1"]},
    ])
    _seed_cue("kick", "kold", 1.0, "old cue")
    _seed_cue("twitch", "tnew", 3.0, "new cue")

    real_query = archive_db.query
    calls: list = []

    def counting_query(sql, params=()):
        calls.append((sql, params))
        return real_query(sql, params)

    archive_db.query = counting_query
    try:
        first = archive_sample_text()
        second = archive_sample_text()
    finally:
        archive_db.query = real_query

    assert first == {
        "chat": {
            "platform": "twitch",
            "username": "newuser",
            "text": "new chat",
            "badges": '["moderator/1"]',
            "offset_sec": 12.5,
            "video_id": "vod-new",
        },
        "transcript": {
            "platform": "twitch",
            "text": "new cue",
            "start_sec": 3.0,
            "video_id": "tnew",
        },
    }
    # Exactly two SQL reads in total: the 60s cache served the second call.
    assert len(calls) == 2
    assert all("SELECT" in sql for sql, _ in calls)
    assert second is first  # cached object identity, not a rebuild


def test_prefers_badged_row_within_newest_n():
    """A badged row in the newest N wins over a newer row with no badges."""
    from routers.archive import archive_sample_text

    _empty_tables()
    archive_db.insert_messages("kick", "v", [
        {"offset_sec": 1.0, "username": "chips", "text": "older, has badges",
         "badges": ["moderator/1"]},
        {"offset_sec": 2.0, "username": "nochips", "text": "newest, no badges",
         "badges": []},
    ])
    out = archive_sample_text()
    assert out["chat"]["username"] == "chips"
    assert out["chat"]["badges"] == '["moderator/1"]'


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-p", "no:cacheprovider", "--tb=short"])
