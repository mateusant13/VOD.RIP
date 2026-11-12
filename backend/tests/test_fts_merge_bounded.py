"""The post-job FTS merge must touch ONE index and be BOUNDED.

RED ARM (the defect this pins), measured on the live archive 2026-11-10:
`archive_transcribe._process_job` called `archive_db.optimize_fts()` after
every transcribe job with >= 50 segments, and that helper issued
`INSERT INTO <fts>(<fts>) VALUES('optimize')` for BOTH `transcripts_fts` and
`messages_fts`. FTS5's 'optimize' rewrites every segment of the index it is
issued on, so its cost is the index size: on the live archive
(H:/VOD.RIP-data/archive.db, read-only probe of the blob/docsize tables)
`transcripts_fts` holds 170.7 MB of segment blobs + 5.92M docsize rows
(63.7 MB) and `messages_fts` holds 374.7 MB + 26.10M rows (287.5 MB) - so one
formal job read and rewrote ~0.9 GB, 83 % of it a chat index the job never
wrote. The same call also held the write lock long enough for a sibling lane
to die with `OperationalError: database is locked`
(backend/logs/worker.log 2026-11-10 06:54:37 -> "retrying job once", a whole
job re-decode).

GREEN after: `_merge_transcript_fts()` -> `optimize_fts(tables=(
"transcripts_fts",))` -> `INSERT INTO transcripts_fts(transcripts_fts, rank)
VALUES('merge', 8192)` (32 MiB ceiling, see archive_db._FTS_MERGE_PAGE_CEILING).

Run from backend/: python -m pytest tests/test_fts_merge_bounded.py
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_DB = str(Path(tempfile.mkdtemp(prefix="fts-merge-")) / "archive.db")
_APP = str(Path(tempfile.mkdtemp(prefix="fts-merge-app-")))
os.environ["VODRIP_ARCHIVE_DB"] = _DB
os.environ["VODRIP_APP_DATA"] = _APP

from services import archive_db, archive_transcribe  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev_db = os.environ.get("VODRIP_ARCHIVE_DB")
    prev_app = os.environ.get("VODRIP_APP_DATA")
    os.environ["VODRIP_ARCHIVE_DB"] = _DB
    os.environ["VODRIP_APP_DATA"] = _APP
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    # The FTS indexes are fed by AFTER INSERT triggers created by
    # _migrate_fts_contentless; without them a seeded row never reaches the
    # index and every segment assertion below would be vacuous.
    triggers = {
        row[0]
        for row in archive_db.query(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )
    }
    assert "transcripts_fts_ai" in triggers, triggers
    assert "messages_fts_ai" in triggers, triggers
    yield
    for var, prev in (("VODRIP_ARCHIVE_DB", prev_db), ("VODRIP_APP_DATA", prev_app)):
        if prev is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = prev
    archive_db.close_connections()


def _seed(video_id: str, n: int = 40) -> None:
    """n transcript + n chat rows, ONE COMMIT EACH.

    FTS5 appends a new segment per transaction, so one commit per row is what
    makes the index fragmented the way a real job (a batch insert per chunk)
    leaves it."""
    con = archive_db.get_conn()
    for i in range(n):
        con.execute(
            "INSERT INTO transcripts(platform, video_id, seg_idx, start_sec, "
            "end_sec, text) VALUES('twitch', ?, ?, ?, ?, ?)",
            (video_id, i, float(i), float(i) + 1, "hello world %d" % i),
        )
        con.commit()
        con.execute(
            "INSERT INTO messages(platform, video_id, offset_sec, username, "
            "text) VALUES('twitch', ?, ?, 'u', ?)",
            (video_id, float(i), "chat line %d" % i),
        )
        con.commit()


def _segments(fts: str) -> int:
    """Segments in one FTS index (each stored segment is one segid)."""
    rows = archive_db.query(f"SELECT count(DISTINCT segid) FROM {fts}_idx")
    return int(rows[0][0]) if rows else 0


def _capture(fn):
    """Run fn, return every SQL statement the write connection executed."""
    con = archive_db.get_conn()
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        fn()
    finally:
        con.set_trace_callback(None)
    return seen


def test_transcript_merge_touches_only_the_index_it_wrote():
    _seed("v-own-index")
    assert _segments("transcripts_fts") > 1, "seeding must fragment the index"
    before_messages = _segments("messages_fts")
    assert before_messages > 1, "seeding must fragment the chat index too"

    stmts = _capture(archive_transcribe._merge_transcript_fts)
    merges = [s for s in stmts if "INTO transcripts_fts(" in s or "INTO messages_fts(" in s]
    assert merges, stmts
    # GREEN: exactly one index, the transcript one. RED before: this list held
    # `INSERT INTO messages_fts(messages_fts) VALUES('optimize')` as well.
    assert len(merges) == 1, merges
    assert "INTO transcripts_fts(" in merges[0], merges
    assert "messages_fts" not in merges[0], merges
    # GREEN: bounded merge. RED before: VALUES('optimize') rewrote everything.
    assert "VALUES('merge'" in merges[0], merges
    assert "'optimize'" not in merges[0], merges
    # A job's merge must not rewrite the chat index (the 374.7 MB one).
    assert _segments("messages_fts") == before_messages


def test_merge_is_bounded_by_the_page_ceiling():
    """declare-the-ceiling arm: the budget is the documented one, and no call
    can be issued unbounded — not even with a degenerate argument."""
    ceiling = archive_db._FTS_MERGE_PAGE_CEILING
    assert isinstance(ceiling, int) and 0 < ceiling <= 8192, ceiling

    _seed("v-bounded")
    stmts = _capture(archive_transcribe._merge_transcript_fts)
    merges = [s for s in stmts if "INTO transcripts_fts(" in s]
    assert merges and "VALUES('merge'" in merges[0], merges

    # A degenerate budget must still be a POSITIVE page count: FTS5 rejects a
    # non-positive merge budget, and 'optimize' (unbounded) must never come
    # back as the fallback.
    for budget in (0, -5):
        stmts = _capture(lambda b=budget: archive_db.optimize_fts(
            tables=("transcripts_fts",), merge_pages=b))
        merges = [s for s in stmts if "INTO transcripts_fts(" in s]
        assert merges, stmts
        assert "VALUES('merge'" in merges[0] and "'optimize'" not in merges[0], merges


def test_optimize_default_is_bounded_and_indexes_stay_consistent():
    """The chat path's default call is bounded too, and the index still answers."""
    _seed("v-default-bounded")
    stmts = _capture(archive_db.optimize_fts)
    merges = [s for s in stmts if "_fts(" in s and "INTO" in s]
    assert merges, stmts
    assert all("VALUES('merge'" in s for s in merges), merges
    assert not any("'optimize'" in s for s in merges), merges
    # Both indexes were named (the bulk-delete path's caller default), each
    # under the page bound.
    assert any("INTO transcripts_fts(" in s for s in merges), merges
    assert any("INTO messages_fts(" in s for s in merges), merges
    # FTS5's own consistency check: a merge that lost terms would raise here.
    archive_db.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('integrity-check')")
    archive_db.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    hits = archive_db.query(
        "SELECT count(*) FROM transcripts_fts WHERE transcripts_fts MATCH 'hello'"
    )
    assert int(hits[0][0]) >= 40, hits[0][0]
