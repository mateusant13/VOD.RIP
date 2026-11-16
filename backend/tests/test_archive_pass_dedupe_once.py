"""One dedupe view per scheduler PASS, not per channel.

MEASURED 2026-11-16 (watcher dm-e7def83032f029aa377e, 32.4 MB/s / 7 930 ops/s):
`dedupe_view()` is a full covering-index scan over every video — 1 109 ms cold on
this box's 15.6 GB archive, 41-110 ms warm — and the Twitch leg asked for a fresh
one for EVERY channel (`ingest_channel_vods` line 148), so a 14-channel pass paid
it 14 times. `_run_pass` now loads it once and hands it down.
"""
from types import SimpleNamespace
from unittest.mock import patch

from services import archive_scheduler, archive_twitch


def test_twitch_does_not_reload_the_view_when_the_pass_gave_one():
    def boom():
        raise AssertionError("dedupe_view must not be called when groups is passed")

    with patch.object(archive_twitch.archive_db, "dedupe_view", boom), \
         patch.object(archive_twitch, "list_recent_vods", lambda *a, **k: []):
        assert archive_twitch.ingest_channel_vods("chan", limit=3, groups=[]) == []


def test_twitch_still_loads_the_view_when_called_alone():
    calls = {"n": 0}

    def counting_view():
        calls["n"] += 1
        return []

    with patch.object(archive_twitch.archive_db, "dedupe_view", counting_view), \
         patch.object(archive_twitch, "list_recent_vods", lambda *a, **k: []):
        archive_twitch.ingest_channel_vods("chan", limit=3)

    assert calls["n"] == 1


def test_the_scheduler_hands_the_pass_view_to_both_legs():
    seen = {}

    def fake_twitch(slug, limit=3, groups=None):
        seen["twitch"] = (slug, groups)
        return []

    def fake_kick(slug, limit=3, download=True, groups=None):
        seen["kick"] = (slug, groups)
        return []

    channel = SimpleNamespace(get=lambda k, d=None: {
        "twitchSlug": "chan", "kickSlug": "chan",
    }.get(k, d), __getitem__=lambda s, k: {"twitchSlug": "chan", "kickSlug": "chan"}[k])

    view = [{"canonical_key": "k", "videos": []}]
    with patch.object(archive_scheduler.archive_db, "dedupe_view", lambda: view), \
         patch.object(archive_scheduler.archive_db, "channel_snapshot_age_sec", lambda *a: None), \
         patch.object(archive_scheduler.archive_db, "touch_channel_snapshot", lambda *a: None), \
         patch.object(archive_scheduler, "_platform_enabled", lambda *a, **k: True), \
         patch.object(archive_twitch, "ingest_channel_vods", fake_twitch), \
         patch("services.kick_gate.kick_gate_active", lambda: False), \
         patch("services.archive_kick.ingest_channel", fake_kick):
        from services import archive_kick
        with patch.object(archive_kick, "ingest_channel", fake_kick):
            archive_scheduler._ingest_twitch(channel, view)
            archive_scheduler._ingest_kick(channel, view)

    assert seen.get("twitch", (None, None))[1] is view, seen
    assert seen.get("kick", (None, None))[1] is view, seen
