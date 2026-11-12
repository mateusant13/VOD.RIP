#!/usr/bin/env python3
"""MIRROR tests for LAW FAMILY 11 -- the plan's input is the page the grid serves.

The laws live in `bend_core/LAWS.bend` (claims) + `bend_core/PROOF.bend` (the
kernel's discharge); the negative control is `bend_core/NEGATIVE_INPUT.bend`.
A law proves a statement over the model; THIS file binds each one to the real
production function, on the owner's measured shape. The file name matters:
`tools/bend_verify.sh` scans `backend/tests/*law*.py` for the law names, so a
law with no arm here fails the gate (exit 7) instead of shipping unbound.

MEASURED 2026-11-10 (`runs/TC-20261110-warm-plan-freshness.md` §17.3, §18.1):
the plan overlapped the route's page-1 by 3 of 8 rows on `seeelbr` (saved list 2
days old, its YouTube tab answering HTTP 404) and 3 of 8 on `gaveta`. Applying
the route's own two steps to the archive index reproduced its page-1 exactly.

Every arm is offline: the index read, the platform fetch and the settings write
are the three injected seams (`index_rows`, `fetch`, `persist`).
"""
import datetime
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("VODRIP_NO_DAEMONS", "1")

from services.preview import warm_refresher as WR  # noqa: E402

DAY = 86400.0
NOW = 1_800_000_000.0  # fixed clock for the state stamps


@pytest.fixture(autouse=True)
def _scratch_state(tmp_path, monkeypatch):
    """State file goes to the test's own dir (never the owner's kd_preview)."""
    monkeypatch.setenv("VODRIP_VOD_WARM_STATE", str(tmp_path / "state.json"))


