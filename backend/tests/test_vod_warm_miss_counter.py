"""§58.3 needed a denominator, not another console log.

The expand gesture warms the newest Twitch VOD on the row it reveals. When the row
carries no `vodVideos` yet, `pickChannelRowVodToWarm` returns null, no warm goes
out, and the click later pays the cold resolve (measured 313-328 ms `session_created`
instead of ~200 ms). That inference was the whole evidence: a module variable in the
browser and a `console.info` nobody aggregates.

These tests pin the wire, the split and the read:
  * the client's own event name is what increments the counter;
  * an empty row and a row with non-Twitch VODs are DIFFERENT causes;
  * an unparseable detail still counts (a total that drops events silently is the
    defect this section exists for);
  * `/api/health` carries the numbers, asserted through the ROUTE.
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import preview_timing as PT
from routers import system


@pytest.fixture(autouse=True)
def _reset():
    PT.__reset_vod_warm_misses_for_tests()
    yield
    PT.__reset_vod_warm_misses_for_tests()


def _miss(detail: str) -> None:
    PT.log_preview_timing(
        platform="twitch", surface="main", event="vod_warm_miss", detail=detail)


def test_an_empty_row_and_a_row_without_a_twitch_entry_are_different_causes():
    _miss("channel=abc vod_videos=0")
    _miss("channel=abc vod_videos=2")   # VODs present, none warmable
    counters = PT.vod_warm_miss_counters()

    assert counters["vod_warm_misses"] == 2
    assert counters["vod_warm_misses_empty_row"] == 1
    assert counters["vod_warm_misses_no_twitch_entry"] == 1
    assert counters["vod_warm_misses_last_channel"] == "abc"


def test_an_unparseable_detail_still_counts():
    _miss("garbage")
    counters = PT.vod_warm_miss_counters()
    assert counters["vod_warm_misses"] == 1
    assert counters["vod_warm_misses_empty_row"] == 0
    assert counters["vod_warm_misses_no_twitch_entry"] == 0


def test_other_events_never_inflate_the_counter():
    PT.log_preview_timing(platform="twitch", surface="main", event="click_to_open", open_ms=42)
    PT.log_preview_timing(platform="twitch", surface="main", event="first_playable", open_ms=99)
    assert PT.vod_warm_miss_counters()["vod_warm_misses"] == 0


def test_the_health_route_carries_the_counters():
    _miss("channel=xyz vod_videos=0")
    payload = asyncio.run(system.health())

    assert payload["vod_warm_misses"] == 1
    assert payload["vod_warm_misses_empty_row"] == 1
    assert payload["vod_warm_misses_last_channel"] == "xyz"


def test_health_survives_a_broken_counter(monkeypatch):
    def _boom():
        raise RuntimeError("counter exploded")

    monkeypatch.setattr(PT, "vod_warm_miss_counters", _boom)
    payload = asyncio.run(system.health())     # must not raise
    assert "vod_warm_misses" not in payload
    # A broken counter must be DISTINGUISHABLE from "no misses yet": before this,
    # both produced a payload with the fields simply absent, so a broken counter
    # read as a healthy zero (found by the mandated review of §67, 2026-10-28).
    assert "counter exploded" in payload.get("vod_warm_misses_error", "")
    assert payload["vod_warm_misses_error"].startswith("RuntimeError:")
