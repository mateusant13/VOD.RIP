"""The stall watchdog must not read OUR OWN contention as a dead download.

Measured 2026-11-10 by lane w1A:p1 (dm-938fd552aa4cc5b2bb93): 30 audio-only
Twitch pulls submitted in six minutes produced 13 completions and 14 failures,
every failure `download stalled (0 B/s) - cancelling to free the yt-dlp lock`, at
33-74 % progress — while the SAME VODs completed when they won the race. The
watchdog's premise is "no bytes for 90 s means the source is dead", and with four
queue workers pulling through one egress that premise is false: a 90 s dry spell
is what a shared pipe looks like, and cancelling on it turns contention into a
user-visible failure.

The budget therefore scales with how many pulls are ACTIVE (our own concurrency
is the competing explanation), bounded so a genuine stall still frees the lock.
"""
from __future__ import annotations

import os
import sys

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

from services.download_manager import (  # noqa: E402
    STALL_BUDGET_MAX_SEC,
    STALL_WATCHDOG_SEC,
    _stall_state,
    stall_budget_sec,
)


def test_a_lone_download_keeps_the_base_budget():
    assert stall_budget_sec(1) == STALL_WATCHDOG_SEC
    assert stall_budget_sec(0) == STALL_WATCHDOG_SEC, "an idle queue is not a licence"


def test_the_budget_grows_with_our_own_concurrency():
    assert stall_budget_sec(2) == STALL_WATCHDOG_SEC * 2
    assert stall_budget_sec(4) == STALL_WATCHDOG_SEC * 4
    # A 90 s dry spell with four pulls running is contention, not a dead source.
    assert stall_budget_sec(4) > STALL_WATCHDOG_SEC


def test_the_budget_is_bounded_so_a_real_stall_still_frees_the_lock():
    assert stall_budget_sec(40) == STALL_BUDGET_MAX_SEC
    assert STALL_BUDGET_MAX_SEC <= STALL_WATCHDOG_SEC * 4


def test_starvation_extends_the_silence_a_download_tolerates():
    """The same holder, the same clock: 120 s of silence is a stall alone and NOT
    a stall with four pulls sharing the pipe."""
    now = 1000.0
    holder = {"armed": True, "last_move_wall": now - 120.0}
    assert _stall_state(dict(holder), now, True) is not None
    loner = dict(holder)
    assert _stall_state(loner, now, True, stall_budget_sec(1)) is not None
    shared = dict(holder)
    assert _stall_state(shared, now, True, stall_budget_sec(4)) is None
    assert shared.get("error") is None, "a tolerated dry spell must not latch an error"
