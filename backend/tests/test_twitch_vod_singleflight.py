"""`_twitch_vod_playback_sync_once` is a real single-flight, not a gate.

The first shape of it waited on the leader's Event and then re-ran the whole
GQL -> Usher chain whenever the answer was not in `_get_resolved_stream_cached`
(any failure, and every caller with no cache_key — the click path's own case).
That is a shared computation in name only: N concurrent opens cost N chains,
and the click still paid 3.2 s behind the paste-warm it was supposed to join.

These two arms are the whole contract:
  * positive — N concurrent opens cost ONE chain, all get the same answer;
  * negative — a failed leader does not poison the waiters (they resolve
    themselves, and none of them is handed the leader's exception as an answer).
"""
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.preview import session as session_mod  # noqa: E402
from services import twitch_gql_service  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_inflight():
    session_mod._TWITCH_VOD_INFLIGHT.clear()
    session_mod._TWITCH_VOD_INFLIGHT_RESULT.clear()
    yield
    session_mod._TWITCH_VOD_INFLIGHT.clear()
    session_mod._TWITCH_VOD_INFLIGHT_RESULT.clear()


def _install(monkeypatch, fn):
    monkeypatch.setattr(twitch_gql_service, "get_vod_playback_sync", fn)


def test_concurrent_opens_share_one_chain(monkeypatch):
    calls = []

    def fake(url, *, origin):
        calls.append(url)
        time.sleep(0.25)
        return ("STREAM", {"h": "v"}, "hls", None, 9999, None)

    _install(monkeypatch, fake)

    answers = []
    threads = [
        threading.Thread(
            target=lambda: answers.append(
                session_mod._twitch_vod_playback_sync_once(
                    "https://www.twitch.tv/videos/1",
                    origin="auto",
                    cache_key=None,
                    prefer_height=720,
                )
            )
        )
        for _ in range(5)
    ]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert len(calls) == 1, f"5 opens ran {len(calls)} chains, not 1"
    assert len(answers) == 5
    assert all(a[0] == "STREAM" for a in answers)
    # One 250 ms chain, not five of them: the waiters are truly joined.
    assert elapsed_ms < 900, f"waiters serialised ({elapsed_ms:.0f} ms)"


def test_a_failed_leader_does_not_poison_its_waiters(monkeypatch):
    calls = []

    def boom(url, *, origin):
        calls.append(url)
        time.sleep(0.15)
        raise RuntimeError("gql down")

    _install(monkeypatch, boom)

    outcomes = []
    threads = [
        threading.Thread(
            target=lambda: outcomes.append(
                _attempt("https://www.twitch.tv/videos/2")
            )
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Every caller resolves itself — nobody is handed a cached exception.
    assert outcomes == ["RuntimeError"] * 3, outcomes
    assert len(calls) == 3, f"expected each caller to retry, saw {len(calls)}"


def _attempt(url):
    try:
        session_mod._twitch_vod_playback_sync_once(
            url, origin="auto", cache_key=None, prefer_height=720
        )
    except RuntimeError:
        return "RuntimeError"
    return "answered"
