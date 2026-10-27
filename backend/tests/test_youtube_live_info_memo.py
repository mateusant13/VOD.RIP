"""One YouTube live extract per handle per window, not one per consumer.

MEASURED 2026-10-27 with `py-spy record -d 75` against the live API: of 74,841
samples, 3,945 (5.3%) were in extract frames and 3,897 of those sat in ONE
thread, `live-platform_2`, under
`youtube_live_info -> innertube_extract_info -> _collect_merged_innertube_info`
(~39 s of a 75 s window). `extract ok` was 8-12 per minute at the same time, on a
box whose disk latency was 274 ms — part of what starved the event loop long
enough for the listener watchdog to kill a server that was merely slow.

The status cache one layer up (routers/live.py) is per CHANNEL with a 60 s TTL,
so it never dedupes the same handle across its other consumers. The memo here
does, and it deliberately memoises ONLY a confirmed-live answer: a "not started
yet" negative must stay immediately re-probable, because a broadcast that just
went up would otherwise wait a whole window.
"""

from __future__ import annotations

import pathlib
import sys
import threading

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import live_capture as lc  # noqa: E402

LIVE = {"url": "https://cdn.example/x.m3u8", "title": "t", "videoId": "abc"}
NOT_STARTED = {"reason": "Live has not started yet", "videoId": "abc", "not_started": True}


@pytest.fixture(autouse=True)
def _clean():
    lc.clear_youtube_live_memo()
    yield
    lc.clear_youtube_live_memo()


def _patch_uncached(monkeypatch, payload):
    calls: list[str] = []

    def fake(handle):
        calls.append(handle)
        return dict(payload) if isinstance(payload, dict) else payload

    monkeypatch.setattr(lc, "_youtube_live_info_uncached", fake)
    return calls


def test_the_same_handle_costs_one_extract(monkeypatch):
    calls = _patch_uncached(monkeypatch, LIVE)
    first = lc.youtube_live_info("@SomeChannel")
    second = lc.youtube_live_info("@somechannel")  # case/handle variants share a key
    assert first == second == LIVE
    assert len(calls) == 1


def test_a_negative_is_never_memoised(monkeypatch):
    # Polarity: a live that just went up must not wait out a window.
    calls = _patch_uncached(monkeypatch, NOT_STARTED)
    lc.youtube_live_info("@somechannel")
    lc.youtube_live_info("@somechannel")
    assert len(calls) == 2


def test_a_hard_failure_is_never_memoised(monkeypatch):
    calls = _patch_uncached(monkeypatch, None)
    assert lc.youtube_live_info("@somechannel") is None
    lc.youtube_live_info("@somechannel")
    assert len(calls) == 2


def test_a_reason_payload_without_a_url_is_not_memoised(monkeypatch):
    calls = _patch_uncached(monkeypatch, {"reason": "Stream is not live"})
    lc.youtube_live_info("@somechannel")
    lc.youtube_live_info("@somechannel")
    assert len(calls) == 2


def test_the_window_expires(monkeypatch):
    calls = _patch_uncached(monkeypatch, LIVE)
    clock = {"now": 1_000.0}
    monkeypatch.setattr(lc.time, "monotonic", lambda: clock["now"])
    lc.youtube_live_info("@somechannel")
    clock["now"] += lc._YT_LIVE_MEMO_TTL_SEC + 1.0
    lc.youtube_live_info("@somechannel")
    assert len(calls) == 2


def test_the_memo_returns_a_copy(monkeypatch):
    # The router does `info.pop("reason", None)`; a shared dict would let one
    # caller mutate another's answer.
    _patch_uncached(monkeypatch, LIVE)
    a = lc.youtube_live_info("@somechannel")
    a["url"] = "MUTATED"
    b = lc.youtube_live_info("@somechannel")
    assert b["url"] == LIVE["url"]


def test_the_window_is_below_the_status_ttl(monkeypatch):
    # routers/live.py refreshes a channel every 60 s; a memo at or above that
    # would make every status cycle a memo hit and the badge would never update.
    assert lc._YT_LIVE_MEMO_TTL_SEC < 60.0


def test_concurrent_callers_share_one_extract(monkeypatch):
    calls: list[str] = []

    def slow(handle):
        import time as _t

        calls.append(handle)
        _t.sleep(0.05)
        return dict(LIVE)

    monkeypatch.setattr(lc, "_youtube_live_info_uncached", slow)
    threads = [threading.Thread(target=lc.youtube_live_info, args=("@somechannel",)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


def test_the_memo_is_bounded(monkeypatch):
    _patch_uncached(monkeypatch, LIVE)
    for i in range(lc._YT_LIVE_MEMO_MAX * 3):
        lc.youtube_live_info(f"@ch{i}")
    assert len(lc._yt_live_memo) <= lc._YT_LIVE_MEMO_MAX
