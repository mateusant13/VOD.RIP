"""The original-title sweep must not be a perpetual core thief.

Measured 2026-10-28 (owner playing a game, API settled to 0.74 cores): 57 % of
that residual CPU was the single thread `orig-titles-sweep`, caught mid
TLS-handshake inside `innertube_original_meta`. Cause: the scheduler passes
called `_orig_titles_worker` with EVERY archive slug and `limit=100`, with a
1.5 s min gap — a 19-channel / 2 585-row backlog is ~64 minutes of near-constant
InnerTube work, restarted by the next pass, i.e. a background burn that a click
queues behind.

These tests pin the three pacing rules and are written so that each one can be
REDDENED (genuine-done rung 5) rather than merely observed:

1. a channel sweep yields to the owner before each channel;
2. one pass is bounded in channels and wall time;
3. the pause callback reaches `backfill_original_titles` and stops it BEFORE a
   network fetch (so a paused pass costs no InnerTube request at all).
"""
from __future__ import annotations

import threading

import pytest

from services import archive_scheduler, archive_ytdlp, user_activity


@pytest.fixture()
def sweep(monkeypatch):
    """Run `_orig_titles_worker` in-process with the network and DB stubbed."""
    calls: list[tuple] = []
    state = {"busy": False, "monotonic": [0.0]}

    monkeypatch.setattr(
        archive_scheduler.archive_db, "query",
        lambda sql, *a, **k: [{"slug": "alpha"}, {"slug": "beta"}, {"slug": "gamma"},
                              {"slug": "delta"}],
    )

    def fake_backfill(channel, *, limit=20, should_pause=None):
        calls.append((channel, limit, should_pause))
        return {"candidates": 0, "fetched": 0, "skipped": 0,
                "no_language": 0, "paused": False}

    monkeypatch.setattr(archive_ytdlp, "backfill_original_titles", fake_backfill)
    monkeypatch.setattr(user_activity, "user_is_active", lambda quiet_sec=0.0: state["busy"])
    monkeypatch.setattr(
        user_activity, "wait_until_idle",
        lambda **k: not state["busy"],
    )
    # Time is advanced ONLY by the fake backfill, so a test can cross the
    # budget deterministically instead of sleeping.
    monkeypatch.setattr(
        archive_scheduler, "time",
        type("T", (), {"monotonic": staticmethod(lambda: state["monotonic"][0])}),
    )
    return calls, state


def test_a_pass_sweeps_at_most_the_channel_cap(sweep):
    calls, _ = sweep
    archive_scheduler._orig_titles_worker([])
    assert len(calls) == archive_scheduler.ORIG_TITLES_CHANNELS_PER_PASS
    assert archive_scheduler.ORIG_TITLES_CHANNELS_PER_PASS < 4  # the fixture has 4 slugs


def test_the_cap_is_below_the_archive_size_on_purpose():
    """A cap that could cover a whole realistic archive would not be a cap."""
    assert archive_scheduler.ORIG_TITLES_CHANNELS_PER_PASS <= 5
    assert archive_scheduler.ORIG_TITLES_PASS_BUDGET_SEC <= 600.0


def test_a_pass_stops_when_the_wall_budget_is_spent(sweep, monkeypatch):
    calls, state = sweep

    def slow_backfill(channel, *, limit=20, should_pause=None):
        calls.append((channel, limit, should_pause))
        state["monotonic"][0] += archive_scheduler.ORIG_TITLES_PASS_BUDGET_SEC + 1.0
        return {"fetched": 0, "paused": False}

    monkeypatch.setattr(archive_ytdlp, "backfill_original_titles", slow_backfill)
    archive_scheduler._orig_titles_worker([])
    assert len(calls) == 1, "one over-budget channel must end the pass"


def test_the_sweep_passes_a_pause_probe_into_the_backfill(sweep):
    """Without this wire the pass cannot yield mid-channel — it would still
    finish all 100 rows of whatever it started."""
    calls, _ = sweep
    archive_scheduler._orig_titles_worker([])
    assert calls, "the sweep must call backfill_original_titles"
    for _channel, _limit, should_pause in calls:
        assert callable(should_pause), "no pause probe wired into the sweep"


def test_the_pause_probe_tracks_owner_activity(sweep):
    calls, state = sweep
    archive_scheduler._orig_titles_worker([])
    probe = calls[0][2]
    assert probe() is False
    state["busy"] = True
    assert probe() is True, "a busy owner must pause the sweep"


def test_a_paused_backfill_makes_no_network_call(monkeypatch):
    """The rule that matters: paused means no InnerTube request, not 'one
    more request then stop'."""
    fetched: list[str] = []

    monkeypatch.setattr(
        archive_ytdlp.archive_db, "videos_missing_original_title",
        lambda platform, channel, limit: [
            {"video_id": "abcdefghijk", "title": "t"},
            {"video_id": "lmnopqrstuv", "title": "t"},
        ],
    )

    class _Innertube:
        @staticmethod
        def innertube_original_meta(video_id):
            fetched.append(video_id)
            return {"title": "x", "language": "en"}

    import services.youtube_innertube as yi
    monkeypatch.setattr(yi, "innertube_original_meta", _Innertube.innertube_original_meta)
    monkeypatch.setattr(archive_ytdlp, "_original_failed_recently", lambda vid: False)
    monkeypatch.setattr(archive_ytdlp, "_original_throttle_wait", lambda: None)
    monkeypatch.setattr(
        archive_ytdlp.archive_db, "set_original_title",
        lambda *a, **k: None,
    )

    report = archive_ytdlp.backfill_original_titles(
        "alpha", limit=2, should_pause=lambda: True,
    )
    assert report["paused"] is True
    assert fetched == []
    assert report["fetched"] == 0


def test_without_a_probe_the_interactive_path_is_unchanged(monkeypatch):
    """Channel sync calls this with no probe and must still fetch."""
    fetched: list[str] = []

    monkeypatch.setattr(
        archive_ytdlp.archive_db, "videos_missing_original_title",
        lambda platform, channel, limit: [{"video_id": "abcdefghijk", "title": "t"}],
    )
    import services.youtube_innertube as yi
    monkeypatch.setattr(
        yi, "innertube_original_meta",
        lambda vid: (fetched.append(vid) or {"title": "x", "language": "en"}),
    )
    monkeypatch.setattr(archive_ytdlp, "_original_failed_recently", lambda vid: False)
    monkeypatch.setattr(archive_ytdlp, "_original_throttle_wait", lambda: None)
    monkeypatch.setattr(archive_ytdlp.archive_db, "set_original_title", lambda *a, **k: None)

    report = archive_ytdlp.backfill_original_titles("alpha", limit=1)
    assert report["paused"] is False
    assert fetched == ["abcdefghijk"]
    assert report["fetched"] == 1


def test_only_one_sweep_thread_runs_at_a_time(monkeypatch):
    gate = threading.Event()
    started = threading.Event()

    def blocking_worker(channels):
        started.set()
        gate.wait(timeout=5)

    monkeypatch.setattr(archive_scheduler, "_orig_titles_worker", blocking_worker)
    monkeypatch.setattr(archive_scheduler, "_orig_titles_thread", None)
    archive_scheduler._backfill_original_titles([])
    assert started.wait(timeout=5)
    first = archive_scheduler._orig_titles_thread
    archive_scheduler._backfill_original_titles([])  # must not start a second
    assert archive_scheduler._orig_titles_thread is first
    gate.set()
    first.join(timeout=5)
