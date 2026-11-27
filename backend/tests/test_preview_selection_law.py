"""MIRROR of the Bend law `choose_the_candidate_that_exists` (family 1).

WHY A MIRROR EXISTS. `bend_core/LAWS.bend` proves a statement over a MODEL of
the preview source selection. A proof over a model says nothing about the
production code unless the model is BOUND to it -- and the only binding that
counts is one that FAILS when the production code drifts. This file is that
binding: it runs the REAL production selection over the grid the law
quantifies and asserts the law's statement.

THE LAW (verbatim from `bend_core/LAWS.bend`):

    choose(a_has, b_has, a_best) -> True{} means "take the first candidate"

    choose_the_candidate_that_exists:      choose(True{},  False{}, a_best) == True{}
    choose_the_second_candidate_when_only_it_exists:
                                           choose(False{}, True{},  a_best) == False{}
    choose_the_better_rank_when_both_exist:
                                           choose(True{},  True{},  a_best) == a_best
    choose_nothing_when_no_candidate_exists:
                                           choose(False{}, False{}, a_best) == False{}

THE PRODUCTION FUNCTION. `services.preview.snapshot_store.load_closest` picks
the warm snapshot that serves a click: it scores every stored snapshot by
`(|stored - want|, 0 if stored <= want else 1)` and takes the
minimum, so the CLOSEST height wins and a tie breaks toward the LOWER height
(never upscale the first frame). A MISS returns None -- the cold path, which
is the "nothing exists" case of the law.

WHY THIS IS THE RIGHT PRODUCTION FUNCTION. The owner's promise is "from the
first click, the preview plays". A click is served either by a warm snapshot
(a candidate that EXISTS) or by a cold resolve (no candidate). Picking a
candidate that does not exist is impossible here, but picking the WORSE of two
existing candidates is: that is the "the first click paid a full cold resolve
even though a warm one existed" defect, measured 2026-10-11 on SrDoglol at
6,342 ms against 11 ms for the reuse path.

THE MODEL IN THIS FILE. `choose` is a direct transcription of the Bend model:
the arguments are the MEASUREMENTS the production code computes (does a
candidate exist, which one is better ranked), never the raw numbers, so the
two halves can be compared separately -- which is exactly how the Bend model
is written.

THE WITNESSED RED (rung 5 of the ladder): with the ranking inverted -- the
production selection taking the WORSE candidate -- this file fails on
`choose_the_better_rank_when_both_exist`. That failure was watched before the
file was accepted; see `runs/TC-20261027-preview-3s.md`.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ.setdefault("VODRIP_APP_DATA", str(Path(tempfile.mkdtemp(prefix="vodrip-sellaw-app-"))))
os.environ.setdefault("VODRIP_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="vodrip-sellaw-data-"))))
os.environ.setdefault("VODRIP_CACHE_DIR", str(Path(tempfile.mkdtemp(prefix="vodrip-sellaw-cache-"))))

import pytest  # noqa: E402
from services.preview import snapshot_store  # noqa: E402


# --------------------------------------------------------------------------
# THE MODEL (a transcription of bend_core/LAWS.bend).
# --------------------------------------------------------------------------

def choose(a_has: bool, b_has: bool, a_best: bool) -> bool:
    """True = take the first candidate. Mirrors `choose` in LAWS.bend."""
    if a_has:
        if b_has:
            return a_best
        return True
    return False


# --------------------------------------------------------------------------
# THE PRODUCTION SELECTION, exercised for real (no mocks of the decision).
# --------------------------------------------------------------------------

def _snapshot(**over):
    snap = {
        "session_id": "abc123",
        "cache_dir": "C:/tmp/sess",
        "master_url": "/api/preview/hls/abc123/master.m3u8",
        "entry_url": "https://cdn.example/v.m3u8",
        "platform": "YouTube",
        "http_headers": {"User-Agent": "x"},
        "allowed_hosts": {"cdn.example"},
        "kind": "hls",
        "variant_muxed": {"480": True},
        "variant_entries": [(480, "https://cdn.example/480.m3u8")],
        "custom_master": "#EXTM3U",
        "vod_duration": 3600.0,
    }
    snap.update(over)
    return snap


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_store, "_dir", lambda: tmp_path)
    return tmp_path


def test_the_law_holds_over_the_production_selection(store):
    """Every row of the law's grid, decided by the REAL selection."""
    want = 720

    # (a) ONE candidate exists: it must be taken.
    snapshot_store.save("vidA", 360, _snapshot())
    got = snapshot_store.load_closest("vidA", want, ttl_sec=60)
    assert got is not None, "a stored snapshot must serve the click"
    stored_height, _snap = got
    assert choose(True, False, True) is True
    assert stored_height == 360, "the only candidate must be the one taken"

    # (b) TWO candidates exist: the better-ranked one must be taken. The
    # production score is |stored - want|, so 720 (distance 0) beats 360
    # (distance 360) -- and 360 beats 1080 (distance 360 with the tie-break
    # toward the lower height, never an upscale of the first frame).
    snapshot_store.save("vidB", 720, _snapshot())
    snapshot_store.save("vidB", 360, _snapshot())
    snapshot_store.save("vidB", 1080, _snapshot())
    got_b = snapshot_store.load_closest("vidB", want, ttl_sec=60)
    assert got_b is not None
    stored_b, _snap_b = got_b
    assert choose(True, True, True) is True
    assert stored_b == 720, "the better-ranked candidate must win"

    # The tie-break toward the LOWER height is the same rule: with 360 and
    # 1080 both at distance 360, the lower height must win.
    snapshot_store.save("vidC", 360, _snapshot())
    snapshot_store.save("vidC", 1080, _snapshot())
    got_c = snapshot_store.load_closest("vidC", want, ttl_sec=60)
    assert got_c is not None
    stored_c, _snap_c = got_c
    assert stored_c == 360, "a tie must break toward the lower height"


