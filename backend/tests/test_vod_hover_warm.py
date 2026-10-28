"""Hover warm for a Twitch VOD resolve — the one preview path that had none.

Measured context (runs/TC-20261027-preview-3s.md §48.2): a Twitch VOD preview
spent **409–1 069 ms** in `POST /api/preview/session` before it could ask for a
single playlist byte, and that POST is where the GQL resolve happens. YouTube
rows warm InnerTube on hover (grid row and row Preview button) and live tiles
warm their own session, so a Twitch/Kick VOD row was the only preview with a cold
resolve on click.

These tests pin the two things a warm must never do — create a session, or turn a
swept mouse into a resolve storm — as well as the one thing it must do.
"""
from __future__ import annotations

import pytest

from routers import preview as P


class _Req:
    def __init__(self, url: str, platform: str = ""):
        self.url = url
        self.platform = platform


def _run(coro):
    import asyncio

    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fresh_window(monkeypatch):
    monkeypatch.setattr(P, "_warm_recent", {})
    called: list[tuple] = []

    class _InlineThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._target = target
            called.append(("thread", name))

        def start(self):
            if self._target is not None:
                self._target()  # run inline so the test can see the resolve

        def join(self, timeout=None):
            return None

    def _fake_thread(target=None, name=None, daemon=None):
        return _InlineThread(target=target, name=name, daemon=daemon)

    monkeypatch.setattr(P.threading, "Thread", _fake_thread)
    return called


def _stub_resolver(monkeypatch):
    import services.twitch_gql_service as G

    calls: list[tuple] = []

    def _sync(url, *, origin="auto", force_refresh=False):
        calls.append((url, origin))
        return ("https://master", {}, [])

    monkeypatch.setattr(G, "get_vod_playback_sync", _sync)
    return calls


def test_a_twitch_vod_hover_resolves_once(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/123456")))
    assert out.get("warmed") is True and out.get("queued") is True
    assert calls == [("https://www.twitch.tv/videos/123456", "auto")]


def test_a_second_hover_inside_the_window_does_not_resolve_again(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/999")))
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/999")))
    assert out.get("coalesced") is True
    assert len(calls) == 1, calls


def test_a_different_vod_still_resolves(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/1")))
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/2")))
    assert len(calls) == 2


def test_kick_is_refused_because_its_preview_is_a_capture(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://kick.com/video/abc", platform="kick")))
    assert out.get("warmed") is False
    assert "capture" in str(out.get("reason"))
    assert calls == []


def test_youtube_is_not_this_endpoint(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://www.youtube.com/watch?v=abcdefghijk", platform="youtube")))
    assert out.get("warmed") is False
    assert calls == []


def test_a_failing_resolve_never_raises(monkeypatch):
    import services.twitch_gql_service as G

    def _boom(*a, **k):
        raise RuntimeError("GQL 500")

    monkeypatch.setattr(G, "get_vod_playback_sync", _boom)
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/777")))
    # The endpoint answered before the resolve ran, and the failure stayed inside.
    assert out.get("queued") is True


def test_the_warm_creates_no_session(monkeypatch):
    """A hover is not a click: nothing may open a preview session."""
    _stub_resolver(monkeypatch)
    opened: list = []
    monkeypatch.setattr(P, "get_session", lambda sid: opened.append(sid), raising=False)
    src_open = getattr(P, "create_session", None)
    if src_open is not None:
        monkeypatch.setattr(P, "create_session", lambda *a, **k: opened.append(a), raising=False)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/555")))
    assert opened == []