def _ytrow(vid: str, *, days_old=None, order=None):
    row = {
        "id": vid,
        "platform": "YouTube",
        "title": f"video {vid}",
        "duration": 600,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "content_kind": "video",
    }
    if days_old is not None:
        row["created_at"] = datetime.datetime.utcfromtimestamp(
            NOW - days_old * DAY
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    if order is not None:
        row["_list_order"] = order
    return row


def _capture_persist():
    written = []

    def persist(channels):
        written.append(json.loads(json.dumps(channels)))

    return written, persist


# --- the plan's input is the page the grid serves --------------------------
#
# MEASURED 2026-11-10 (`runs/TC-20261110-warm-plan-freshness.md` §17.3, §18.1):
# `plan_youtube_rows` reads `saved_channels[*].vodVideos`, ranked by the
# `_list_order` the lister wrote the last time THAT CHANNEL'S list was fetched.
# `GET /api/channel/videos` — the grid, the click and the Warm-8 contract —
# serves a different universe: the channel's rows from the ARCHIVE INDEX,
# filtered to the route's 14-day page window and ranked by DATE. Overlap of the
# plan with the route's page-1: `seeelbr` 3/8 (saved list 2 days old, its
# YouTube tab answering HTTP 404), `gaveta` 3/8. Applying the route's OWN two
# steps (`filter_videos_recent_or_all_by_platform` then `rank_youtube_rows`) to
# the index reproduced the route's page-1 EXACTLY, 8 of 8 on both.
#
# The seam these arms pin: the refresh is the I/O (the index read and the
# settings write), the plan stays the pure decision (`plan_youtube_rows`).

def _ytrow_now(vid: str, *, days_old=None, order=None):
    """A YouTube row dated against the REAL clock.

    `_ytrow` dates against `NOW`, which the route's 14-day page window compares
    to the real clock — a row "30 days old" at NOW=2027 is in the future there,
    so the window never drops it and an arm that claims to exercise the window
    would pass by construction.
    """
    row = _ytrow(vid, order=order)
    if days_old is not None:
        row["created_at"] = datetime.datetime.utcfromtimestamp(
            time.time() - days_old * DAY
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return row


def _index_row(vid: str, *, days_old=None, key="gaveta"):
    """An archive-index row (`services.archive_db.list_videos` shape)."""
    return {
        "video_id": vid,
        "platform": "youtube",
        "channel": key,
        "title": f"video {vid}",
        "kind": "video",
        "duration_sec": 600,
        "started_at": _ytrow_now(vid, days_old=days_old)["created_at"]
        if days_old is not None else None,
    }


def test_the_plan_input_is_the_page_the_grid_serves():
    """THE DEFECT: the plan ranked a stale client snapshot, so rows the grid
    serves were absent from it (and from the warm plan) for as long as the
    snapshot sat still.

    The repository's own two functions decide the page (`filter_videos_recent_or_
    all_by_platform`, `rank_youtube_rows`); this arm requires the plan's input to
    be built from the SAME universe (the index ∪ what is already saved) with the
    SAME window and the SAME key, so `plan_youtube_rows` takes the page the grid
    shows. The saved snapshot below is the pre-fix input: 8 dated rows, all
    outside the page window, ranked 1..8 — the exact shape that produced 3/8.

    BINDS: `the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it`
    (the union: the index-only DATED/UNDATED rows reach the plan) and
    `the_page_window_keeps_a_dated_row_exactly_inside_it` (the 40-day row is
    dropped while the undated rows survive).
    """
    # The route's page for this channel: 3 dated rows inside 14 days + 5 undated
    # (the flat tab returns no date at all), which is `seeelbr`'s and `gaveta`'s
    # measured shape. One dated row sits OUTSIDE the window and must not lead.
    index = [
        _index_row("DATED000001", days_old=1),
        _index_row("DATED000002", days_old=3),
        _index_row("DATED000003", days_old=5),
        _index_row("UNDATED0001"),
        _index_row("UNDATED0002"),
        _index_row("UNDATED0003"),
        _index_row("UNDATED0004"),
        _index_row("UNDATED0005"),
        _index_row("OLDROW00001", days_old=40),
    ]
    stale = [_ytrow_now(f"STALE{index:07d}", days_old=60 + index, order=index + 1)
             for index in range(8)]
    chan = {"id": "gav", "displayName": "gaveta", "youtubeSlug": "gaveta",
            "vodVideos": stale}
    written, persist = _capture_persist()

    summary = WR.refresh_youtube_plan_inputs(
        [chan], index_rows=lambda _chan: index, persist=persist,
    )
    assert summary["written"] == ["gav"], summary
    assert summary["rows"] == 8, summary
    updated = written[0][0]
    # The other platforms' rows are byte-identical: YouTube only.
    kinds = {str(r.get("platform")) for r in updated["vodVideos"]}
    assert kinds == {"YouTube"}, kinds

    plan = WR.plan_youtube_rows([updated], max_rows=WR.youtube_leg_row_cap([updated]))
    planned = [r["vid"] for r in plan]
    assert planned == [f"DATED00000{i}" for i in (1, 2, 3)] + [
        f"UNDATED000{i}" for i in (1, 2, 3, 4, 5)
    ], planned
    # A row the page window excludes does not hold a plan slot, even though the
    # stale snapshot carried it at rank 1.
    assert "OLDROW00001" not in planned and not any(
        v.startswith("STALE") for v in planned
    ), planned

    # NEGATIVE CONTROL, same data, pre-fix input: the stale snapshot's own rank
    # is what the plan reads today, and it shares NO row with the page.
    pre = [r["vid"] for r in WR.plan_youtube_rows([chan], max_rows=8)]
    assert not (set(pre) & set(planned)), pre


def test_a_row_the_index_holds_is_covered_even_when_the_snapshot_lost_it():
    """`seeelbr`'s shape: the YouTube tab answers HTTP 404, so the list refresh has
    written nothing for 2 days, while the archive index holds the rows the grid
    serves (212 of them, 8 undated). The plan must read the page anyway.

    BINDS: `the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it`
    at `in_index = True{}, in_saved = False{}` — the exact row the pre-fix
    reader dropped, and the whole of `seeelbr`'s page."""
    index = [_index_row("UNDATED0001"), _index_row("UNDATED0002")]
    chan = {"id": "see", "displayName": "seeelbr", "youtubeSlug": "seeelbr",
            "vodVideos": [_ytrow_now("STALE0000001", days_old=90, order=1)]}
    written, persist = _capture_persist()
    WR.refresh_youtube_plan_inputs(
        [chan], index_rows=lambda _chan: index, persist=persist,
    )
    plan = WR.plan_youtube_rows(written[0], max_rows=8)
    assert [r["vid"] for r in plan] == ["UNDATED0001", "UNDATED0002"], plan


def test_an_index_row_with_a_date_leads_a_snapshot_row_without_one():
    """The index is the route's own store; it is where a date comes from. A saved
    row that lost its date must not outrank the index's dated copy of itself.

    BINDS: `the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it`
    (one url, one row, whichever source can date it)."""
    index = [_index_row("DATED000001", days_old=2)]
    saved = [_ytrow_now("DATED000001"), _ytrow_now("UNDATED0001", order=1)]
    chan = {"id": "c", "displayName": "c", "youtubeSlug": "c", "vodVideos": saved}
    out = WR.youtube_plan_input(index, saved)
    assert [r["id"] for r in out] == ["DATED000001", "UNDATED0001"], out
    assert out[0]["created_at"] and out[0]["_list_order"] == 1


def test_a_channel_the_budget_deferred_is_first_in_line_and_named():
    """The 4-extract YouTube bound is CORRECT (a forced pass over 45 channels
    burned the shared limiter: 20 of 103 fetches refused, plan overlap FELL from
    38 to 12 of 103 rows). What was wrong is which channels spend it: the budget
    was groomed in SETTINGS order, before the oldest-first sort, so the four
    slots went to whoever sat first in the file — and the channels actually
    starved were never named.

    Fixed order: stalest first, and the deferred channels are REPORTED, so the
    next pass takes them first (their attempt stamp is untouched by a deferral).

    BINDS: `a_channel_is_pending_until_its_attempt_is_fresh` — a deferral is not
    an attempt, so the channel is still pending and the oldest-first sort puts it
    first; and the control below reproduces the pre-fix order (settings order
    wins), which is what made the deferral silent.
    """
    stamped = {}
    channels = []
    for i in range(10):
        cid = f"c{i}"
        channels.append({
            "id": cid, "displayName": cid, "youtubeSlug": f"yt{i}",
            "vodVideos": [_ytrow(f"ROW{i:08d}", days_old=30)],
        })
        # Settings order is the REVERSE of the staleness order: c0 is the freshest
        # stale channel, c9 the stalest. Grooming before sorting spends the four
        # slots on c0..c3, i.e. exactly the wrong four. Every stamp is past the
        # 30 min TTL, so all ten are candidates.
        stamped[f"{cid}|YouTube"] = NOW - 3600.0 - i * 60
    WR._save_state({"lists": dict(stamped)})

    fetched = []

    def fetch(plat, slug, limit):
        fetched.append(slug)
        return [_ytrow("FRESH" + slug[2:].zfill(7), days_old=0, order=1)]

    first = WR.refresh_channel_lists(
        channels, fetch=fetch, persist=lambda chans: None, now=NOW,
    )
    assert fetched == ["yt9", "yt8", "yt7", "yt6"], (
        f"the four slots must go to the stalest channels, got {fetched}"
    )
    assert sorted(first["deferred"]) == [f"c{i}|YouTube" for i in range(6)], (
        first["deferred"]
    )

    # The deferral is not a punishment: nothing was fetched, so nothing was
    # stamped, and the next call takes exactly the six that were left out.
    fetched.clear()
    WR.refresh_channel_lists(
        channels, fetch=fetch, persist=lambda chans: None, now=NOW + 1,
    )
    assert fetched == ["yt5", "yt4", "yt3", "yt2"], fetched

    # NEGATIVE CONTROL: the pre-fix grooming order — the ceiling spent in
    # SETTINGS order, before the oldest-first sort — picks the four FRESHEST
    # stale channels, i.e. exactly the wrong four, and stamps nothing for the
    # starved six. Same data, the ordering production used before the fix.
    pending_in_settings_order = [(cid, f"yt{i}") for i, cid in enumerate(f"c{i}" for i in range(10))]
    pre_fix = pending_in_settings_order[: WR.YOUTUBE_LIST_REFRESH_MAX_PER_PASS]
    assert [slug for _cid, slug in pre_fix] == ["yt0", "yt1", "yt2", "yt3"], pre_fix
    assert [slug for _cid, slug in pre_fix] != fetched[:4], (
        "the control must reproduce the defect: settings order is not the stalest order"
    )
