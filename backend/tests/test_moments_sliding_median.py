"""The sliding-window median is the per-bin median, just not recomputed.

`_local_surprise` used to call `statistics.median` on a fresh `values[lo:hi]`
slice for every bin: measured 2026-11-28 on an 11 h xqc VOD (83 902 bins,
local_window_sec 300), that was 503 419 median calls and ~4.1 s of the 13.2 s
detect. The window only slides by one, so the medians are maintained in two
heaps. These arms pin the FAST path against the NAIVE one -- the naive reader
is kept here, verbatim, as the oracle, because "it got faster" is not a claim
until the numbers are the same numbers.

The two arms that matter on their own are the degenerate chats: all-zero (the
median is 0 and `_local_surprise` reports the raw value) and a single message
(one non-zero bin in 10^4, so every window median is 0 until the message
enters it). Both are the shapes a real archive has at 04:00.
"""
from __future__ import annotations

import random
import statistics

import pytest

from services import moments


def _naive(values: list[float], window_bins: int) -> list[float]:
    """The pre-change reader, kept as the oracle. Do not "simplify" this."""
    n = len(values)
    if n == 0:
        return []
    half = max(1, window_bins // 2)
    out: list[float] = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        window = values[lo:hi]
        base = statistics.median(window) if window else 0.0
        v = values[i]
        if base <= 0:
            out.append(float(v) if v > 0 else 0.0)
            continue
        out.append(max(0.0, v / base - 1.0))
    return out


def _assert_same(values: list[float], window_bins: int) -> list[float]:
    fast = moments._local_surprise(values, window_bins)
    slow = _naive(values, window_bins)
    assert len(fast) == len(slow)
    bad = [i for i, (a, b) in enumerate(zip(fast, slow)) if a != b]
    assert not bad, f"{len(bad)} bins differ; first at {bad[0]}: {fast[bad[0]]} != {slow[bad[0]]}"
    return fast


@pytest.mark.parametrize("window_bins", [3, 4, 5, 300, 301, 1000])
def test_same_on_synthetic_burst(window_bins):
    """A quiet broadcast with one storm: the shape the detector exists for."""
    rng = random.Random(20261128)
    values = [float(rng.randrange(0, 4)) for _ in range(1200)]
    for i in range(600, 640):
        values[i] = float(rng.randrange(20, 40))
    fast = _assert_same(values, window_bins)
    assert max(fast) > 1.0, "the storm must still be surprising"


def test_same_on_all_zero_chat():
    """No chat at all: every median is 0, so every surprise is 0."""
    values = [0.0] * 500
    assert _assert_same(values, 300) == [0.0] * 500


def test_same_on_single_message():
    """One message in 10 000 bins: the median is 0 outside a 300 s window."""
    values = [0.0] * 10_000
    values[5000] = 7.0
    fast = _assert_same(values, 300)
    # Inside the window the median is still 0 (601 values, one non-zero), so a
    # bin with chat reports its raw count -- exactly what the naive reader did.
    assert fast[5000] == 7.0
    assert sum(1 for v in fast if v) == 1


def test_same_on_constant_nonzero():
    """A perfectly steady chat: ratio is 0 because v == base everywhere."""
    assert _assert_same([3.0] * 400, 300) == [0.0] * 400


def test_same_on_duplicates_and_ties():
    """Two-value chat (0 or 1) makes every window median a tie, odd and even."""
    rng = random.Random(7)
    for window_bins in (5, 6, 300, 301):
        values = [float(rng.randrange(0, 2)) for _ in range(900)]
        _assert_same(values, window_bins)


def test_same_on_acoustic_floats():
    """`acoustic` scores are floats with real fraction bits; the mean of two
    middle values must be the same float, not a rounded one."""
    rng = random.Random(11)
    values = [round(rng.random() * 0.9, 3) for _ in range(1500)]
    _assert_same(values, 300)


@pytest.mark.parametrize("n,window", [(1, 300), (2, 300), (300, 300), (301, 300)])
def test_same_at_window_edges(n, window):
    """Shorter than the window, exactly the window, one past it."""
    values = [float(i % 5) for i in range(n)]
    _assert_same(values, window)


def test_empty_series():
    assert moments._local_surprise([], 300) == []


def test_detector_spans_identical_to_naive_on_real_rows():
    """End to end: the detector's kept spans are unchanged by the median.

    Synthetic rows with a known burst -- the same fixture `_selftest` uses --
    because the claim is about the ARITHMETIC, and a real 11 h archive is not
    in every checkout. The naive series is fed through `_select_spans` here.
    """
    dur = 600.0
    messages: list[dict] = []
    for s in range(600):
        for _ in range(2):
            messages.append({"offset_sec": float(s), "text": "normal chat kkk"})
    for s in range(200, 240):
        for _ in range(25):
            messages.append({"offset_sec": float(s), "text": "CARALHO QUE MEDO"})
    events = [{"start_sec": 200.0, "end_sec": 240.0, "score": 0.9}]

    cfg = moments.resolve_tunables({}, platform=None, channel=None)
    bins = moments.build_bins(messages, [], events, [], dur)
    win = max(3, int(cfg["local_window_sec"] / moments.BIN_SEC))
    series = {
        "msg": [float(b.n_msgs) for b in bins],
        "shout": [float(b.shout) for b in bins],
        "prof": [float(b.profanity) for b in bins],
        "fear": [float(b.fear_emote + b.fear_words) for b in bins],
        "ac": [b.acoustic for b in bins],
        "nov": [float(len(b.novelties)) for b in bins],
    }
    for name, values in series.items():
        fast, slow = moments._local_surprise(values, win), _naive(values, win)
        assert fast == slow, f"{name} series diverged from the naive median"

    fast_spans = [s.as_dict() for s in moments.detect_from_rows(messages, [], events, [], dur)]

    # Same pipeline with the naive surprise forced in, to prove the spans come
    # from the medians and not from something else that moved.
    real = moments._local_surprise
    moments._local_surprise = _naive
    try:
        slow_spans = [s.as_dict() for s in moments.detect_from_rows(messages, [], events, [], dur)]
    finally:
        moments._local_surprise = real
    assert fast_spans == slow_spans
    assert fast_spans, "the 40 s storm must still be a moment"
