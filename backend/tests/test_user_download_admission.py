"""Fair share between the owner's downloads and the archive's backfill pulls.

Measured 2026-11-10 (dm-938fd552aa4cc5b2bb93): 30 audio-only pulls in six
minutes gave 13 completions and 14 failures, every one `downloaded stalled
(0 B/s)` at 33-74 % progress, while the SAME VODs completed when they won the
race. Two halves were missing:

  * the stall watchdog could not tell starvation from a dead source
    (`stall_budget_sec`, landed separately), and
  * nothing in the archive drain knew the owner had downloads running.

This file pins the second half: the drain reads one published file and runs ONE
lane instead of `_PULL_LANES` while the owner's downloads are live. It must
never reach zero lanes (the owner's rule: optimize, never stop) and a
missing/stale/garbage signal must answer "no user download" so a dead manager
cannot throttle the queue.
"""
from __future__ import annotations

import json

import pytest

from services import archive_transcribe as at
from services import download_manager as dm


@pytest.fixture()
def activity(tmp_path, monkeypatch):
    target = tmp_path / dm.USER_ACTIVITY_FILENAME
    monkeypatch.setattr(dm, "user_activity_path", lambda: target)
    return target


def test_a_published_count_reads_back(activity) -> None:
    dm.note_user_activity(3)
    assert json.loads(activity.read_text(encoding="utf-8"))["active"] == 3
    assert dm.user_downloads_active() == 3


def test_a_stale_snapshot_reads_as_no_user_download(activity) -> None:
    dm.note_user_activity(3)
    stale = dm.user_downloads_active(now=__import__("time").time() + dm.USER_ACTIVITY_TTL_SEC + 1)
    assert stale == 0


def test_a_missing_or_garbage_snapshot_reads_as_no_user_download(activity) -> None:
    assert dm.user_downloads_active() == 0
    activity.write_text("not json", encoding="utf-8")
    assert dm.user_downloads_active() == 0


def test_the_drain_holds_one_lane_back_for_the_owner(activity) -> None:
    assert at._pull_lane_cap() == at._PULL_LANES
    dm.note_user_activity(1)
    # One lane, NOT zero: the queue keeps moving.
    assert at._pull_lane_cap() == 1
    assert at._pull_lane_cap() >= 1


def test_a_quiet_manager_restores_the_full_width(activity) -> None:
    dm.note_user_activity(2)
    assert at._pull_lane_cap() == 1
    dm.note_user_activity(0)
    assert at._pull_lane_cap() == at._PULL_LANES


def test_the_lane_gate_refuses_a_pull_while_the_owner_downloads(activity) -> None:
    """The real gate, not the arithmetic: one lane busy + one user download
    means `_prefetch_start` returns None, so no third stream opens."""
    dm.note_user_activity(1)
    at._prefetch_inflight["kick:busy"] = object()  # one lane already pulling
    try:
        assert at._prefetch_lanes_free() == 0
        assert at._prefetch_start("kick", "next_row") is None
    finally:
        at._prefetch_inflight.clear()


def test_the_same_gate_admits_the_second_lane_when_the_owner_is_idle(activity) -> None:
    dm.note_user_activity(0)
    at._prefetch_inflight["kick:busy"] = object()
    try:
        assert at._prefetch_lanes_free() == 1
    finally:
        at._prefetch_inflight.clear()
