"""A person's metadata lookup must not queue behind the background budget.

MEASURED 2026-11-09 (DM dm-c0abb0e5aebbaeae51f6, lane w1A:p1, 10 back-to-back
POSTs to /api/download/video against an idle queue):

    #0..#4  1021 1470 1777 2163 2473 ms   (fast)
    #5      4977 ms   (+2.50 s)
    #6      5317 ms
    #7      7833 ms   (+2.52 s)
    #9     10648 ms   (+2.51 s)

Three stalls of exactly `_QUEUE_META_TIMEOUT_SEC` (routers/downloads.py:49 =
2.5 s). The POSTs carried no title/channel, so each one called
`fetch_queue_meta` -> `twitch_gql_service.get_video_info_sync`, which called
`_gql_request` with the DEFAULT source "auto". A burst drains the AUTO pool,
`_governor_admit` then sleeps the caller for the pool's wait, and
`asyncio.wait_for(..., timeout=2.5)` cancels it — the submission pays 2.5 s and
gets no metadata at all.

The two properties below are the fix: a user-tagged draw is never paced, and
the single-video/single-clip readers are user work by default (they are what a
person is waiting on), so a burst costs the network, not the budget.
"""

import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import twitch_gql_service as gql  # noqa: E402


class _Decision:
    def __init__(self, allowed: bool, source: str, wait_s: float) -> None:
        self.allowed = allowed
        self.source = source
        self.wait_s = wait_s


def test_a_user_draw_is_never_paced_but_a_background_draw_is(monkeypatch):
    slept: list[float] = []

    def _fake_acquire(platform: str, source: str = "auto", *, kind=None):
        # The pool is DRY; the source the caller named decides what happens.
        return _Decision(allowed=False, source=source, wait_s=12.0)

    monkeypatch.setattr(gql, "acquire", _fake_acquire, raising=True)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s), raising=True)

    gql._governor_admit("user", "gql")
    assert slept == [], "a user-tagged call must not sleep behind a dry AUTO pool"

    gql._governor_admit("auto", "gql")
    assert slept == [12.0], slept


@pytest.mark.parametrize(
    "call",
    [
        lambda: gql.get_video_info_sync("https://www.twitch.tv/videos/2542915422"),
        lambda: gql.get_clip_info_sync("https://clips.twitch.tv/SomeSlug"),
    ],
)
def test_the_single_item_readers_draw_the_user_pool(call, monkeypatch):
    """The queue-metadata path must arrive tagged "user" WITHOUT the caller
    remembering to pass it — a default is the only version of this that cannot
    be forgotten at a new call site."""
    seen: list[str] = []

    def _fake_gql_request(query, variables, *, source="auto", timeout=20.0):
        seen.append(source)
        return {"video": None, "clip": None}

    monkeypatch.setattr(gql, "_gql_request", _fake_gql_request, raising=True)
    with pytest.raises(RuntimeError):
        # Both readers raise when the node is missing; the tag is what is
        # under test, and it was recorded before the raise.
        call()
    assert seen == ["user"], seen
