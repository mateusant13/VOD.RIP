"""The live MASTER keeper must also cover tiles nobody has clicked yet.

WHY THIS TEST EXISTS (measured 2026-10-30)

A click on an un-clicked live tile paid the master upstream fetch inside its 3 s
budget:

    GET /api/preview/hls/<sid>/master.m3u8   click+281 -> click+3108   (2 827 ms)

`live_sessions_for_keepwarm` only refreshes masters for sessions whose player
asked for something in the last 90 s, and a warm tile has never been asked for
anything — so the one population that pays the cost was the one excluded.

The first version of the fix had three holes, all found by review the same day and
pinned here: it re-fetched ABANDONED sessions forever (and its own refresh stamped
`last_access`, promoting them into the uncapped watched set), it skipped the COLD
master of a session still inside its first 90 s, and it could retry a dead cold
upstream twelve times a minute.

These cases are pure bookkeeping (no network, no cache, no clock): they pin the
properties that make the widened pass safe.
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
    touches: list = []

    def _refresh(sid, url, *, touch=True):
        refreshed.append(sid)
        touches.append(touch)

    monkeypatch.setattr(hls, "_refresh_playlist_async", _refresh)
    monkeypatch.setattr(hls, "_LIVE_COLD_ATTEMPTS", {})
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


def test_a_watched_session_cold_master_is_warmed(monkeypatch):
    """A session inside its first 90 s with NO cache entry is warmed.

    This is the window a fresh create lives in. The watched loop used to require
    `entry is not None`, so a create whose own warm failed was warmed by neither
    loop and the first click paid the full upstream fetch.
    """
    sessions = {"fresh": _FakeSession("fresh", touched_s_ago=2)}
    assert _run_pass(monkeypatch, sessions) == ["fresh"]


def test_a_failed_cold_fetch_is_not_retried_every_tick(monkeypatch):
    """A cold master that never lands is retried at most once per floor."""
    sessions = {"fresh": _FakeSession("fresh", touched_s_ago=2)}
    monkeypatch.setattr(hls, "_refresh_playlist_async", lambda *a, **k: None)
    monkeypatch.setattr(hls, "_LIVE_COLD_ATTEMPTS", {})
    monkeypatch.setattr(_manager, "_sessions", sessions)
    hls._live_keepwarm_pass()
    assert hls._LIVE_COLD_ATTEMPTS.get("fresh") is not None
    first = hls._LIVE_COLD_ATTEMPTS["fresh"]
    hls._live_keepwarm_pass()  # immediately again: same stamp, no new attempt
    assert hls._LIVE_COLD_ATTEMPTS["fresh"] == first
    assert hls.LIVE_KEEPWARM_COLD_RETRY_SEC >= hls.LIVE_KEEPWARM_TICK_SEC


def test_vod_sessions_never_enter_the_live_keeper(monkeypatch):
    sessions = {"vod": _with_master(_FakeSession("vod", live=False), 45.0)}
    assert _run_pass(monkeypatch, sessions) == []


def test_unclicked_tiles_are_warmed_oldest_first_and_capped(monkeypatch):
    """A tile with no fresh master is warmed, bounded per pass.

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


def test_an_abandoned_session_is_never_warmed(monkeypatch):
    """A closed popup the reaper has not reached must cost nothing."""
    sessions = {
        "abandoned": _with_master(
            _FakeSession("abandoned", touched_s_ago=hls.LIVE_KEEPWARM_TILE_MAX_IDLE_SEC + 60),
            45.0,
        )
    }
    assert _run_pass(monkeypatch, sessions) == []


def test_a_tile_refresh_does_not_claim_the_session_was_accessed(monkeypatch):
    """The keeper is not a player: it must not stamp `last_access`.

    Otherwise its own refresh promotes the tile into the uncapped watched set and
    an abandoned session is re-fetched every 40 s forever.
    """
    touches: list = []

    def _refresh(sid, url, *, touch=True):
        touches.append(touch)

    monkeypatch.setattr(hls, "_refresh_playlist_async", _refresh)
    monkeypatch.setattr(hls, "_LIVE_COLD_ATTEMPTS", {})
    monkeypatch.setattr(
        _manager, "_sessions", {"tile": _FakeSession("tile", touched_s_ago=300)}
    )
    hls._live_keepwarm_pass()
    assert touches == [False]
