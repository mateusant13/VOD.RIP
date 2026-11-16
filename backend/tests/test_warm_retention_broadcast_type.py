"""A PERMANENT Twitch row is never refused by the broadcast retention clock.

WHY THIS FILE EXISTS (measured 2026-11-16). The top-8 census counted 64 Twitch
rows as `past_retention` and therefore NOT a warm gap. A direct
`get_vod_playback_sync` on all 64 answered **22 plays / 42 dead**, and the split
was the row's `broadcastType`: every playable row was `HIGHLIGHT` (141 d to
3 403 d old), every dead row `ARCHIVE` or refused by the meta query. Twitch's
60-day window deletes recorded BROADCASTS; a highlight is kept until the
broadcaster removes it. The planner applied the clock to every row whose
`content_kind` said "vod", i.e. to all three types.

The second half of the same defect: `_fetch_vod_list` projected the Twitch list
WITHOUT `broadcast_type`, so the refreshed list — the list `build_plan` reads —
could not tell a highlight from an archive at all. Production evidence: 0 of
1 362 saved Twitch rows carried the key while `/api/channel/videos` answered
`broadcast_type: "HIGHLIGHT"` for the same ids.

RED (watched): with the `PERMANENT_TWITCH_BROADCAST_TYPES` branch removed from
`_past_retention`, `test_a_permanent_highlight_is_never_expired` fails because
the row lands in `deferred` instead of `rows`.
"""

from __future__ import annotations

import time

from services.preview import warm_refresher as R

_TWITCH = "Twitch"
_RETENTION_DAYS = R.PLATFORM_VOD_RETENTION_DAYS[_TWITCH]


def _row(vid: str, *, age_days: float, now_s: float, btype=None) -> dict:
    created = time.strftime(
        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now_s - age_days * 86400.0)
    )
    row = {
        "platform": _TWITCH,
        "url": "https://www.twitch.tv/videos/%s" % vid,
        "title": "Measured",
        "duration": 1800,
        "created_at": created,
        "content_kind": "vod",
    }
    if btype is not None:
        row["broadcast_type"] = btype
    return row


def _plan(rows, now_s):
    return R.build_plan([{"displayName": "mirror", "id": "mirror", "vodVideos": list(rows)}], now=now_s)


def test_a_permanent_highlight_is_never_expired():
    """A HIGHLIGHT older than the 60 d window stays planned (it still plays)."""
    now_s = time.time()
    rows = [
        # 2 374 d old and playable upstream on this box (`astrallixs` 623332436).
        _row("623332436", age_days=2374.0, now_s=now_s, btype="HIGHLIGHT"),
        # An ARCHIVE past the window is the platform's own "gone".
        _row("2840947364", age_days=_RETENTION_DAYS + 5, now_s=now_s, btype="ARCHIVE"),
        # Typed UPLOAD is permanent too.
        _row("161291434", age_days=_RETENTION_DAYS + 5, now_s=now_s, btype="UPLOAD"),
        # An ABSENT type keeps the refusal: the date alone must not guess.
        _row("9999999999", age_days=_RETENTION_DAYS + 5, now_s=now_s),
    ]
    plan = _plan(rows, now_s)
    planned = [r["vid"] for r in plan["rows"]]
    deferred = [d["vid"] for d in plan["deferred"]]

    # Newest first: the 65 d UPLOAD outranks the 2 374 d HIGHLIGHT.
    assert planned == ["161291434", "623332436"], (planned, plan["stats"])
    assert sorted(deferred) == ["2840947364", "9999999999"], (deferred, plan["stats"])
    assert plan["stats"]["expired"] == 2, plan["stats"]


def test_a_recent_highlight_is_unaffected_by_the_exemption():
    """Negative arm: the exemption must not make a fresh row skip the clock."""
    now_s = time.time()
    fresh = _row("2928960369", age_days=1, now_s=now_s, btype="HIGHLIGHT")
    plan = _plan([fresh], now_s)
    assert [r["vid"] for r in plan["rows"]] == ["2928960369"], plan
    assert plan["stats"]["expired"] == 0, plan["stats"]
