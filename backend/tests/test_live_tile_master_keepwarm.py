"""The live MASTER keeper must also cover tiles nobody has clicked yet.

WHY THIS TEST EXISTS (measured 2026-10-30)

A click on an un-clicked live tile paid the master upstream fetch inside its 3 s
budget:

    GET /api/preview/hls/<sid>/master.m3u8   click+281 -> click+3108   (2 827 ms)

`live_sessions_for_keepwarm` only refreshes masters for sessions whose player
asked for something in the last 90 s, and a warm tile has never been asked for
anything — so the one population that pays the cost was the one excluded.

These cases are pure bookkeeping (no network, no cache, no clock): they pin the
three properties that make the widened pass safe.
"""

from __future__ import annotations

import time

from services.preview import hls
from services.preview.session import _manager


class _FakeSession:
    def __init__(self, sid: str, *, live: bool = True, touched_s_ago: float = 1e9) -> None:
        self.session_id = sid
        self.is_live = live
        self.closed = False
        self.master_url = f"https://example.invalid/{sid}.m3u8"
        self.last_access = time.time() - touched_s_ago
        self.platform = "Twitch"
        self.rewritten_playlists: dict = {}


def _run_pass(monkeypatch, sessions: dict) -> list:
    refreshed: list = []
    monkeypatch.setattr(
        hls, "_refresh_playlist_async", lambda sid, url: refreshed.append(sid)
    )
    monkeypatch.setattr(_manager, "_sessions", sessions)
    hls._live_keepwarm_pass()
    return refreshed


def _with_master(session: _FakeSession, age_s: float) -> _FakeSession:
    session.rewritten_playlists[session.master_url] = (b"#EXTM3U", time.time() - age_s)
    return session


def test_watched_session_is_still_refreshed(monkeypatch):
    """The original behaviour: a watched session's lapsed master is refreshed."""
    sessions = {"watched": _with_master(_FakeSession("watched", touched_s_ago=1), 45.0)}
    assert _run_pass(monkeypatch, sessions) == ["watched"]


def test_vod_sessions_never_enter_the_live_keeper(monkeypatch):
    sessions = {"vod": _with_master(_FakeSession("vod", live=False), 45.0)}
    assert _run_pass(monkeypatch, sessions) == []


def test_unclicked_tiles_are_warmed_oldest_first_and_capped(monkeypatch):
    """The fix: a tile with no fresh master is warmed, bounded per pass.

    The cap is what keeps the 5 s tick from becoming an upstream storm on a
    Channels page full of live tiles; oldest-touched-first keeps it fair.
    """
    sessions = {f"tile{i}": _FakeSession(f"tile{i}", touched_s_ago=500 + i) for i in range(5)}
    refreshed = _run_pass(monkeypatch, sessions)
    assert refreshed == ["tile4", "tile3"]
    assert len(refreshed) == hls.LIVE_TILE_MASTER_REFRESH_PER_PASS


def test_a_fresh_tile_master_is_left_alone(monkeypatch):
    sessions = {"tile": _with_master(_FakeSession("tile", touched_s_ago=900), 1.0)}
    assert _run_pass(monkeypatch, sessions) == []
