"""Mirror of LAW FAMILY 19: the hover warm covers every warmable row.

The law (`bend_core/LAWS.bend`) says the decision is
`and(can_head, is_row)` -- the platform's NAME is never part of it. The defect it
pins, measured 2026-11-15 on the owner's box: `POST /api/preview/warm` answered a
Twitch VOD with `{warmed: false, reason: "not_youtube"}`, so the gesture that is
supposed to make the top-8 warm did nothing for two of the three platforms and
the census read 478/524.

This file binds that law to the REAL route decision: it drives
`routers.preview.preview_warm` and asserts that a Twitch row and a Kick row are
queued, while a row that is not media is still refused. The negative arm proves
the mirror can fail: it patches the platform detector so the guard's old
behaviour returns, and the same assertions must then break.
"""

import asyncio
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from routers import preview as preview_router  # noqa: E402


class _Req:
    def __init__(self, url, prefer_height=360, full_mux=False):
        self.url = url
        self.prefer_height = prefer_height
        self.full_mux = full_mux


@pytest.fixture()
def queued(monkeypatch):
    """Capture what the route submits instead of running a real warm."""
    calls = []

    class _Exec:
        def submit(self, fn, *a, **kw):
            calls.append((fn, a, kw))
            return None

    import deps

    monkeypatch.setattr(deps, "INFO_EXECUTOR", _Exec(), raising=False)
    # THE HOVER WARM RUNS ON THE GESTURE POOL (2026-11-15): the route submits
    # `_warm_vod` to `GESTURE_WARM_EXECUTOR`, not `INFO_EXECUTOR`, because a
    # startup wave on the shared pool queued hover warms for minutes. Both are
    # stubbed so this mirror keeps testing the DECISION and not a pool choice.
    monkeypatch.setattr(deps, "GESTURE_WARM_EXECUTOR", _Exec(), raising=False)
    # The route builds a strong reference to the disk fact; a stub keeps this
    # test off the filesystem (the law is about the DECISION, not the disk).
    monkeypatch.setattr(
        preview_router, "warm_session_available", lambda *a, **kw: False,
        raising=False,
    )
    return calls


def _drive(url):
    return asyncio.run(preview_router.preview_warm(_Req(url)))


def test_a_twitch_vod_row_is_warmed(queued):
    """law a_twitch_row_is_warmed -- Twitch is not a refusal reason."""
    out = _drive("https://www.twitch.tv/videos/2864639085")
    assert out["warmed"] is True, f"Twitch VOD was refused: {out}"
    assert out["reason"] == "vod", out
    assert len(queued) == 1, "the head warm was never queued"


def test_a_kick_vod_row_is_warmed(queued):
    """law a_kick_row_is_warmed -- Kick VODs take the same generic head warm."""
    out = _drive(
        "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1"
    )
    assert out["warmed"] is True, f"Kick VOD was refused: {out}"
    assert out["reason"] == "vod", out
    assert len(queued) == 1, "the head warm was never queued"


def test_the_hover_warm_never_fires_without_a_row(queued):
    """law the_hover_warm_never_fires_without_a_row -- an empty URL is refused."""
    out = _drive("")
    assert out["warmed"] is False
    assert out["reason"] == "empty"
    assert queued == [], "a warm was queued for an empty URL"


def test_the_mirror_fails_when_the_platform_whitelist_returns(queued, monkeypatch):
    """NEGATIVE ARM: re-pin the mutant and the same assertions must break.

    `preview_warm` imports `detect_platform` INSIDE the function (line 562), so the
    mutant must be installed on `services.ytdlp_service` — patching the router's
    module attribute is invisible to a local import, which is exactly the kind of
    green that a negative arm exists to catch.
    """
    import services.ytdlp_service as ytdlp_service

    real_detect = ytdlp_service.detect_platform

    def whitelist_only(url):
        # The shipped pre-2026-11-15 guard: only YouTube is a warmable platform,
        # so Twitch/Kick read as "not YouTube" and every VOD row is refused.
        return "YouTube" if real_detect(url) == "YouTube" else "Other"

    monkeypatch.setattr(ytdlp_service, "detect_platform", whitelist_only)
    out = _drive("https://www.twitch.tv/videos/2864639085")
    assert out["warmed"] is False, (
        "the mirror cannot see the platform whitelist: it reported a warm for a "
        f"row the mutant refuses ({out})"
    )


def test_a_youtube_row_is_warmed(queued):
    """law a_youtube_row_is_warmed -- the arm that already worked, pinned.

    A fix for the two platforms that were refused must not regress the one that
    was not: a YouTube VOD row still takes the head warm.
    """
    out = _drive("https://www.youtube.com/watch?v=aqz-KE-bpKQ")
    assert out["warmed"] is True, f"YouTube VOD stopped warming: {out}"


def test_the_hover_warm_is_the_capability_and_the_row(queued):
    """law the_hover_warm_is_the_capability_and_the_row -- the extensional pin.

    The answer is `and(can_head, is_row)` over ALL platforms, so the same row on
    each of the three platforms answers the SAME thing. A platform whitelist (the
    defect) would answer differently per platform, and this arm is what makes that
    difference visible at the route.
    """
    answers = {}
    for name, url in (
        ("youtube", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"),
        ("twitch", "https://www.twitch.tv/videos/2864639085"),
        ("kick", "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1"),
    ):
        answers[name] = _drive(url)["warmed"]
    assert set(answers.values()) == {True}, (
        f"the warm is not platform-generic: {answers}"
    )
