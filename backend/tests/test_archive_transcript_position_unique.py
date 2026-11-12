"""Transcript rows are unique per (platform, video_id, on-screen start).

Measured 2026-11-09 on the live archive (H:\\VOD.RIP-data\\archive.db):
1 142 283 of 5 829 596 rows (19.6 %) sat in duplicated
`(platform, video_id, round(start_sec, 3))` groups — 1 139 075 of them
YouTube, of which 482 952 groups were the pt+en caption-track pair
(the writer inserted the primary AND the secondary track of the same video:
`archive_ytdlp._ingest_video`), the rest a caption re-store / re-transcription
that appended beside the existing rows.

The invariant now lives in `archive_db.insert_transcript` — the single writer
every ingest path goes through — and the caption picker no longer asks for a
second track. Arms:

  1  a second insert at a stored position is a no-op (same seg_idx and text);
  2  a second insert at a stored position is a no-op even with a DIFFERENT
     seg_idx/text (the cross-track shape from the live data);
  3  rows further apart than the 1 ms window still insert;
  4  the dedupe script removes exactly the duplicated rows on a COPY and is
     a no-op dry run.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="vodrip-transcript-uniq-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()

os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "scripts"))

from services import archive_db  # noqa: E402
import dedupe_transcripts  # noqa: E402

VID = "uniq-vid"


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


@pytest.fixture
def clean_video():
    archive_db.execute("DELETE FROM transcripts WHERE video_id=?", (VID,))
    archive_db.execute("DELETE FROM videos WHERE video_id=?", (VID,))
    archive_db.upsert_video({
        "platform": "youtube", "video_id": VID, "channel": "uniqchan",
        "title": "uniq", "started_at": "2026-08-01T12:00:00Z", "kind": "vod",
    })
    return VID


def _rows(vid=VID):
    return archive_db.query(
        "SELECT seg_idx, start_sec, text, lang FROM transcripts "
        "WHERE platform='youtube' AND video_id=? ORDER BY start_sec, seg_idx",
        (vid,),
    )


def _seg(idx, start, text="deadbeef cue"):
    return {"seg_idx": idx, "start_sec": start, "end_sec": start + 1.0, "text": text}


def test_same_position_is_not_stored_twice(clean_video):
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(0, 12.5)], lang="pt") == 1
    # Same position, same content: skipped, and the return counts only real rows.
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(0, 12.5)], lang="pt") == 0
    assert len(_rows()) == 1


def test_cross_track_duplicate_is_not_stored(clean_video):
    # The live shape: the pt track row, then the en track's cue at the SAME
    # on-screen start but a different seg_idx and wording.
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(49, 115.159, "window.")], lang="pt") == 1
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(27, 115.159, "window.")], lang="en") == 0
    rows = _rows()
    assert len(rows) == 1, rows
    assert rows[0]["lang"] == "pt"


def test_sub_millisecond_drift_is_the_same_position(clean_video):
    # round(start_sec, 3) equality, expressed as the 1 ms window.
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(0, 40.0)]) == 1
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(1, 40.0004)]) == 0
    assert archive_db.insert_transcript("youtube", clean_video, [_seg(2, 40.5)]) == 1
    assert len(_rows()) == 2


def test_distinct_positions_all_insert(clean_video):
    batch = [_seg(i, float(i)) for i in range(5)]
    assert archive_db.insert_transcript("youtube", clean_video, batch) == 5
    assert len(_rows()) == 5


def _count(path, sql, params=()):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def test_dedupe_script_removes_exactly_the_duplicates(tmp_path, clean_video):
    # Build the pre-fix shape by writing rows behind the guard (legacy data a
    # copy may carry), then run the shipped script over a COPY of this DB.
    archive_db.execute(
        "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, end_sec, text, words_json, lang) "
        "VALUES ('youtube', ?, 0, 7.0, 8.0, 'dup cue', '[]', 'pt')",
        (clean_video,),
    )
    archive_db.execute(
        "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, end_sec, text, words_json, lang) "
        "VALUES ('youtube', ?, 9, 7.0001, 8.0, 'dup cue', '[]', 'en')",
        (clean_video,),
    )
    copy = tmp_path / "copy.db"
    src = archive_db._db_path()
    with sqlite3.connect(str(src)) as a, sqlite3.connect(str(copy)) as b:
        a.backup(b)

    before = _count(copy, "SELECT COUNT(*) FROM transcripts")
    assert before >= 2

    # Dry run deletes nothing.
    assert dedupe_transcripts.main(["--db", str(copy)]) == 0
    assert _count(copy, "SELECT COUNT(*) FROM transcripts") == before

    assert dedupe_transcripts.main(["--db", str(copy), "--apply"]) == 0
    assert _count(copy, "SELECT COUNT(*) FROM transcripts") == before - 1, before
    left = _count(
        copy,
        "SELECT COUNT(*) FROM transcripts WHERE video_id=? AND start_sec BETWEEN 6.9995 AND 7.0005",
        (clean_video,),
    )
    assert left == 1
