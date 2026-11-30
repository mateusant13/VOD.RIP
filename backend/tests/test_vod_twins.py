"""Cross-platform VOD twins: default expands, explicit filter removes.

Owner order 2026-11-30: when a VOD is found on one platform, the SAME broadcast
on every other platform must be used automatically. Cellbit broadcasts on
Twitch and YouTube at the same time; a default command must never report only
one of them. Forcing one platform is an explicit, ledgered refusal of the rest.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import vod_twins  # noqa: E402


def _video(platform, video_id, channel, start, duration=7200.0, title="Cellbit live"):
    return {
        "platform": platform,
        "video_id": video_id,
        "channel": channel,
        "title": title,
        "started_at": start,
        "ended_at": "",
        "duration_sec": duration,
        "canonical_key": "",
        "content_sha256": "",
    }


@pytest.fixture
def videos():
    # Same personality, different slug suffixes, overlapping wall windows.
    return [
        _video("twitch", "tw-1", "cellbit", "2026-11-28T12:00:00Z"),
        _video("youtube", "yt-1", "CellbitLives", "2026-11-28T12:05:00Z"),
        _video("kick", "kick-1", "cellbit", "2026-11-28T12:10:00Z"),
        _video("twitch", "tw-old", "cellbit", "2026-11-20T12:00:00Z"),
        _video("twitch", "other", "outrocanal", "2026-11-28T12:00:00Z"),
    ]


def test_default_finds_every_platform_twin(videos):
    found = vod_twins.find_twins(videos[0], videos)
    assert {t["platform"] for t in found} == {"youtube", "kick"}
    assert all(t["video_id"] in {"yt-1", "kick-1"} for t in found)


def test_explicit_platform_is_ledgered_and_limits_output(videos):
    # A YouTube anchor forced to Twitch MUST yield the Twitch twin.
    found = vod_twins.find_twins(videos[1], videos, only_platform="twitch")
    assert [t["platform"] for t in found] == ["twitch"]
    assert found[0]["video_id"] == "tw-1"
    ledger = vod_twins.exclusion_ledger("twitch", videos)
    assert ledger["excluded"] == ["kick", "youtube"]
    assert ledger["explicit"] is True


def test_default_ledger_excludes_nothing(videos):
    ledger = vod_twins.exclusion_ledger(None, videos)
    assert ledger["excluded"] == []
    assert ledger["explicit"] is False


def test_unrelated_channel_and_non_overlapping_live_are_not_twins(videos):
    assert vod_twins.find_twins(videos[4], videos) == []
    assert "yt-1" not in {t["video_id"] for t in vod_twins.find_twins(videos[3], videos)}


def test_expand_events_injects_twin_events_without_dropping_originals(videos):
    events = [{
        "platform": "twitch", "video_id": "tw-1", "start_sec": 600.0,
        "end_sec": 660.0, "wall_ts": 0.0, "score": 1.0,
        "sources": ["chat"], "snippets": ["faca amaldiçoada"],
    }]
    result = vod_twins.expand_events(events, videos, anchor_wall=events[0]["wall_ts"])
    keys = {(e["platform"], e["video_id"]) for e in result["events"]}
    assert ("twitch", "tw-1") in keys
    assert ("youtube", "yt-1") in keys
    assert ("kick", "kick-1") in keys
    assert result["stats"]["twins_injected"] == 2
    assert all(e.get("twin_of") for e in result["events"] if e["platform"] != "twitch")
    assert result["scope"]["excluded"] == []


def test_expand_events_with_explicit_platform_never_leaks_other_platforms(videos):
    events = [{
        "platform": "youtube", "video_id": "yt-1", "start_sec": 0.0,
        "end_sec": 60.0, "wall_ts": 0.0, "score": 1.0,
        "sources": ["chat"], "snippets": ["faca amaldiçoada"],
    }]
    result = vod_twins.expand_events(
        events, videos, only_platform="twitch", anchor_wall=0.0
    )
    assert {e["platform"] for e in result["events"]} == {"twitch"}
    assert result["scope"]["excluded"] == ["kick", "youtube"]
