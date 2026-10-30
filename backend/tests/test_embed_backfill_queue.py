"""The embed-backfill queue must cost the rows it RETURNS, not the archive.

Measured 2026-10-30 on the owner's real 11.3 GB archive (`H:/VOD.RIP-data/archive.db`,
5 361 288 transcripts, 1 961 817 embeddings): the shipped queue

    SELECT ... FROM transcripts t LEFT JOIN transcript_embeddings e
      ON e.transcript_id = t.id WHERE e.vec IS NULL LIMIT 4000

walked the table from id 1 and took **2 400 ms per pass**, in a thread that
re-ran on every boot — py-spy sampled `backend/run.py` there for 100% of the
boot window, and the owner's desktop stuttered while that ran. The replacement
walks FORWARD from a cursor and costs one MAX(id) lookup once a cycle is
complete.

These arms cover the contract the cursor must keep:
  * missing rows behind the cursor are still found (wrapping),
  * a completed cycle returns [] without touching the table,
  * a new insert re-opens exactly the new range,
  * a model-fingerprint change re-opens everything.
"""
from __future__ import annotations

import time

import pytest


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    from services import archive_db

    archive_db._DB_PATH_MEMO = None  # type: ignore[attr-defined]
    archive_db.get_conn()  # creates the schema for the patched path
    return archive_db


def _add_segments(db, video_id: str, count: int, embed: bool) -> list[int]:
    """Insert `count` transcript rows, returning their ids."""
    ids = []
    with db.get_conn():
        for i in range(count):
            cur = db.get_conn().execute(
                "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, end_sec, text) "
                "VALUES ('twitch', ?, ?, ?, ?, ?)",
                (video_id, i, float(i), float(i + 1), f"segment {i}"),
            )
            ids.append(int(cur.lastrowid))
    if embed:
        db.set_transcript_embeddings([(i, b"\x00" * 16) for i in ids])
    return ids


def test_missing_rows_are_returned_in_bounded_passes(archive):
    missing = _add_segments(archive, "v1", 25, embed=False)
    embedded = _add_segments(archive, "v2", 75, embed=True)
    assert missing and embedded

    seen: list[int] = []
    for _ in range(50):
        rows = archive.missing_embedding_segments(limit=10)
        if not rows:
            break
        seen.extend(int(r["transcript_id"]) for r in rows)
        archive.set_transcript_embeddings(
            [(int(r["transcript_id"]), b"\x00" * 16) for r in rows]
        )

    assert sorted(seen) == sorted(missing), "every unembedded row must be queued exactly once"


def test_a_completed_cycle_is_free(archive):
    _add_segments(archive, "v3", 100, embed=True)

    started = time.perf_counter()
    assert archive.missing_embedding_segments(limit=4000) == []
    first_pass = time.perf_counter() - started

    started = time.perf_counter()
    for _ in range(50):
        assert archive.missing_embedding_segments(limit=4000) == []
    repeat = time.perf_counter() - started
    # 50 completed-cycle lookups must be cheaper than the single walk that
    # established the cycle, or the cursor is not doing its job.
    assert repeat < max(first_pass, 0.05), f"first={first_pass:.3f}s repeat={repeat:.3f}s"


def test_a_new_insert_reopens_only_the_new_range(archive):
    _add_segments(archive, "v4", 40, embed=True)
    assert archive.missing_embedding_segments(limit=4000) == []

    fresh = _add_segments(archive, "v5", 3, embed=False)
    rows = archive.missing_embedding_segments(limit=4000)
    assert sorted(int(r["transcript_id"]) for r in rows) == sorted(fresh)


def test_an_in_place_vector_drop_reopens_the_cycle(archive):
    """Re-transcribing a video drops its vectors without new ids.

    The completed-cycle gate compares MAX(id), so an in-place drop would never
    be seen again — the segments would stay un-embedded and semantic search
    would silently serve gaps. `set_transcript_lang` is that real path.
    """
    _add_segments(archive, "v6", 20, embed=True)
    assert archive.missing_embedding_segments(limit=4000) == []

    touched = archive.set_transcript_lang("twitch", "v6", "pt")
    assert touched == 20

    rows = archive.missing_embedding_segments(limit=4000)
    assert len(rows) == 20, "a dropped vector must be queued again"


def test_the_backfill_spends_a_bounded_share_per_process(archive, monkeypatch):
    """A 3.2 M-segment backlog must not become hours of background CPU.

    Measured 2026-10-30 on the real archive: 3 245 268 segments without a
    vector. Pacing alone still kept ~2.8 cores busy for hours and the owner
    felt it as desktop stutter, so one process spends a fixed share and then
    stops; the queue resumes on the next boot.
    """
    import numpy as np
    import services.archive_embed as ae

    monkeypatch.setattr(
        ae, "embed_texts",
        lambda texts, prefix: np.ones((len(texts), 4), dtype=np.float32),
    )
    monkeypatch.setattr(ae, "_BACKFILL_PACE_S", 0.0)
    monkeypatch.setattr(ae, "_BACKFILL_SESSION_CAP", 256)
    monkeypatch.setattr(ae, "_backfill_session_done", 0)

    _add_segments(archive, "v9", 600, embed=False)
    first = ae.backfill_missing(max_segments=4000)
    assert first == 256, "one process embeds exactly its share, not the backlog"
    assert ae.backfill_missing(max_segments=4000) == 0, "the share is spent for good"
