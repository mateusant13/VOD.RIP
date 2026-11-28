"""Continuity (un-chew): adjacent kept spans are ONE moment.

Every arm drives the REAL detector over the real read-only archive; no kept
row is hand-built. The measured population is the six chat-heaviest cellbit
lives (2026-11-27): 244 kept spans with 238 consecutive gaps, six at 0 s and
none between 1 s and 121 s. ``twitch-live-cellbit-1794996197000`` carries all
six touching pairs, so it is the broadcast used here.

Each arm names the mutation it refuses. The threshold boundary arm prints the
pre/post counts so a disabled merge (gap_sec = 0) fails with the number of
spans it refused to un-chew.
"""
from __future__ import annotations

import dataclasses
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Sequence

import pytest
from hypothesis import given, settings, strategies as st

from services import moments

_ARCHIVE = Path("H:/VOD.RIP-data/archive.db")
_PLATFORM = "twitch"
_VID = "twitch-live-cellbit-1794996197000"
_ROWS: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _no_owner_settings(monkeypatch):
    """The arms were measured against module constants, not the owner's JSON."""
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {})
    monkeypatch.setattr(moments, "_channel_settings_tuning", lambda p, c: {})


def _real_rows() -> dict[str, Any]:
    """The exact rows ``_fetch_rows`` reads, over a read-only connection.

    Never rebind VODRIP_ARCHIVE_DB to the real file: ``archive_db`` opens for
    writes and runs a schema check at import. Cached so the determinism arm
    does not pay for a second 20 GB file read.
    """
    if _VID in _ROWS:
        return _ROWS[_VID]
    if not _ARCHIVE.exists():
        # skip-until: 2026-12-15 needs the owner's archive on the data volume
        pytest.skip("no real archive DB on this box")
    con = sqlite3.connect(f"file:{_ARCHIVE.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        video = con.execute(
            "SELECT duration_sec, channel FROM videos "
            "WHERE platform=? AND video_id=? LIMIT 1",
            (_PLATFORM, _VID),
        ).fetchone()
        if not video or not video[0]:
            # skip-until: 2026-12-15 needs this captured broadcast on the box
            pytest.skip(f"no duration for {_VID} in the real archive")

        def q(sql: str):
            return con.execute(sql, (_PLATFORM, _VID, moments._SQL_CAP)).fetchall()

        rows = {
            "duration_sec": float(video[0]),
            "channel": str(video[1] or ""),
            "messages": [
                {"offset_sec": r[0], "text": r[1], "emotes": r[2]}
                for r in q(
                    "SELECT offset_sec, text, emotes FROM messages "
                    "WHERE platform=? AND video_id=? AND offset_sec IS NOT NULL LIMIT ?"
                )
            ],
            "transcripts": [
                {"start_sec": r[0], "end_sec": r[1], "text": r[2]}
                for r in q(
                    "SELECT start_sec, end_sec, text FROM transcripts "
                    "WHERE platform=? AND video_id=? LIMIT ?"
                )
            ],
            "audio_events": [
                {"start_sec": r[0], "end_sec": r[1], "event": r[2], "score": r[3]}
                for r in q(
                    "SELECT start_sec, end_sec, event, score FROM audio_events "
                    "WHERE platform=? AND video_id=? LIMIT ?"
                )
            ],
            "clips": [
                {"offset_sec": r[0]}
                for r in q(
                    "SELECT offset_sec FROM clips WHERE platform=? AND video_id=? LIMIT ?"
                )
            ],
        }
    finally:
        con.close()
    if not rows["messages"]:
        # skip-until: 2026-12-15 needs this captured broadcast's chat on the box
        pytest.skip(f"no chat rows for {_VID} in the real archive")
    _ROWS[_VID] = rows
    return rows


def _audited() -> dict[str, Any]:
    rows = _real_rows()
    return moments.audit_dropped(
        rows["messages"], rows["transcripts"], rows["audio_events"], rows["clips"],
        rows["duration_sec"], platform=_PLATFORM, channel=rows["channel"],
    )


def _premerge_spans() -> list[moments.Span]:
    """The pipeline up to (not including) un-chew, from the same real rows."""
    rows = _real_rows()
    cfg = moments.resolve_tunables(None, platform=_PLATFORM, channel=rows["channel"])
    bins = moments.build_bins(
        rows["messages"], rows["transcripts"], rows["audio_events"], rows["clips"],
        rows["duration_sec"],
    )
    scores = moments.score_bins(bins, cfg)
    kept, _refused, _seeds = moments._select_spans(bins, scores, moments.surprise_series(), cfg)
    return moments.link_by_rare_tokens(
        kept, bins, rows["duration_sec"], tuning=cfg
    )


