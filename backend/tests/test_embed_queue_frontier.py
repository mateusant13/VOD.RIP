"""The embed queue must cost the ids it RETURNS, not the prefix it skips.

MEASURED 2026-11-10 on the owner's real archive
(`H:/VOD.RIP-data/archive.db`, 12.1 GiB, 1 961 817 stored vectors as a
contiguous prefix over ids 1..2 115 612 of 5.9M transcript rows):

    EXPLAIN QUERY PLAN
      SEARCH t USING INTEGER PRIMARY KEY (rowid>?)
      CORRELATED SCALAR SUBQUERY 1
      SEARCH e USING INTEGER PRIMARY KEY (rowid=?)

  * the plan is a rowid range scan with ONE correlated b-tree probe per row,
    so the walk costs the ids it visits, not the rows it returns;
  * a walk that starts at id 1 paid 1 961 945 row visits / 1 961 817 probes:
    **17.7 s** for `missing_embedding_segments(128)` and **37.5 s** for the
    20 000-row pass the background loop asks for — against a 12 s semantic
    budget and a 20 s backfill pass budget;
  * the same call from the frontier was **0 ms / 34 ms**.

The shipped code forced the from-1 walk twice: it reset the cursor to 0 when a
cycle completed (so the FIRST segment of a new ingest re-walked the corpus) and
it reset it to 0 on every in-place vector drop (`_reopen_embed_queue`).

These arms fail on that code and pass on this one. The fake embedder keeps
ONNX out of the suite; dims and fixtures follow
`test_archive_semantic_snapshot.py`.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest

# Ids 1..PREFIX carry a vector; the walk over them is what used to be paid.
_PREFIX = 200_000
_DIM = 4
_TMP = Path(tempfile.mkdtemp(prefix="archive-frontier-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

from services import archive_db  # noqa: E402  (env must be set first)
from services import archive_embed  # noqa: E402


def _fake_vec(texts: list[str], prefix: str) -> np.ndarray:
    out = np.zeros((len(texts), _DIM), dtype=np.float32)
    for i, t in enumerate(texts):
        for tok in re.findall(r"[a-z0-9]+", (prefix + t).lower()):
            out[i, int(hashlib.md5(tok.encode()).hexdigest()[:6], 16) % _DIM] += 1.0
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return out / norms


def _blob() -> bytes:
    return np.ones(_DIM, dtype="<f4").tobytes()


@pytest.fixture(scope="module", autouse=True)
def _corpus():
    """One embedded prefix, built once: the scan is the point of this file."""
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    archive_db._DB_PATH_MEMO = None  # type: ignore[attr-defined]
    conn = archive_db.get_conn()
    # Bulk load: the FTS triggers index every row one at a time (measured here:
    # 200k inserts went from ~2 s to minutes under load), and no arm in this
    # file searches text. Drop them for the load and rebuild the index once.
    with conn:
        for name in ("transcripts_ai", "transcripts_ad", "transcripts_au"):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.executemany(
            "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, "
            "end_sec, text) VALUES ('twitch', 'bulk', 0, 0.0, 1.0, ?)",
            [(f"segment {i}",) for i in range(_PREFIX)],
        )
        conn.executemany(
            "INSERT INTO transcript_embeddings (transcript_id, vec) VALUES (?, ?)",
            [(i, _blob()) for i in range(1, _PREFIX + 1)],
        )
        conn.execute("DELETE FROM transcripts WHERE id > ?", (_PREFIX,))
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('rebuild')")
    yield
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(archive_embed, "embed_texts", lambda t, p: _fake_vec(t, p))
    monkeypatch.setattr(archive_embed, "embed_query", lambda q: _fake_vec([q], "query: "))
    monkeypatch.setattr(archive_embed, "model_available", lambda: True)
    monkeypatch.setattr(archive_embed, "embed_fingerprint", lambda: "fake-model")
    conn = archive_db.get_conn()
    with conn:
        # Drop every row the previous arm appended, and forget the queue state
        # so each arm starts from a fresh walk. The rewalk key is spelled out
        # (not read off the module) so this file also runs against the source
        # that predates it — that is the RED arm.
        conn.execute("DELETE FROM transcripts WHERE id > ?", (_PREFIX,))
        conn.execute(
            "DELETE FROM semantic_meta WHERE key IN (?, ?, ?)",
            (
                archive_db._EMBED_CURSOR_KEY,
                archive_db._EMBED_CYCLE_MAX_KEY,
                "embed_backfill_rewalk_from",
            ),
        )
    archive_db._embed_matrix_cache = None
    archive_db._semantic_resp_cache.clear()
    archive_db._embed_query_cache.clear()
    yield


def _add(video_id: str, count: int, embed: bool) -> list[int]:
    """Append `count` transcript rows; returns their ids."""
    conn = archive_db.get_conn()
    with conn:
        conn.executemany(
            "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, "
            "end_sec, text) VALUES ('twitch', ?, 0, 0.0, 1.0, ?)",
            [(video_id, f"segment extra {i}") for i in range(count)],
        )
        ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM transcripts WHERE video_id = ? ORDER BY id", (video_id,)
            )
        ]
        if embed:
            conn.executemany(
                "INSERT INTO transcript_embeddings (transcript_id, vec) VALUES (?, ?)",
                [(i, _blob()) for i in ids],
            )
    return ids


def _ticks(fn) -> tuple[int, list]:
    """Run fn and count SQLite steps (deterministic work, box-speed free)."""
    # An independent read-only connection: set_progress_handler must not be
    # installed on the shared write connection (it would count every writer's
    # SQL steps too), and query_only=1 keeps a progress probe from ever taking
    # the write lock.
    conn = sqlite3.connect(
        f"{archive_db._db_path().as_uri()}?mode=ro", uri=True, timeout=15.0
    )
    conn.row_factory = sqlite3.Row
    seen = {"n": 0}

    def _tick() -> int:
        seen["n"] += 1
        return 0

    conn.set_progress_handler(_tick, 100)
    try:
        out = fn()
    finally:
        conn.set_progress_handler(None, 0)
    conn.close()
    return seen["n"], out


def _complete_cycle() -> float:
    """Walk the prefix once and return what that walk cost, in seconds."""
    started = time.perf_counter()
    assert archive_db.missing_embedding_segments(limit=128) == []
    return time.perf_counter() - started


def test_a_new_ingest_does_not_re_walk_the_embedded_prefix() -> None:
    walk_s = _complete_cycle()
    fresh = _add("fresh-a", 3, embed=False)

    ticks, rows = _ticks(lambda: archive_db.missing_embedding_segments(limit=128))

    assert sorted(int(r["transcript_id"]) for r in rows) == fresh
    # A from-1 walk fires the progress handler 22 000 times for the 200k prefix
    # (measured on the shipped source); the frontier walk reads three rows.
    # Anything above a few hundred ticks means the cursor went back to id 1
    # (MEASURED: 17.7 s on the real archive).
    assert ticks < 200, f"the queue re-walked the prefix: {ticks} ticks (full walk {walk_s * 1000:.0f} ms)"


def test_an_in_place_drop_re_walks_only_its_own_window() -> None:
    # A video whose ids sit at the TOP of the covered range: the re-walk must
    # cover it and stop, not scan the 200k-id prefix behind it.
    tail = _add("tail-b", 5, embed=True)
    _complete_cycle()
    dropped = archive_db.set_transcript_lang("twitch", "tail-b", "pt")
    assert dropped == 5

    ticks, rows = _ticks(lambda: archive_db.missing_embedding_segments(limit=20_000))

    assert sorted(int(r["transcript_id"]) for r in rows) == tail
    assert ticks < 200, f"the drop re-walked the corpus: {ticks} ticks"


def test_the_semantic_pass_survives_a_new_ingest_after_a_completed_cycle(monkeypatch) -> None:
    """The pass must not answer `time_budget_exceeded` because of the queue.

    The budget is derived from THIS box's cost of the from-1 walk (measured
    above), so the arm does not encode a machine speed: the fixed pass needs a
    few milliseconds, the from-1 walk needs the whole measured walk.

    `_embed_matrix` is stubbed to a two-id pair: the full-corpus matrix build
    is a different phase (and a different file's arms cover it), and leaving
    it in would make the budget arithmetic about the matrix instead of about
    the queue read this arm exists to measure.
    """
    walk_s = _complete_cycle()
    fresh = _add("fresh-c", 4, embed=False)
    archive_db._semantic_query_text("segment")  # warm the vocab, not the phase under test
    archive_db._semantic_resp_cache.clear()
    monkeypatch.setattr(
        archive_db,
        "_embed_matrix",
        lambda: (
            np.asarray([1, 2], dtype=np.int64),
            np.ones((2, _DIM), dtype=np.int8),
            np.ones(2, dtype=np.float32),
        ),
    )
    # COUNT SQLITE STEPS, NOT MILLISECONDS. This arm used to set the semantic
    # budget to `walk_s / 2`; on a six-lane box the pass itself measured 145 ms
    # against a 72 ms budget and went red without the queue having re-walked
    # anything (measured 2026-11-26), i.e. the arm encoded machine speed. The
    # progress handler counts the same defect deterministically: a from-1 walk
    # fires ~22 000 ticks for the 200k prefix, a frontier read a few hundred.
    monkeypatch.setattr(archive_db, "_SEMANTIC_TIME_BUDGET_S", 60.0)

    status: dict = {}
    ticks, _out = _ticks(
        lambda: archive_db._semantic_search(
            "segment", 5, platforms=[], video_id=None, channel=None, kinds=[],
            date_from=None, date_to=None, lang=None, status_out=status,
        )
    )

    assert status.get("reason") != archive_db.SEMANTIC_TIME_BUDGET, (
        f"the pass spent its whole budget (walk={walk_s * 1000:.0f} ms, {ticks} ticks)"
    )
    assert status.get("served") is True
    assert ticks < 2_000, f"the semantic pass re-walked the prefix: {ticks} ticks"
    # The inline backfill still runs (backlog = 4 < the 5 000 gate) and the
    # frontier moved past what it wrote.
    embedded = int(
        archive_db.query(
            "SELECT COUNT(*) AS n FROM transcript_embeddings WHERE transcript_id IN (?,?,?,?)",
            tuple(fresh),
        )[0]["n"]
    )
    assert embedded == len(fresh), "the inline backfill must still embed the fresh rows"
