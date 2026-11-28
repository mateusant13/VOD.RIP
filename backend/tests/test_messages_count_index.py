"""`count_messages` must stay a COVERING index SEARCH, never a table scan.

`archive_db.count_messages` (backend/services/archive_db.py) answers
`SELECT COUNT(*) FROM messages WHERE platform=? AND video_id=?` and the preview
panel pays it on every poll whose LIMITed chat page comes back full
(`routers/preview.py`). It is also the first half of `chat_slice_for`.

MEASURED 2026-11-28, read-only against the live archive
(`H:\\VOD.RIP-data\\archive.db`, 19.9 GB, 41 394 294 message rows), densest
video `twitch/twitch-live-xqc-1794983267000` at 387 433 rows:

  plan                     SEARCH messages USING COVERING INDEX
                           idx_messages_video (platform=? AND video_id=?)
  single call, fresh conn   34.5-37.4 ms (5-run median 34-37 ms across runs)
  OS read bytes for it      0   <- GetProcessIoCounters before/after

So the plan is ALREADY optimal and the residue is NOT disk I/O: the pages are
served from the OS page cache and the cost is CPU walking ~387 k index leaf
entries (~9.9 MiB). Raising SQLite's per-connection cache from 8 MB to 64 MB
takes the warm median from ~28 ms to ~11 ms on the 323 180-row video, i.e. the
remaining term is page-cache capacity inside SQLite, not a missing index.
Another index would be a SECOND b-tree over 41 M rows maintained by the chat
ingest to save a walk that already uses one.

The invariant this file guards is therefore textual: the DDL
`CREATE INDEX IF NOT EXISTS idx_messages_video ON messages(platform, video_id,
offset_sec)` is created by `archive_db.SCHEMA` (the repo's single schema-init
path, applied by `_init_schema` on every open). If that line is ever dropped or
its column list changes, `count_messages` silently returns to scanning
`messages`, and this test fails on a fresh scratch DB — no real archive needed.

No wall-clock assertion anywhere: timing on a shared box is not a correctness
signal, and the discriminating arm below proves the plan assertion can fail.
"""
from __future__ import annotations

import sqlite3

import pytest

from services import archive_db

COUNT_SQL = "SELECT COUNT(*) n FROM messages WHERE platform = ? AND video_id = ?"
COUNT_ARGS = ("twitch", "v1")


def _plan(con: sqlite3.Connection) -> str:
    return " | ".join(str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + COUNT_SQL, COUNT_ARGS))


def _fresh_db(tmp_path, *, extra_index: bool) -> sqlite3.Connection:
    """A DB built by the app's OWN SCHEMA, optionally minus the video index.

    Building from `archive_db.SCHEMA` (not a hand-copied `sqlite_master`) is
    what makes this a test of the shipped schema-init path rather than of a
    fixture that can drift away from it.
    """
    con = sqlite3.connect(tmp_path / "count-index.db")
    con.executescript(archive_db.SCHEMA)
    if not extra_index:
        # Simulates the index being absent: either dropped by a future edit or
        # never created because the DDL line went missing.
        con.execute("DROP INDEX IF EXISTS idx_messages_video")
    # The planner only prefers the index over a SCAN once it has statistics,
    # so the rows and ANALYZE match what the live archive looks like
    # (scripts/archive-author-index.py runs ANALYZE messages for the same
    # reason). 20 000 rows across 2 videos is enough to move the estimate.
    con.executemany(
        "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
        "VALUES (?,?,?,?,?)",
        [(p, v, i * 0.13, f"u{i % 500}", "hello")
         for p, v in (("twitch", "v1"), ("kick", "v2")) for i in range(10000)],
    )
    con.commit()
    con.execute("ANALYZE")
    con.commit()
    return con


def test_schema_creates_the_messages_video_index(tmp_path) -> None:
    """`_init_schema` applies SCHEMA on every open, so the index must be there.

    Fails if the DDL line disappears from `archive_db.SCHEMA` — the one
    schema-init path this repo has (there is no separate migration system for
    indexes; additive ones live in SCHEMA and are guarded by the `IF NOT
    EXISTS` on the same statement)."""
    con = _fresh_db(tmp_path, extra_index=True)
    try:
        cols = [
            row[0]
            for row in con.execute(
                "SELECT name FROM pragma_index_info('idx_messages_video') ORDER BY seqno"
            )
        ]
        assert cols == ["platform", "video_id", "offset_sec"], (
            "idx_messages_video is missing or its columns changed; "
            "count_messages/chat_for/chat_slice_for all read messages by "
            f"(platform, video_id, offset_sec). Found columns: {cols}"
        )
        ddl = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_messages_video'"
        ).fetchone()
        assert ddl and ddl[0], "idx_messages_video has no DDL in sqlite_master"
    finally:
        con.close()


def test_count_messages_plan_uses_the_covering_index(tmp_path) -> None:
    """The exact statement `count_messages` sends must name the index as COVERING.

    'COVERING' is the part that matters: the count then reads index pages only
    and never touches the 41 M-row table's own pages."""
    con = _fresh_db(tmp_path, extra_index=True)
    try:
        plan = _plan(con)
        assert "idx_messages_video" in plan, (
            "count_messages no longer plans on idx_messages_video, so the "
            f"preview panel counts by scanning `messages`. Plan was: {plan}"
        )
        assert "COVERING" in plan, (
            "the count is no longer COVERING: it now visits table pages for "
            f"every row of the video. Plan was: {plan}"
        )
        assert "SCAN messages" not in plan, f"count_messages scans messages: {plan}"
    finally:
        con.close()


def test_the_plan_assertion_discriminates(tmp_path) -> None:
    """Without the index the same statement must SCAN.

    Without this arm a green plan test could mean the assertion looks at the
    wrong string, or that a small table scans-or-searches either way."""
    con = _fresh_db(tmp_path, extra_index=False)
    try:
        plan = _plan(con)
        assert "idx_messages_video" not in plan, (
            f"the index was dropped, so the plan must stop naming it: {plan}"
        )
        assert "SCAN messages" in plan, (
            "a 20 000-row messages table with no index must scan, otherwise "
            f"the arm above proves nothing. Plan was: {plan}"
        )
    finally:
        con.close()


def test_count_messages_returns_the_real_count(tmp_path, monkeypatch) -> None:
    """The plan test pins the shape; this pins the answer.

    Pointed at the scratch DB through the module's own env rebind path, so the
    public function is exercised end to end (including `chat_row_id`), with no
    monkeypatching of the function under test."""
    db = tmp_path / "count-index.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    try:
        con = sqlite3.connect(db)
        con.executescript(archive_db.SCHEMA)
        con.executemany(
            "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
            "VALUES (?,?,?,?,?)",
            [("twitch", "v1", i * 0.5, "u", "hello") for i in range(7)]
            + [("kick", "other", i * 0.5, "u", "hello") for i in range(3)],
        )
        con.commit()
        con.close()
        assert archive_db.count_messages("twitch", "v1") == 7
        # A video with no rows at all answers 0 rather than raising the count
        # of a sibling (none is linked, so chat_row_id returns its argument).
        assert archive_db.count_messages("twitch", "absent") == 0
    finally:
        archive_db.close_connections()