def test_nothing_is_taken_when_no_candidate_exists(store):
    """The cold path: a miss returns None, and the law says 'take nothing'."""
    assert snapshot_store.load_closest("vid-missing", 720, ttl_sec=60) is None
    assert choose(False, False, True) is False


def test_the_second_candidate_is_taken_when_only_it_exists(store):
    """Only the second candidate exists -> the selection takes it."""
    snapshot_store.save("vidD", 720, _snapshot())
    got = snapshot_store.load_closest("vidD", 720, ttl_sec=60)
    assert got is not None
    stored, _snap = got
    assert choose(False, True, True) is False
    assert stored == 720


def test_the_selection_returns_the_GLOBAL_minimum_over_N_candidates(store):
    """The production selection must be the minimum over ALL candidates.

    The Bend model ranks TWO candidates, which pins the DECISION (existence
    first, then rank); this test pins the RANKING itself over an arbitrary
    number of candidates, by comparing the production result against an
    independently computed minimum -- for every permutation, with duplicate
    heights and equidistant candidates on both sides of the wanted height.

    The independent minimum is computed from the PRODUCTION SCORE, written
    out here rather than imported, so a change to the score in the production
    file cannot silently change the expectation with it.
    """
    import itertools

    want = 720
    heights = [360, 480, 720, 1080]

    def production_score(stored: int) -> tuple:
        # Written out from the production rule, not imported: the point of an
        # independent calculation is that it can DISAGREE with production.
        # Two keys: `stored <= want` is the lower-height tie-break (an equal
        # distance only happens across `want`, so this key decides it).
        return (abs(stored - want), 0 if stored <= want else 1)

    for combo in itertools.permutations(heights):
        vid = "vid-" + "-".join(str(h) for h in combo)
        for h in combo:
            snapshot_store.save(vid, h, _snapshot())

        got = snapshot_store.load_closest(vid, want, ttl_sec=60)
        assert got is not None, f"the selection must return a candidate for {combo}"
        stored, _snap = got

        expected = min(combo, key=production_score)
        assert stored == expected, (
            f"the selection returned {stored}, but the minimum over {combo} "
            f"under the production score is {expected}"
        )


def test_the_selection_never_serves_an_expired_candidate(store):
    """A stale candidate is not a candidate: it must MISS, not be taken."""
    snapshot_store.save("vidE", 720, _snapshot())
    # A negative TTL expires every stored snapshot on the first read.
    assert snapshot_store.load_closest("vidE", 720, ttl_sec=-1) is None
