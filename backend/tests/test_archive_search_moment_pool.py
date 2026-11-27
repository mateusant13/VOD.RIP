"""The moment pool must rank FTS rows before joining the wide tables.

A clue bag ('mandy pia mentira examinar culpa') builds one FTS MATCH with a
PREFIX on every token and used to do `FROM fts f JOIN base x JOIN videos v
WHERE fts MATCH ? ORDER BY f.rank LIMIT 4000`. SQLite joined every row the
MATCH admitted (42 000 on the real 19.5 GB archive) before the LIMIT could
discard it; that join is what made multi-word searches cost seconds.
"""

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-moment-pool-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db as db  # noqa: E402

Q = "mandy pia mentira examinar culpa"
CLUSTER = (
    (7740.0, "mandy pia"),
    (7760.0, "mentira examinar"),
    (7780.0, "culpa"),
    (7900.0, "mandy"),
    (7920.0, "pia mentira"),
)
# Prefix-only forms: every OLD prefix token matches, none of the exact tokens
# does. These are the rows the old query joined and then threw away.
NOISE_WORDS = ("piada piauí", "culpado", "mentiras", "examinando", "pianista")


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    for vid in ("cluster", "noise"):
        db.upsert_video({
            "platform": "youtube",
            "video_id": vid,
            "channel": "chan",
            "title": "t",
            "canonical_key": f"chan-{vid}",
        })
    db.insert_transcript(
        "youtube",
        "noise",
        [
            {
                "seg_idx": i,
                "start_sec": float(i),
                "end_sec": float(i) + 0.9,
                "text": NOISE_WORDS[i % len(NOISE_WORDS)],
                "words": [],
            }
            for i in range(6000)
        ],
        lang="pt",
    )
    db.insert_transcript(
        "youtube",
        "cluster",
        [
            {
                "seg_idx": i,
                "start_sec": off,
                "end_sec": off + 0.9,
                "text": text,
                "words": [],
            }
            for i, (off, text) in enumerate(CLUSTER)
        ],
        lang="pt",
    )
    return db


def _legacy_pool(limit=4000):
    """The pre-fix query: join first, rank and LIMIT last."""
    want = [t for t in db._fold_tokens(Q) if len(t) > 2]
    pattern = " OR ".join(db._fts_phrase(t) + "*" for t in want[:8])
    conn = db._get_read_conn()
    rows = []
    for fts, col in (("transcripts_fts", "start_sec"), ("messages_fts", "offset_sec")):
        try:
            found = conn.execute(
                f"SELECT x.platform, x.video_id, x.{col} AS offset_sec, x.text "
                f"FROM {fts} f JOIN {'transcripts' if col == 'start_sec' else 'messages'} x "
                f"ON x.id = f.rowid WHERE {fts} MATCH ? ORDER BY f.rank LIMIT ?",
                [pattern, limit],
            ).fetchall()
        except sqlite3.Error:  # a scratch DB has no chat rows
            continue
        rows.extend(dict(r) for r in found)
    return rows


def _top(moments):
    if not moments:
        return None
    m = moments[0]
    return (m["video_id"], m["start_sec"], tuple(m["terms"]))


def test_pool_ranks_before_joining(scratch, monkeypatch):
    seen = []
    real_query = db.query

    def capture(sql, params=()):
        seen.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(db, "query", capture)
    db.collect_moment_pool(Q)
    match_sql = [s for s in seen if "MATCH ?" in s]
    assert len(match_sql) == 2, "one bounded pass per table"
    for sql in match_sql:
        assert "ORDER BY rank LIMIT ?" in sql, (
            "FTS rows must be ranked and limited in a subquery: " + sql[:160]
        )
        assert "ORDER BY f.rank" not in sql, (
            "the wide join must not be ranked: " + sql[:160]
        )


def test_pool_returns_the_same_rows_as_before(scratch):
    legacy = _legacy_pool()
    assert len(legacy) > 100, "fixture must hold enough noise to make the old shape costly"
    pool = db.collect_moment_pool(Q)
    key = lambda rows: [(r["platform"], r["video_id"], r["offset_sec"], r["text"]) for r in rows]
    assert key(pool) == key(legacy), "ranking before the join must not change the pool"
    legacy_top = _top(db.rank_moments(legacy, Q))
    assert legacy_top == ("cluster", 7740.0,
                          ("culpa", "examinar", "mandy", "mentira", "pia"))
    assert _top(db.rank_moments(pool, Q)) == legacy_top


def test_filtered_pool_keeps_the_filter_before_the_limit(scratch, monkeypatch):
    seen = []
    real_query = db.query

    def capture(sql, params=()):
        seen.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(db, "query", capture)
    pool = db.collect_moment_pool(Q, platform="youtube")
    assert pool and all(r["platform"] == "youtube" for r in pool)
    sql = next(s for s in seen if "MATCH ?" in s)
    assert "ORDER BY f.rank LIMIT ?" in sql, "filter must bind before the LIMIT"