_PAIR: tuple[moments.Span, moments.Span] | None = None


def _far_pair() -> tuple[moments.Span, moments.Span]:
    """Two spans the REAL detector kept, with a real silence over 90 s."""
    global _PAIR
    if _PAIR is not None:
        return _PAIR
    rows = _real_rows()
    spans = sorted(moments.detect_from_rows(
        rows["messages"], rows["transcripts"], rows["audio_events"], rows["clips"],
        rows["duration_sec"], platform=_PLATFORM, channel=rows["channel"],
    ), key=lambda s: s.start_sec)
    assert len(spans) >= 2, "the real broadcast must yield at least two moments"
    for earlier, later in zip(spans, spans[1:]):
        if later.start_sec - earlier.end_sec >= 90.0:
            _PAIR = (earlier, later)
            return _PAIR
    raise AssertionError(
        f"{_VID}: no consecutive kept span pair 90 s apart; "
        f"spans={[(s.start_sec, s.end_sec) for s in spans]}"
    )


def _thirty_apart() -> tuple[moments.Span, moments.Span]:
    """Re-time a REAL span so the gap is exactly 30 s (the boundary arm)."""
    earlier, later = _far_pair()
    width = later.end_sec - later.start_sec
    start = earlier.end_sec + 30.0
    shifted = dataclasses.replace(later, start_sec=start, end_sec=start + width)
    assert shifted.start_sec - earlier.end_sec == pytest.approx(30.0)
    return earlier, shifted


def _covered_bins(rows: Sequence[Any], n: int) -> bytearray:
    """Union of KEPT bins, excluding silences a continuity merge crossed.

    This is the report's rule from the consumer side: a merged row covers its
    parts, not the air between them. ``continuity_gaps`` is the only extra
    information needed, so a merge cannot manufacture seconds.
    """
    gaps = bytearray(n)
    for row in rows:
        evidence = row["evidence"]
        for lo_sec, hi_sec in evidence.get("continuity_gaps") or ():
            lo = max(0, int(round(lo_sec / moments.BIN_SEC)))
            hi = min(n, int(round(hi_sec / moments.BIN_SEC)))
            for i in range(lo, hi):
                gaps[i] = 1
    covered = bytearray(n)
    for row in rows:
        lo = max(0, int(round(row["start_sec"] / moments.BIN_SEC)))
        hi = min(n, int(round(row["end_sec"] / moments.BIN_SEC)))
        for i in range(lo, hi):
            covered[i] = 1
    for i in range(n):
        if gaps[i]:
            covered[i] = 0
    return covered


def test_two_real_spans_thirty_seconds_apart_merge_only_when_allowed():
    """Mutation: drop the gap test (or set the threshold to 0) and this fails."""
    earlier, later = _thirty_apart()
    merged, info = moments.merge_continuity([earlier, later], gap_sec=30.0)
    assert len(merged) == 1, (
        f"30 s gap did not merge: merged_from={info['merged_from']} "
        f"merged_into={info['merged_into']} gap_sec={info['gap_sec']}"
    )
    assert (info["merged_from"], info["merged_into"]) == (2, 1)
    assert merged[0].start_sec == earlier.start_sec
    assert merged[0].end_sec == later.end_sec
    assert merged[0].as_dict()["duration_sec"] == pytest.approx(
        later.end_sec - earlier.start_sec, abs=0.11
    )

    separate, refused = moments.merge_continuity([earlier, later], gap_sec=29.0)
    assert len(separate) == 2, (
        f"29 s threshold must refuse a 30 s gap: merged_from={refused['merged_from']} "
        f"merged_into={refused['merged_into']} gap_sec={refused['gap_sec']}"
    )

    default, descriptor = moments.merge_continuity([earlier, later])
    assert descriptor["gap_sec"] == moments.MOMENT_CONTINUITY_GAP_SEC
    assert len(default) == 1


def test_reasons_are_a_deduplicated_stable_union_and_evidence_is_aggregated():
    """Mutation: `sorted(set(...))` loses first-seen order; concat keeps dupes."""
    earlier, later = _thirty_apart()
    merged, info = moments.merge_continuity([earlier, later], gap_sec=30.0)
    assert len(merged) == 1, (
        f"merged_from={info['merged_from']} merged_into={info['merged_into']}"
    )
    expected: list[str] = []
    for span in (earlier, later):
        for reason in span.reasons:
            if reason not in expected:
                expected.append(reason)
    assert merged[0].reasons == expected
    assert len(expected) == len(set(expected))
    assert len(expected) < len(earlier.reasons) + len(later.reasons), (
        "the pair must share a reason, or deduplication cannot be observed"
    )

    evidence = merged[0].evidence
    layers = [e for m in (earlier, later) for e in moments._evidence_layers(m.evidence)]
    for key in moments._CONTINUITY_COUNT_KEYS:
        assert evidence[key] == sum(int(float(e.get(key) or 0)) for e in layers), key
    for key in moments._CONTINUITY_SCORE_KEYS:
        assert evidence[key] == pytest.approx(
            max((float(e.get(key) or 0.0) for e in layers), default=0.0)
        ), key


