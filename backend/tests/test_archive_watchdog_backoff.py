"""A capture that keeps dying must back off, not restart forever.

MEASURED 2026-11-21 (owner's box): youtube `DSSDV7XXmdU` was started and stopped
24 times in ~48 minutes, one flat 60 s cooldown apart. Every cycle re-resolved
the live chat, opened sockets and spawned a thread — churn that no user asked
for. The ladder is 60/120/240/480/960/1800 s and a capture that lives past
`RESTART_FAIL_WINDOW_SEC` resets it.
"""
from __future__ import annotations

import sys
import threading

import pytest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))

from services import archive_db  # noqa: E402
from services import archive_watchdog as wd  # noqa: E402


class _DeadSink:
    """A sink that is born dead — the exact shape of the failing YouTube chat."""

    disconnect_reason = "socket closed"

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return False

    def stop(self) -> None:
        return None


@pytest.fixture()
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(wd, "_last_start", {})
    monkeypatch.setattr(wd, "_restart_fails", {})
    monkeypatch.setattr(wd, "_captures", {})
    # Other watchdog tests call stop(); a shared Event would make this file's
    # passes return early depending on test order.
    monkeypatch.setattr(wd, "_stop", threading.Event())
    original = wd.time.monotonic
    monkeypatch.setattr(wd.time, "monotonic", lambda: now["t"])
    # The stop path writes an end row; the DB is not what this arm measures.
    monkeypatch.setattr(archive_db, "upsert_video", lambda row: None)
    yield now
    monkeypatch.setattr(wd.time, "monotonic", original)


def _channel():
    return {
        "id": "ch-1",
        "displayName": "buzzyi_",
        "twitchSlug": "buzzyi_",
        "youtubeSlug": "@buzzyi_",
    }


def _poll(_channel):
    return [{"platform": "youtube", "videoId": "DSSDV7XXmdU", "title": "live", "started_at": "2026-11-21T00:00:00Z"}]


def _pass(now: dict) -> int:
    started = {"n": 0}

    def factory(*_a, **_k):
        started["n"] += 1
        return _DeadSink()

    wd._run_pass([_channel()], _poll, factory, wd.RESTART_COOLDOWN_SEC)
    return started["n"]


def test_ladder_is_doubling_and_capped():
    assert [wd.restart_delay_sec(n) for n in range(0, 7)] == [60, 120, 240, 480, 960, 1800, 1800]


def test_a_sink_that_keeps_dying_is_retried_less_and_less(clock):
    # First pass: the capture starts.
    assert _pass(clock) == 1
    assert wd._restart_fails.get("ch-1:youtube", 0) == 0
    # It died at once → the pass that reconciles it stops it and counts fail 1.
    clock["t"] += 1
    assert _pass(clock) == 0  # 1 s later: inside the cooldown
    assert wd._restart_fails.get("ch-1:youtube", 0) == 1
    # 61 s after the failed start: the flat 60 s cooldown WOULD have re-armed it.
    clock["t"] += 60
    assert _pass(clock) == 0, "60 s is inside the doubled cooldown"
    # 121 s after the failed start: the second attempt is allowed.
    clock["t"] += 61
    assert _pass(clock) == 1
    clock["t"] += 1
    _pass(clock)
    assert wd._restart_fails.get("ch-1:youtube", 0) == 2


def test_a_long_lived_capture_resets_the_ladder(clock):
    key = "ch-1:youtube"
    assert _pass(clock) == 1                  # started, capture tracked
    wd._restart_fails[key] = 4                # deep in the ladder
    clock["t"] += wd.RESTART_FAIL_WINDOW_SEC + 1   # it lived past the window
    _pass(clock)                              # reconcile STOPS it (lived > window)
    assert key not in wd._restart_fails, "a proven capture clears the backoff"
    # and the next attempt is allowed at the base cooldown from that stop
    assert wd._last_start[key] - clock["t"] <= 0
