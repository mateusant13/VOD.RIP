"""A platform that keeps failing is skipped, not retried four times a tick.

Measured 2026-11-11 (dm-05006a8b92682231da68): every prefetch pass logged
`fetched=0 fresh=140 failed=4` while Twitch answered `HTTP Error 403` and
"subscriber-only content" - four yt-dlp METADATA processes per tick that could not
succeed. That is process churn (the watcher's `creation` signal), paid on the
owner's box and on the CDN.
"""
import time

import services.prefetch_cache as pc


def test_the_breaker_trips_after_the_limit_and_clears_on_success(monkeypatch):
    monkeypatch.setattr(pc, "_platform_fail_streak", {})
    monkeypatch.setattr(pc, "_platform_tripped_until", {})
    assert pc._platform_tripped("twitch") is False
    for _ in range(pc.PREFETCH_PLATFORM_FAIL_LIMIT - 1):
        pc._platform_failed("twitch")
    assert pc._platform_tripped("twitch") is False, "one short of the limit"
    pc._platform_failed("twitch")
    assert pc._platform_tripped("twitch") is True
    # Another platform is unaffected.
    assert pc._platform_tripped("kick") is False
    pc._platform_ok("twitch")
    assert pc._platform_tripped("twitch") is False


def test_the_trip_expires_with_the_failed_backoff(monkeypatch):
    monkeypatch.setattr(pc, "_platform_fail_streak", {"twitch": 4})
    monkeypatch.setattr(pc, "_platform_tripped_until", {"twitch": time.time() - 1})
    assert pc._platform_tripped("twitch") is False
    assert "twitch" not in pc._platform_fail_streak, "an expired trip clears the streak too"


def test_a_tripped_platform_is_skipped_without_spending_the_budget(monkeypatch):
    monkeypatch.setattr(pc, "_platform_fail_streak", {"twitch": 9})
    monkeypatch.setattr(pc, "_platform_tripped_until", {"twitch": time.time() + 600})
    monkeypatch.setattr(pc, "_platform_enabled", lambda channel, platform: True)
    monkeypatch.setattr(pc, "_evict_platform", lambda platform, keep: 0)
    monkeypatch.setattr(pc, "cache_free_deficit", lambda root: 0)
    monkeypatch.setattr(pc, "prefetch_root", lambda: pc.Path("C:/tmp/none"))
    monkeypatch.setattr(pc, "_recent_video_rows", lambda platform, channel: [{"video_id": "v-" + platform}])
    monkeypatch.setattr(pc, "_video_due", lambda platform, video_id: True)
    attempted: list[str] = []

    def fake_prefetch(platform, video_id, channel):
        attempted.append(platform)
        return False

    monkeypatch.setattr(pc, "_prefetch_video", fake_prefetch)
    monkeypatch.setattr(pc, "_enforce_budget", lambda: ({}, {"served": 0, "videos": 0, "receipts": 0}))
    stats = pc.run_prefetch_pass([{"platform": "twitch"}, {"platform": "kick"}])
    assert "twitch" not in attempted, attempted
    assert attempted, "the other platform still ran"
    assert stats["skipped_platform"] >= 1