def test_covered_sec_is_still_the_union_of_kept_bins_and_counts_are_real():
    """Mutation: build `covered` from POST-merge rows; bridged seconds appear."""
    report = _audited()
    pre = _premerge_spans()
    before = report["continuity"]["merged_from"]
    after = report["continuity"]["merged_into"]
    assert before == len(pre), f"merged_from={before} != pre-merge spans={len(pre)}"
    assert before > after, (
        f"continuity disabled on {_VID}: merged_from={before} merged_into={after} "
        f"gap_sec={report['continuity']['gap_sec']}"
    )
    assert after == len(report["kept"]), (
        f"merged_into={after} != len(kept)={len(report['kept'])}"
    )

    n = int(math.ceil(_real_rows()["duration_sec"] / moments.BIN_SEC))
    raw_covered = bytearray(n)
    for span in pre:
        lo = max(0, int(round(span.start_sec / moments.BIN_SEC)))
        hi = min(n, int(round(span.end_sec / moments.BIN_SEC)))
        for i in range(lo, hi):
            raw_covered[i] = 1
    merged_covered = _covered_bins(report["kept"], n)
    assert sum(merged_covered) == sum(raw_covered), (
        f"a merge created seconds: before={sum(raw_covered)} after={sum(merged_covered)}"
    )
    assert report["summary"]["covered_sec"] == pytest.approx(
        moments.BIN_SEC * sum(raw_covered), abs=0.11
    )

    earlier, later = _thirty_apart()
    merged, info = moments.merge_continuity([earlier, later], gap_sec=30.0)
    assert len(merged) == 1, (
        f"merged_from={info['merged_from']} merged_into={info['merged_into']}"
    )
    before_rows = [earlier.as_dict(), later.as_dict()]
    after_rows = [merged[0].as_dict()]
    rows = before_rows + after_rows
    n = int(math.ceil((later.end_sec + 2.0) / moments.BIN_SEC))
    assert sum(_covered_bins(before_rows, n)) == sum(_covered_bins(after_rows, n)), (
        "the 30 s bridge became covered seconds"
    )
    naive = bytearray(n)
    for row in after_rows:
        for i in range(int(round(row["start_sec"])), int(round(row["end_sec"]))):
            naive[i] = 1
    assert sum(naive) - sum(_covered_bins(rows[2:], n)) >= 29, (
        "the gap must be recorded, not silently treated as kept audio"
    )


def test_every_merged_row_reports_duration_as_end_minus_start():
    """Mutation: keep the first member's width after merging."""
    for row in _audited()["kept"]:
        assert row["duration_sec"] == pytest.approx(
            row["end_sec"] - row["start_sec"], abs=0.11
        ), row


def test_the_report_is_byte_identical_on_two_real_replays():
    """Mutation: iterate a set when collecting reasons; order then drifts."""
    first = _audited()
    second = _audited()
    assert "continuity" in first
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


@given(
    gap=st.floats(min_value=0.0, max_value=600.0, allow_nan=False, allow_infinity=False),
    width=st.floats(min_value=20.0, max_value=600.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=20, deadline=None)
def test_arbitrary_gap_and_width_never_change_coverage_or_overlap(gap, width):
    """Property: un-chewing re-labels seconds, it never creates or overlaps them."""
    earlier, later = _far_pair()
    first = dataclasses.replace(earlier, start_sec=1000.0, end_sec=1000.0 + width)
    second = dataclasses.replace(
        later, start_sec=first.end_sec + gap, end_sec=first.end_sec + gap + width
    )
    n = int(math.ceil((second.end_sec + 2.0) / moments.BIN_SEC))
    before = sum(_covered_bins([first.as_dict(), second.as_dict()], n))
    merged, info = moments.merge_continuity([first, second])
    after = sum(_covered_bins([m.as_dict() for m in merged], n))
    assert after == before, (
        f"covered_sec changed: before={before} after={after} gap={gap} width={width} "
        f"merged_from={info['merged_from']} merged_into={info['merged_into']}"
    )
    for left, right in zip(merged, merged[1:]):
        assert left.end_sec <= right.start_sec + 1e-9, (
            f"overlapping spans: [{left.start_sec}, {left.end_sec}] "
            f"[{right.start_sec}, {right.end_sec}] gap={gap} width={width}"
        )
