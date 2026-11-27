"""The moments memo: one compute per broadcast per window, never per call.

The detector costs 9.8 s on an 11 h broadcast and the `/dropped` replay another
3.5 s over the same rows. The cut panel is a click, so the two routes must not
pay that twice for the same broadcast — and must still recompute when the
window, the route or the duration changes. These arms test `_moments_memo`
itself, because that is the contract the routes delegate to.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from routers import preview  # noqa: E402


@pytest.fixture(autouse=True)
def _empty_memo():
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO.clear()
    yield
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO.clear()


def _counter(payload):
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return payload

    return compute, calls


def test_same_broadcast_is_computed_once():
    compute, calls = _counter({"spans": [1, 2]})
    first = preview._moments_memo("kept", "twitch", "v1", None, compute)
    second = preview._moments_memo("kept", "twitch", "v1", None, compute)
    assert calls["n"] == 1, "a second click on the same broadcast must not re-run the detector"
    assert first == second == {"spans": [1, 2]}


def test_the_two_routes_are_different_keys():
    kept, kept_calls = _counter({"spans": []})
    dropped, dropped_calls = _counter({"kept": [], "gaps": []})
    preview._moments_memo("kept", "twitch", "v1", None, kept)
    preview._moments_memo("dropped", "twitch", "v1", None, dropped)
    assert (kept_calls["n"], dropped_calls["n"]) == (1, 1), (
        "what the detector kept and what it dropped are two answers, not one"
    )


def test_a_different_duration_is_a_different_key():
    compute, calls = _counter({"spans": []})
    preview._moments_memo("kept", "twitch", "v1", None, compute)
    preview._moments_memo("kept", "twitch", "v1", 3600.0, compute)
    assert calls["n"] == 2, "duration_sec is an input to the answer, so it belongs in the key"


def test_the_window_expires():
    # Age the entry instead of moving the clock: Windows' monotonic clock
    # advances in ~15.6 ms steps, so two reads inside one tick are equal and a
    # TTL of 0 would read as "not yet expired" (the coarse-clock trap conftest
    # documents at _MTIME_FUTURE_TOLERANCE_S).
    compute, calls = _counter({"spans": []})
    preview._moments_memo("kept", "twitch", "v1", None, compute)
    key = ("moments", "kept", "twitch", "v1", None)
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO[key] = (
            preview._PANEL_MEMO[key][0] - preview._MOMENTS_MEMO_TTL_SEC - 1.0,
            preview._PANEL_MEMO[key][1],
        )
    preview._moments_memo("kept", "twitch", "v1", None, compute)
    assert calls["n"] == 2, "a memo that never expires would freeze a live broadcast's chat"


def test_negative_control_the_memo_is_not_always_on():
    compute, calls = _counter({"spans": []})
    assert preview._moments_memo("kept", "twitch", "v2", None, compute) == {"spans": []}
    assert calls["n"] == 1, "the control: a fresh key must reach the detector, not the memo"
