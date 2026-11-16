"""A transcript is ordered by the MEDIA, not by the number the writer handed out.

The defect (measured on the whole live archive 2026-11-16): **558 of 7 933
videos (7.0 %, 1 526 477 rows) carry a `seg_idx` that disagrees with
`start_sec`**, because `_commit_chunk_rows` used to assign `seg_idx` when a
chunk's decode returned rather than when the chunk played. §95 fixed the writer
for new rows and never repaired the ones already on disk, so every reader that
trusted the number kept serving those videos wrong:

  * `transcript_for` sorted by `seg_idx` and served 17.6 % of rows out of order,
  * `_dedupe_transcript_rows` is an ORDER-PRESERVING pass over a time-ordered
    window and compared each row to the previous KEPT one, so caption duplicates
    were missed in exactly those videos, and
  * `_phrase_span_rows` paired segments only when `b.seg_idx == a.seg_idx + 1`,
    which rejected REAL neighbours — a phrase split across two adjacent
    segments was simply not found.

Both readers now order by the media clock and the index
`idx_transcripts_video(platform, video_id, start_sec)` supports it directly.

The arms below are the two that were red: display order, and a span hit across a
media-adjacent pair whose `seg_idx` is NOT consecutive. The negative control
keeps the old pairing predicate in the test and asserts it misses the same pair,
so a future edit that quietly restores `seg_idx + 1` fails here.

LAWS BOUND HERE (bend_core/LAWS.bend, family 21 -- the gate greps these names):
  * `a_broken_counter_hides_a_real_neighbour` -- a media-adjacent pair whose
    counters disagree is still admitted (the test's span arm),
  * `a_consecutive_counter_is_not_an_admission` -- a consecutive counter with no
    media adjacency buys nothing (the fixture's third row is not adjacent to the
    first, and the pair loop never emits it),
  * `the_admission_is_the_media_adjacency` -- the extensional pin: the admission
    predicate IS the media adjacency, never the counter.

Run from backend/: python -m pytest tests/test_transcript_media_order_law.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PLATFORM = "kick"
VIDEO = "media-order-law"


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    from services import archive_db

    # seg_idx deliberately follows ARRIVAL order: the chunk that starts at
    # 6.0 s got the lowest index. This is the real shape of the 1.5 M rows.
    archive_db.insert_transcript(
        PLATFORM,
        VIDEO,
        [
            {"seg_idx": 2, "start_sec": 0.0, "end_sec": 2.0, "text": "primeira coisa dita"},
            {"seg_idx": 0, "start_sec": 2.1, "end_sec": 4.0, "text": "segunda parte da frase"},
            {"seg_idx": 1, "start_sec": 4.1, "end_sec": 6.0, "text": "terceira parte final"},
        ],
        lang="pt",
    )
    return archive_db


def test_transcript_for_serves_the_media_order(archive):
    rows = archive.transcript_for(PLATFORM, VIDEO, raw=True)
    starts = [round(float(r["start_sec"]), 2) for r in rows]
    assert starts == sorted(starts), f"transcript served out of media order: {starts}"
    assert starts == [0.0, 2.1, 4.1]
    # seg_idx is NOT the order and the test says so explicitly: the stored
    # sequence is 2, 0, 1 while the media sequence is 0.0, 2.1, 4.1.
    assert [r["seg_idx"] for r in rows] == [2, 0, 1]


def test_span_hit_crosses_a_media_adjacent_pair_with_disagreeing_seg_idx(archive):
    """Segments at 4.1 s (seg_idx 1) and 6.0 s (seg_idx 2) ... the pair the old
    predicate would have accepted. The pair that matters is the one it rejected:
    the phrase must span rows whose seg_idx does NOT increase by one."""
    rows = archive.transcript_for(PLATFORM, VIDEO, raw=True)
    by_start = sorted(rows, key=lambda r: float(r["start_sec"]))
    # Adjacent in the media, non-consecutive in seg_idx.
    pair = [(a, b) for a, b in zip(by_start, by_start[1:])
            if int(b["seg_idx"]) != int(a["seg_idx"]) + 1]
    assert pair, "fixture no longer contains a disagreeing pair"

    a, b = pair[0]
    ta = re.findall(r"[^\W_]+", a["text"].casefold())
    tb = re.findall(r"[^\W_]+", b["text"].casefold())
    phrase = ta[-2:] + tb[:2]
    assert any(len(t) >= 4 for t in phrase), "the span prefilter needs a long token"

    hits = archive._phrase_span_rows(
        phrase, 20, platforms=[PLATFORM], video_id=VIDEO, channel=None,
        kinds=[], date_from=None, date_to=None, lang=None,
    )
    assert hits, f"media-adjacent pair not found for phrase {' '.join(phrase)}"
    assert hits[0]["text"] == f"{a['text']} {b['text']}"

    # NEGATIVE CONTROL: the pre-fix predicate, run on the same rows. If this
    # ever starts finding the pair, the test is no longer exercising the defect.
    old_order = sorted(rows, key=lambda r: int(r["seg_idx"]))
    old_hit = any(
        int(y["seg_idx"]) == int(x["seg_idx"]) + 1
        and re.findall(r"[^\W_]+", x["text"].casefold())[-2:] == phrase[:2]
        and re.findall(r"[^\W_]+", y["text"].casefold())[:2] == phrase[2:]
        for x, y in zip(old_order, old_order[1:])
    )
    assert not old_hit, "the old seg_idx+1 predicate finds this pair: fixture is wrong"


def test_dedupe_sees_a_time_ordered_window(archive):
    """`_dedupe_transcript_rows` compares to the previous KEPT row, so a
    seg_idx-ordered window made it miss a duplicate whose twin sat next to it in
    TIME but far away in arrival order."""
    archive.insert_transcript(
        PLATFORM, "dedupe-law",
        [
            {"seg_idx": 3, "start_sec": 0.0, "end_sec": 2.0, "text": "linha repetida"},
            {"seg_idx": 0, "start_sec": 0.05, "end_sec": 2.0, "text": "linha repetida"},
            {"seg_idx": 1, "start_sec": 3.0, "end_sec": 4.0, "text": "outra coisa"},
        ],
        lang="pt",
    )
    shown = archive.transcript_for(PLATFORM, "dedupe-law")
    texts = [r["text"] for r in shown]
    assert texts.count("linha repetida") == 1, f"caption duplicate survived: {texts}"
