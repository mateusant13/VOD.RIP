"""The warm plan collapses NOTHING that a click can reach — only an exact copy.

MEASURED 2026-11-10 (`gaules`, from the owner's own settings): six Twitch rows
carry the identical title "RERUN: Lobby do Alastro! - !socio - Siga" and three of
them read 172799 / 172798 / 172796 s, i.e. within 5 s of each other. The old
title+duration predicate called all three the same broadcast, so `build_plan`
planned ONE of them and left the other two CLICKABLE grid rows cold for good —
measured as `ready=False` in `runs/warm-coverage-now.json` while their twins
answered `ready=True`.

MEASURED 2026-11-12 (`xqc`, `jb_sniper`, `guiven`): the SAME predicate also
collapsed a stream published on Twitch AND Kick into its Twitch row. A warm is
keyed by (platform, id) — `vod_head` stores `twitch_2926188923` and
`kick_b054e4a9-…` as different files — so `xqc`'s five NEWEST Kick rows
(740b79a4 / c8b334f5 / 6398d731 / 11140899 / 025962f7) left the plan in favour
of older rows, and `/api/preview/warm/status` answered 3/8 on that channel's
Kick newest-8 while the Twitch twins were warm. The plan's `deduped=13` named
exactly the ten cold rows the contract measurement counted.

So: two rows of one platform are two different videos by construction, and a
cross-platform pair is two different CACHES. Only the same (platform, id) — one
video saved on two channels — is a duplicate now.
"""

from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.warm_refresher import build_plan  # noqa: E402

GAULES_TITLE = "RERUN: Lobby do Alastro! - !socio - Siga"


def _twitch(vid: str, duration: float, created: str) -> dict:
    return {
        "platform": "Twitch",
        "id": vid,
        "url": f"https://www.twitch.tv/videos/{vid}",
        "title": GAULES_TITLE,
        "duration": duration,
        "created_at": created,
        "content_kind": "vod",
    }


def _kick(vid: str, duration: float, created: str) -> dict:
    return {
        "platform": "Kick",
        "id": vid,
        "url": f"https://kick.com/titiltei/videos/{vid}",
        "title": GAULES_TITLE,
        "duration": duration,
        "created_at": created,
        "content_kind": "vod",
    }


def test_two_rows_of_one_platform_are_never_deduped():
    """`gaules` 2921302210 / 2917403174 / 2915577131 — three separate re-runs."""
    rows = [
        _twitch("2921302210", 172799, "2026-11-06T18:00:22Z"),
        _twitch("2917403174", 172798, "2026-11-02T07:34:27Z"),
        _twitch("2915577131", 172796, "2026-10-31T07:34:27Z"),
    ]
    plan = build_plan([{"displayName": "gaules", "vodVideos": rows}])

    assert sorted(r["vid"] for r in plan["rows"]) == sorted(
        ["2921302210", "2917403174", "2915577131"]
    )
    assert plan["stats"]["deduped"] == 0


def test_a_cross_platform_copy_is_planned_on_both_platforms():
    """The owner's contract is the newest eight of EVERY (channel, platform).

    The Kick row is a second CLICKABLE row with its own head store, so collapsing
    it into the Twitch row is exactly what left `xqc` Kick at 3/8.
    """
    rows = [
        _twitch("2921302210", 172799, "2026-11-06T18:00:22Z"),
        _kick("a2ff047a-ec53-454c-8ae3-f4f57000dfca", 172802, "2026-11-06T10:00:00Z"),
    ]
    plan = build_plan([{"displayName": "titiltei", "vodVideos": rows}])

    assert sorted(r["key"] for r in plan["rows"]) == sorted(
        [
            "twitch_2921302210",
            "kick_a2ff047a-ec53-454c-8ae3-f4f57000dfca",
        ]
    )
    assert plan["stats"]["deduped"] == 0
    assert plan["stats"]["candidates"] == {"Twitch": 1, "Kick": 1}


def test_the_same_video_saved_on_two_channels_is_deduped_once():
    """One head serves both rows: the key, not the title, is the identity."""
    row = _twitch("2921302210", 172799, "2026-11-06T18:00:22Z")
    plan = build_plan(
        [
            {"displayName": "gaules", "vodVideos": [dict(row)]},
            {"displayName": "gaules-alt", "vodVideos": [dict(row)]},
        ]
    )

    assert [r["vid"] for r in plan["rows"]] == ["2921302210"]
    assert plan["stats"]["deduped"] == 1


def test_every_candidate_row_gets_exactly_one_label():
    """The plan's accounting closes: rows seen == the sum of the label counts.

    This is the invariant that used to fail silently — 120 rows a pass left the
    plan through a bare `continue` and appeared in no bucket but `expired`.
    """
    rows = [
        _twitch("2921302210", 3600, "2026-11-06T18:00:22Z"),
        _twitch("2917403174", 3600, "2026-11-02T07:34:27Z"),
        _twitch("2900000001", 3600, "2025-01-02T07:34:27Z"),  # past 60 d retention
        {"platform": "Twitch", "url": "", "content_kind": "vod"},  # not warmable
        {"platform": "Twitch", "url": "not a url", "content_kind": "vod"},
    ]
    plan = build_plan([{"displayName": "gaules", "vodVideos": rows}])
    stats = plan["stats"]

    accounted = (
        stats["planned"]
        + stats["expired"]
        + stats["deduped"]
        + stats["in_progress"]
        + stats["unsupported"]
        + stats["skipped"]
        + stats["beyond_rank"]
    )
    assert accounted == stats["rows"] == 5, stats
    assert stats["expired"] == 1, stats
    assert len(plan["deferred"]) == 1, plan["deferred"]
    assert plan["deferred"][0]["key"] == "twitch_2900000001"
    assert plan["deferred"][0]["reason"] == "past_retention"
    # a deferred row is NEVER in the capture list
    assert "2900000001" not in [r["vid"] for r in plan["rows"]]


def test_plan_order_is_rank_major_then_newest_first():
    """Every channel's newest row before any channel's second row.

    `run_pass` stops at `PASS_BUDGET_SEC`; channel-major order starved the tail
    of the plan (measured 2026-11-12: 306 rows at 2-21 s a capture is 15+ min of
    tokens, so the last channels in the settings were never reached).
    """
    a = [_twitch("1000000001", 3600, "2026-11-06T18:00:00Z"),
         _twitch("1000000002", 3600, "2026-11-05T18:00:00Z")]
    b = [_twitch("2000000001", 3600, "2026-11-04T18:00:00Z"),
         _twitch("2000000002", 3600, "2026-11-03T18:00:00Z")]
    plan = build_plan(
        [
            {"displayName": "a", "vodVideos": a},
            {"displayName": "b", "vodVideos": b},
        ]
    )

    assert [r["vid"] for r in plan["rows"]] == [
        "1000000001",
        "2000000001",
        "1000000002",
        "2000000002",
    ]
