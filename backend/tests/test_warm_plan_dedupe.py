"""The warm plan dedupes CROSS-PLATFORM copies only — never two rows of one site.

MEASURED 2026-11-10 (`gaules`, from the owner's own settings): six Twitch rows
carry the identical title "RERUN: Lobby do Alastro! - !socio - Siga" and three of
them read 172799 / 172798 / 172796 s, i.e. within the 5 s
`WARM_DEDUPE_DURATION_FINGERPRINT_SEC`. `same_warm_stream` called all three the
same broadcast, so `build_plan` planned ONE of them and left the other two
CLICKABLE grid rows cold for good — measured as `ready=False` in
`runs/warm-coverage-now.json` while their twins answered `ready=True`.

Two rows of one platform are two different videos by construction (different ids,
both shown in the grid); only a row on a DIFFERENT platform can be the same
stream re-published. These arms run the production planner and the production
predicate, not a copy of them.
"""

from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.warm_refresher import build_plan, same_warm_stream  # noqa: E402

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

    assert [r["vid"] for r in plan["rows"]] == [
        "2921302210",
        "2917403174",
        "2915577131",
    ]
    assert plan["stats"]["deduped"] == 0


def test_a_cross_platform_copy_is_still_deduped():
    """The same stream on Twitch and Kick is still warmed once (Twitch first)."""
    rows = [
        _twitch("2921302210", 172799, "2026-11-06T18:00:22Z"),
        _kick("a2ff047a-ec53-454c-8ae3-f4f57000dfca", 172802, "2026-11-06T10:00:00Z"),
    ]
    plan = build_plan([{"displayName": "titiltei", "vodVideos": rows}])

    assert [r["vid"] for r in plan["rows"]] == ["2921302210"]
    assert plan["stats"]["deduped"] == 1


def test_same_warm_stream_is_false_within_one_platform():
    base = _twitch("2921302210", 172799, "2026-11-06T18:00:22Z")

    assert same_warm_stream(base, _twitch("2917403174", 172798, "2026-11-02T07:34:27Z")) is False
    assert same_warm_stream(base, _kick("a2ff047a", 172798, "2026-11-06T10:00:00Z")) is True
