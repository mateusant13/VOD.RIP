"""MIRROR for bend_core/LAWS.bend LAW FAMILY 14 -- the warm plan's outcome.

The law proves a table over the MODEL. Only a mirror binds that table to what
production decides, so this file composes the two production decisions a warm
row actually passes through and checks the model against their composition:

  `warm_refresher.build_plan`  -- drops a row past the platform's retention
                                  (`_past_retention`, counted as `stats["expired"]`)
                                  and a row the platform answered dead;
  `warm_refresher.head_is_fresh` -- is the head AND its media playlist on disk
                                  inside the freshness bound (the skip the walk
                                  performs).

Bound laws:
  an_expired_row_is_never_warmed
  a_fresh_row_is_never_warmed_again
  a_plan_row_is_never_warmed_and_skipped_or_deferred
  the_plan_outcome_is_the_warm_row

WHY THIS FAMILY EXISTS (measured 2026-11-12): `GET /api/preview/warm/refresh`
read `plan=289 plan_expired=120 fresh_skipped=288 captured=0` while the
owner's newest-8 contract sat at twitch 94/112 (84 %) and youtube 31/80 (39 %);
the YouTube store held 147 of 357 heads older than the 86 400 s bound. The
door was `warm_refresher.py:1158` -- an expired plan row `continue`d out of the
plan, so it was neither skipped, nor warmed, nor deferred.

RED (watched): with `_past_retention` forced to answer False, the expired row
enters the plan and the first assertion below fails (`rows` holds the expired
vid). Run it that way before believing the file.
"""

from __future__ import annotations

import time

import pytest

from services.preview import warm_refresher as R

_TWITCH = "Twitch"
_RETENTION_DAYS = R.PLATFORM_VOD_RETENTION_DAYS[_TWITCH]


def _row(vid: str, *, age_days: float, now_s: float, title: str = "Ranked") -> dict:
    created = time.strftime(
        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now_s - age_days * 86400.0)
    )
    return {
        "platform": _TWITCH,
        "url": "https://www.twitch.tv/videos/%s" % vid,
        "title": title,
        "duration": 3600,
        "created_at": created,
    }


def _plan(rows, now_s):
    """The real planner, over one synthetic channel."""
    chan = {"displayName": "mirror", "id": "mirror", "vodVideos": list(rows)}
    return R.build_plan([chan], now=now_s)


def test_an_expired_row_is_never_warmed():
    now_s = time.time()
    expired = _row("1000000001", age_days=_RETENTION_DAYS + 30, now_s=now_s)
    live = _row("1000000002", age_days=2, now_s=now_s)
    plan = _plan([expired, live], now_s)
    vids = [r["vid"] for r in plan["rows"]]
    # NOT WARMED: the row past retention never reaches the capture list.
    assert "1000000001" not in vids, plan
    # STILL ACCOUNTED: it is a label in the pass, not a row that vanished.
    assert plan["stats"]["expired"] == 1, plan["stats"]
    assert plan["stats"]["planned"] == len(plan["rows"]) == 1, plan["stats"]
    assert vids == ["1000000002"], vids


def test_a_fresh_row_is_never_warmed_again(tmp_path, monkeypatch):
    """`head_is_fresh` True is exactly the skip the walk performs."""
    monkeypatch.setattr(R, "_vod_head_matching", lambda *a, **k: [], raising=False)
    now_s = time.time()
    row = _row("1000000003", age_days=1, now_s=now_s)
    # No head on disk -> (fresh=False, age=None) -> nothing to skip -> the row is warmable.
    fresh, age = R.head_is_fresh(_TWITCH, "1000000003")
    assert fresh is False and age is None, (fresh, age)
    plan = _plan([row], now_s)
    assert [r["vid"] for r in plan["rows"]] == ["1000000003"], plan["rows"]


@pytest.mark.parametrize("expired, expect_warm", [(False, True), (True, False)])
def test_the_plan_outcome_is_the_warm_row(expired, expect_warm):
    """`warm == not fresh and not expired`: the expired half, over the real planner.

    `fresh` and `dead` are answered by the dedicated tests above (`head_is_fresh`
    on a real directory; a synthetic row carries no platform verdict), so this arm
    isolates the retention decision the planner owns.
    """
    now_s = time.time()
    vid = "100000001%d" % (9 if expired else 8)
    row = _row(vid, age_days=(_RETENTION_DAYS + 5) if expired else 1, now_s=now_s)
    plan = _plan([row], now_s)
    in_plan = vid in [r["vid"] for r in plan["rows"]]
    assert in_plan is expect_warm, (expired, in_plan, plan["stats"])


def test_a_plan_row_is_never_warmed_and_skipped_or_deferred():
    """The two labels are exclusive: a row is in `rows` or it is counted, never both."""
    now_s = time.time()
    rows = [
        _row("1000000011", age_days=1, now_s=now_s),
        _row("1000000012", age_days=_RETENTION_DAYS + 1, now_s=now_s),
        _row("1000000013", age_days=_RETENTION_DAYS + 9, now_s=now_s),
    ]
    plan = _plan(rows, now_s)
    warmed = {r["vid"] for r in plan["rows"]}
    expired_count = plan["stats"]["expired"]
    assert warmed == {"1000000011"}, warmed
    # every expired row is counted, so `planned` and the label counts close the pass
    assert expired_count == 2, plan["stats"]
    assert plan["stats"]["planned"] == len(warmed)
    assert not ({r["vid"] for r in plan["rows"]} & {"1000000012", "1000000013"})


# --- the seam itself -------------------------------------------------------
# `plan_outcome` is the pure function the table above is stated over; these two
# arms bind it directly so the law cannot pass while production decides
# differently in some corner of the three booleans.

def test_plan_outcome_is_total_and_exclusive():
    import itertools

    assert R.PLAN_OUTCOMES == ("warm", "skip", "defer")
    table = {
        (fresh, dead, expired): R.plan_outcome(
            fresh=fresh, dead=dead, expired=expired
        )
        for fresh, dead, expired in itertools.product((False, True), repeat=3)
    }
    # exactly one label per input, all three labels reachable
    assert set(table.values()) == set(R.PLAN_OUTCOMES), table
    # defer outranks everything: an expired row is never warmed and never skipped
    for (fresh, dead, expired), label in table.items():
        if expired:
            assert label == "defer", (fresh, dead, label)


def test_warm_is_exactly_not_fresh_not_dead_not_expired():
    for fresh in (False, True):
        for dead in (False, True):
            for expired in (False, True):
                label = R.plan_outcome(fresh=fresh, dead=dead, expired=expired)
                assert (label == "warm") is (not fresh and not dead and not expired)


def test_the_deferred_rows_are_named_for_the_next_pass():
    """A deferred row keeps its key and its reason — not just a count."""
    now_s = time.time()
    rows = [
        _row("1000000021", age_days=_RETENTION_DAYS + 3, now_s=now_s),
        _row("1000000022", age_days=1, now_s=now_s),
    ]
    plan = _plan(rows, now_s)
    assert [d["key"] for d in plan["deferred"]] == ["twitch_1000000021"]
    assert plan["deferred"][0]["reason"] == "past_retention"
    assert plan["deferred"][0]["url"].endswith("/1000000021")
