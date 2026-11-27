"""The chat-author search must stay on its lookup index, not a 25.6 M-row scan.

MEASURED 2026-11-10 on this box (H:/VOD.RIP-data/archive.db, 12.24 GB,
25 660 331 message rows): the author predicate is
`replace(lower(username),'@','') = ?` and `messages` carried no index on it,
so `/api/archive/search?…&username=<author>` cost 3 920 ms for an author with
9 hits and 8 032 ms for one with ZERO, while a bare `count(*)` on the table is
33.6 s cold. `scripts/archive-author-index.py` builds the two functional
indexes (`idx_messages_author_handle`, `idx_messages_author_display`) and the
same two calls then answer in 682 ms and 571 ms — with no API restart, because
SQLite shares the schema cache.

The invariant is therefore textual, not logical: SQLite only uses a functional
index when the query's expression matches the DDL's expression tree, so a
future edit that changes the clause (say, dropping the `@` strip) silently
returns to the full scan. This test fails on exactly that.

It needs a real archive.db, so it SKIPS on a box without one, and it skips
before the index has been built.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

# The exact shape _username_only_search sends (alias-qualified identifiers do
# not matter to the planner; the expressions do).
AUTHOR_SQL = (
    "SELECT m.id FROM messages m "
    "LEFT JOIN videos v ON v.platform = m.platform AND v.video_id = m.video_id "
    "WHERE (replace(lower(m.username), '@', '') = ? "
    "       OR (m.display_name IS NOT NULL "
    "           AND replace(lower(m.display_name), '@', '') = ?)) "
    "ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT 10"
)


def _archive_db() -> Path | None:
    """The real serving db. `VODRIP_REAL_ARCHIVE_DB` names it explicitly:
    `backend/tests/conftest.py:30` pins the ordinary `VODRIP_ARCHIVE_DB` to a
    temp tree for every unit run, so without a distinct variable this arm
    would skip on the very box it was written for."""
    override = os.environ.get("VODRIP_REAL_ARCHIVE_DB", "").strip()
    if override:
        path = Path(override)
        return path if path.exists() and path.stat().st_size > 0 else None
    try:
        from services import disk_hygiene

        path = Path(disk_hygiene.data_dir()) / "archive.db"
    # A unit run has no settings/disk context; "path unknown" is the answer,
    # not a failure to report.
    except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT
        return None
    return path if path.exists() and path.stat().st_size > 0 else None


def test_author_filter_plan_uses_the_lookup_index() -> None:
    db = _archive_db()
    if db is None:
        # skip-until: 2026-12-15 needs VODRIP_ARCHIVE_DB pointing at a live archive.db; conftest pins a scratch DB
        pytest.skip("no archive.db on this box")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        indexes = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name IN ('idx_messages_author_handle', 'idx_messages_author_display')"
            )
        }
        if not indexes:
            # skip-until: 2026-12-15 needs idx_messages_author_handle/display built in that archive; run scripts/archive-author-index.py
            pytest.skip("author indexes not built: run scripts/archive-author-index.py")
        plan = " | ".join(
            str(row[3]) for row in con.execute("EXPLAIN QUERY PLAN " + AUTHOR_SQL, ("a", "a"))
        )
        assert "idx_messages_author_handle" in plan or "idx_messages_author_display" in plan, (
            "the author predicate no longer matches the functional index, so every "
            f"author search is a full scan of {db} again. Plan was: {plan}"
        )
    finally:
        con.close()


def test_author_index_ddl_matches_the_query_expression() -> None:
    """Guards the other half: the DDL that `scripts/archive-author-index.py`
    creates must carry the SAME expression the clause uses. A rewrite on
    either side (a different fold, an extra COALESCE) breaks the match and the
    test above would only fail on a box that already has the old index."""
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "scripts" / "archive-author-index.py"
    spec = importlib.util.spec_from_file_location("archive_author_index", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    handle = mod.INDEXES["idx_messages_author_handle"]
    display = mod.INDEXES["idx_messages_author_display"]
    assert "replace(lower(username), '@', '')" in handle
    assert "replace(lower(display_name), '@', '')" in display
    assert "replace(lower(m.username), '@', '') = ?" in AUTHOR_SQL
    assert "replace(lower(m.display_name), '@', '') = ?" in AUTHOR_SQL


def test_the_plan_assertion_discriminates(tmp_path) -> None:
    """Before/after on a synthetic db: without the functional index the same
    query plans a SCAN, with it the plan names the index. Without this arm a
    green plan test could mean "the assertion looks at the wrong string"."""
    from services import archive_db as A

    db = tmp_path / "author.db"
    con = sqlite3.connect(db)
    con.executescript(A.SCHEMA)
    con.execute(
        "INSERT INTO videos (platform, video_id, channel, title, started_at, "
        "created_at, updated_at, kind) "
        "VALUES ('kick','v1','c','t','2026-01-01T00:00:00+00:00',"
        "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','vod')"
    )
    # A handful of rows is not enough: with no statistics the planner reads an
    # empty table and legitimately prefers a SCAN, so the arm would fail for
    # the wrong reason. 2 000 authors + ANALYZE is what the real build does
    # (scripts/archive-author-index.py runs ANALYZE messages after the DDL) —
    # measured 2026-11-10, without it SQLite ignores the functional index on
    # the live 25.6 M-row table too.
    con.executemany(
        "INSERT INTO messages (platform, video_id, offset_sec, user_id, username, text) "
        "VALUES ('kick','v1',?,?,?,'hello')",
        [(i, f"u{i}", f"user{i}") for i in range(20000)],
    )
    con.commit()
    con.execute("ANALYZE")

    def plan() -> str:
        return " | ".join(
            str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + AUTHOR_SQL, ("a", "a"))
        )

    before = plan()
    assert "idx_messages_author_handle" not in before
    # BOTH indexes, because the predicate is an OR over two columns: SQLite
    # only converts an OR into a multi-index lookup when EVERY branch can use
    # one, and with a single index it scans the table instead (measured
    # 2026-11-10 on this fixture — the first version of this arm failed for
    # exactly that reason, not because the index was wrong).
    con.execute(
        "CREATE INDEX idx_messages_author_handle "
        "ON messages(replace(lower(username), '@', ''))"
    )
    con.execute(
        "CREATE INDEX idx_messages_author_display "
        "ON messages(replace(lower(display_name), '@', '')) "
        "WHERE display_name IS NOT NULL"
    )
    con.commit()
    # ANALYZE AFTER the DDL, exactly as the maintenance script does: a plan
    # read from pre-index statistics is not a plan.
    con.execute("ANALYZE")
    after = plan()
    con.close()
    assert "idx_messages_author_handle" in after, before
