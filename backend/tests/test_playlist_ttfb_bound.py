"""A playlist fetch must stop waiting when the upstream sends no headers.

Measured 2026-10-28 (§49.3 of runs/TC-20261027-preview-3s.md), Twitch's playlist
host, one afternoon:

    event=upstream_playlist  server_ms / ttfb_ms / status(200)
      20453/20453   8578/8578   8000/8000   6969/6969
      6000/5703     5844/5844   5657/5657   3640/3640

`server_ms == ttfb_ms` in every row — the app was waiting, not working. The 20.4 s
sample is **above hls.js's own 10 s `manifestLoadingTimeOut`**, so the browser had
already given up while the server kept an executor busy for a response nobody
would read. `_UPSTREAM_PLAYLIST_DEADLINE_SEC` bounds only the BODY: the read
watchdog starts counting once the response object exists, and the request call
that produces it (connect + TLS + headers) was unbounded.

These tests pin the three behaviours that make the bound safe:

1. `_open_with_ttfb` returns a fast response and raises for a stalled one;
2. a stalled live playlist is answered with the stale-but-usable rung, and
   with the cache if a concurrent refresh filled it;
3. with nothing usable the error names the stall and the route turns it into a
   retryable 503, not a "broken session" 502.
"""
from __future__ import annotations

import threading

import pytest

from services.preview import hls as H


def test_a_fast_open_is_returned_untouched():
    marker = object()
    assert H._open_with_ttfb(lambda: marker, 0.5, "u") is marker


def test_a_slow_open_raises_instead_of_waiting():
    release = threading.Event()
    try:
        with pytest.raises(H.UpstreamTtfbTimeout):
            H._open_with_ttfb(lambda: release.wait(5), 0.2, "slow.example/x.m3u8")
    finally:
        release.set()


def test_a_late_response_is_reaped_not_leaked():
    """The abandoned request must be closed when it finally lands."""
    started = threading.Event()
    release = threading.Event()

    class _Resp:
        closed = False

        def close(self):
            self.closed = True

    resp = _Resp()

    def _open():
        started.set()
        release.wait(5)
        return resp

    with pytest.raises(H.UpstreamTtfbTimeout):
        H._open_with_ttfb(_open, 0.2, "late.example/x.m3u8")
    assert started.is_set()
    release.set()
    for _ in range(100):
        if resp.closed:
            break
        threading.Event().wait(0.02)
    assert resp.closed, "the late response must be closed by the reaper"


class _Session:
    session_id = "sid"
    platform = "Twitch"
    is_live = True
    kind = "hls"
    master_url = "https://x/master.m3u8"


def _patch_playlist_path(monkeypatch, *, stale_seq, cached_seq):
    """Serve scripted answers from the cache and the stale rung, per call.

    A single fixed answer would make these tests vacuous: `proxy_playlist` checks
    the cache and the stale rung BEFORE it fetches, so a rung that is available
    up front is served there and the post-timeout fallback is never reached.
    (That is exactly how the first version of this file passed with the fallback
    deleted.) So both probes answer in sequence: nothing available on the first
    look, usable on the second — the thing a concurrent refresh does.
    """
    monkeypatch.setattr(H, "get_session", lambda sid: _Session())
    calls = {"cache": 0, "stale": 0}

    def _cached(session, url):
        i = calls["cache"]
        calls["cache"] += 1
        return cached_seq[i] if i < len(cached_seq) else None

    def _stale(session, url):
        i = calls["stale"]
        calls["stale"] += 1
        return stale_seq[i] if i < len(stale_seq) else None

    monkeypatch.setattr(H, "_playlist_cached", _cached)
    monkeypatch.setattr(H, "_live_stale_rung", _stale)
    monkeypatch.setattr(H, "_note_live_playlist_serve", lambda *a, **k: None)
    monkeypatch.setattr(H, "_inflight_begin", lambda key: (threading.Event(), True))
    monkeypatch.setattr(H, "_inflight_finished", lambda key, event: None)

    def _boom(session, url):
        raise H.UpstreamTtfbTimeout("Upstream sent no response headers within 4.0s")

    monkeypatch.setattr(H, "_proxy_playlist_fetch", _boom)
    return calls


def test_a_stalled_playlist_is_answered_with_the_stale_rung(monkeypatch):
    stale = b"#EXTM3U\n#EXTINF:2,\nresource?id=aa\n"
    calls = _patch_playlist_path(monkeypatch, stale_seq=[None, stale], cached_seq=[None])
    body, ctype, _headers, status = H.proxy_playlist("sid", "https://x/live.m3u8")
    assert status == 200
    assert body == stale
    assert ctype == "application/vnd.apple.mpegurl"
    assert calls["stale"] == 2, "the fallback must be the second look, not the first"


def test_a_refresh_that_landed_while_waiting_is_used_first(monkeypatch):
    cached = b"#EXTM3U\n#EXTINF:2,\nresource?id=cache\n"
    stale = b"#EXTM3U\n#EXTINF:2,\nresource?id=stale\n"
    _patch_playlist_path(monkeypatch, stale_seq=[None, stale], cached_seq=[None, cached])
    body, _ctype, _headers, status = H.proxy_playlist("sid", "https://x/live.m3u8")
    assert status == 200 and body == cached


def test_with_nothing_usable_the_error_names_the_stall(monkeypatch):
    _patch_playlist_path(monkeypatch, stale_seq=[None], cached_seq=[None])
    with pytest.raises(RuntimeError) as excinfo:
        H.proxy_playlist("sid", "https://x/live.m3u8")
    assert "stalled" in str(excinfo.value).lower()


def test_the_route_turns_a_stall_into_a_retryable_503():
    """A stall must read as "retry me", never as a generic 502."""
    from routers import preview as P

    for msg in (
        "Upstream playlist stalled: Upstream sent no response headers within 4.0s for https://x",
        "Upstream read timed out after 12s",
    ):
        err = P._hls_proxy_http_error(msg)
        assert err.status_code == 503, (msg, err.status_code)
        assert err.headers.get("Retry-After") == "1"

    # The other branches keep their meaning.
    assert P._hls_proxy_http_error("Rewritten playlist exceeds 33554432 byte cap").status_code == 413
    assert P._hls_proxy_http_error("nothing to see here").status_code == 502
    assert P._hls_proxy_http_error("googlevideo fetch failed").status_code == 503


def test_the_session_playlist_fetch_is_wrapped_in_the_bound(monkeypatch):
    """The bound is worthless if the real playlist fetch path does not use it.

    Without this, deleting the wrapper in `session._fetch_and_rewrite_playlist_streaming`
    would leave every test here green while the 20 s wait came back.
    """
    from services.preview import session as S

    release = threading.Event()

    def _hanging_open(session, url):
        release.wait(5)
        raise AssertionError("the bounded open should have given up first")

    monkeypatch.setattr(S, "_open_upstream_stream", _hanging_open)
    monkeypatch.setattr(H, "_UPSTREAM_PLAYLIST_TTFB_SEC", 0.2)
    monkeypatch.setattr(H, "_UPSTREAM_CONNECT_TIMEOUT_SEC", 0.2, raising=False)
    monkeypatch.setattr(H, "_UPSTREAM_READ_TIMEOUT_SEC", 0.2, raising=False)
    try:
        with pytest.raises(H.UpstreamTtfbTimeout):
            S._fetch_and_rewrite_playlist_streaming(
                _Session(), "https://x.ttvnw.net/v1/playlist/abc.m3u8",
            )
    finally:
        release.set()
