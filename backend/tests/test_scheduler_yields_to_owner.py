"""A scheduler pass must stop when the owner starts clicking.

The loop already refuses to START a pass while the app is in use, but a pass
that began during a quiet moment runs for minutes (Twitch/Kick/YouTube ingest,
two chat backfills, the original-title sweep, the transcription top-up). Measured
2026-10-28: one such pass in flight carried 4.25 cores across 125 threads and the
standing falsifier's arms inflated together — startup 1 842 -> 3 186 ms, gaules
1 647 -> 5 145 ms — on a build that had just passed all six arms.

These tests pin the between-leg gate and, in particular, that stopping is EARLY:
no chat backfill, no sweep and no transcription top-up once the owner is active.
"""
from __future__ import annotations

import pytest

from services import archive_scheduler as sched, user_activity


@pytest.fixture()
def legs(monkeypatch):
    """_run_pass with every leg replaced by a counter, and no DB."""
    calls: list[str] = []
    state = {"busy": False}

    monkeypatch.setattr(sched, "_channels", lambda: [{"id": "c1", "displayName": "C1"}])
    monkeypatch.setattr(sched, "_ordered_channels", lambda ch: ch)
    monkeypatch.setattr(sched.archive_db, "expire_channel_priorities", lambda: None)
    for name in ("_ingest_twitch", "_ingest_kick", "_ingest_youtube",
                 "_backfill_twitch_chat", "_backfill_youtube_chat",
                 "_backfill_original_titles", "_enqueue_transcriptions"):
        monkeypatch.setattr(sched, name, (lambda n: lambda *a, **k: calls.append(n))(name))
    monkeypatch.setattr(user_activity, "user_is_active", lambda quiet_sec=0.0: state["busy"])

    import services.instant_preview as ip
    import services.prefetch_cache as pc
    monkeypatch.setattr(ip, "refresh_async", lambda ch: calls.append("instant_preview"))
    monkeypatch.setattr(pc, "kick_prefetch_pass", lambda ch: calls.append("prefetch"))
    return calls, state


def test_a_quiet_owner_gets_a_full_pass(legs):
    calls, _ = legs
    sched._run_pass()
    assert calls == [
        "_ingest_twitch", "_ingest_kick", "_ingest_youtube",
        "instant_preview", "prefetch",
        "_backfill_twitch_chat", "_backfill_youtube_chat",
        "_backfill_original_titles", "_enqueue_transcriptions",
    ]


def test_an_active_owner_stops_the_pass_before_the_first_channel(legs):
    calls, state = legs
    state["busy"] = True
    sched._run_pass()
    assert calls == [], "nothing may run once the owner is active"


def test_a_click_mid_pass_stops_before_the_next_leg(legs, monkeypatch):
    calls, state = legs

    def click_during_ingest(*_a, **_k):
        calls.append("_ingest_twitch")
        state["busy"] = True  # the owner clicks while this passes

    monkeypatch.setattr(sched, "_ingest_twitch", click_during_ingest)
    sched._run_pass()
    # One channel was already being ingested when the click landed; everything
    # after it must not run.
    assert calls == ["_ingest_twitch"]


def test_the_transcribe_top_up_is_the_last_thing_to_yield(legs, monkeypatch):
    calls, state = legs

    def click_during_sweep(*_a, **_k):
        calls.append("_backfill_original_titles")
        state["busy"] = True

    monkeypatch.setattr(sched, "_backfill_original_titles", click_during_sweep)
    sched._run_pass()
    assert "_enqueue_transcriptions" not in calls


def test_the_gate_never_breaks_a_pass_when_activity_is_unavailable(monkeypatch, legs):
    calls, _ = legs

    def boom(quiet_sec=0.0):
        raise RuntimeError("activity tracking unavailable")

    monkeypatch.setattr(user_activity, "user_is_active", boom)
    sched._run_pass()
    assert "_enqueue_transcriptions" in calls


def test_a_click_during_chat_backfill_stops_before_the_sweep(legs, monkeypatch):
    """The sweep is the leg that used to hold a core for an hour (§47), so it
    must not start once the owner is back."""
    calls, state = legs

    def click_during_chat(*_a, **_k):
        calls.append("_backfill_youtube_chat")
        state["busy"] = True

    monkeypatch.setattr(sched, "_backfill_youtube_chat", click_during_chat)
    sched._run_pass()
    assert "_backfill_original_titles" not in calls
    assert "_enqueue_transcriptions" not in calls


def test_the_yield_cannot_starve_the_archive_forever(legs, monkeypatch):
    """`mark_user_activity` stays fresh for as long as someone WATCHES a stream,
    so an unbounded gate would abort every pass for the whole session. After
    _OWNER_YIELD_MAX_CONSECUTIVE skipped passes the gate must open by itself."""
    calls, state = legs
    state["busy"] = True
    monkeypatch.setattr(sched, "_owner_yield_streak", 0)
    for _ in range(sched._OWNER_YIELD_MAX_CONSECUTIVE):
        sched._run_pass()
    assert calls == [], "the first N passes must still yield"
    sched._run_pass()  # the bound is reached: this one runs anyway
    assert calls, "the archive must not be starved by a long watching session"


def test_the_streak_resets_once_the_owner_is_idle(legs, monkeypatch):
    calls, state = legs
    state["busy"] = True
    monkeypatch.setattr(sched, "_owner_yield_streak", 0)
    sched._run_pass()
    assert calls == []
    state["busy"] = False
    sched._run_pass()
    assert calls, "a quiet owner must run a full pass"
    assert sched._owner_yield_streak == 0, "the streak must be cleared by a quiet pass"
