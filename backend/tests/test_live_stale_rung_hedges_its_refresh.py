"""A stale live rung must bridge to the refresh it kicks, not freeze the edge.

Measured 2026-11-26 15:17:35 UTC on the owner's own Kick open (ledger
``state/preview-timing.jsonl``): the player's playlist reload was answered
``playlist_serve path=stale_rung age_ms=5011`` with ``#EXT-X-MEDIA-SEQUENCE:1156``
— the generation the player already held — while the refresh that same serve
kicked landed ``seq=1158`` **107 ms** later. A reload that returns the body the
player already has does not advance the live edge, which is exactly what the
reload was asking for; the refresh only warms a cache that expires (2 s TTL)
before the next read, so a watching player is one refresh behind forever.

The arms drive the real ``_proxy_playlist_inner`` decision path. Only the network
leaf (``_proxy_playlist_fetch``) and the background pool
(``_refresh_playlist_async``) are replaced; the cache, ``_live_stale_rung`` and
the serving choice all run for real.
"""

from __future__ import annotations

import threading
import time

from services.preview import hls as H
from services.preview import session as S

RUNG = "https://cdn.example/live/160/index.m3u8"
OLD = (
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
    b"#EXT-X-MEDIA-SEQUENCE:1156\n#EXTINF:2.0,\nseg1156.ts\n"
)
NEW = (
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
    b"#EXT-X-MEDIA-SEQUENCE:1158\n#EXTINF:2.0,\nseg1158.ts\n"
)
_REAL_FETCH = H._proxy_playlist_fetch


_SESSION_SEQ = {"n": 0}


def _session() -> S.PreviewSession:
    # A UNIQUE id per arm: `_HIGHEST_SERVED_SEQ` is keyed by (session, url) and
    # is process-global, so a shared id made arm 2 inherit arm 1's served
    # sequence (1158) and refuse its own 1156 body as a backwards jump — a
    # cross-arm leak, not a product defect.
    _SESSION_SEQ["n"] += 1
    sess = S.PreviewSession(
        session_id=f"live-hedge-{_SESSION_SEQ['n']}",
        vod_url="https://cdn.example/live/master.m3u8",
        master_url="https://cdn.example/live/master.m3u8",
        entry_url="https://cdn.example/live/master.m3u8",
        platform="kick",
        kind="hls",
        is_live=True,
        playlist_ttl_sec=S.LIVE_MEDIA_PLAYLIST_TTL_SEC,
    )
    sess.live_open_at = time.time()
    with S._manager._lock:
        S._manager._sessions[sess.session_id] = sess
    return sess


def _stale_entry(sess) -> None:
    """The owner's entry: 5 011 ms old, past the 2 s TTL, inside the 8 s grace."""
    H._playlist_cache(sess)[RUNG] = (
        OLD,
        time.time() - (S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 3.0),
    )


def _serve_while_refresh_lands_after(sess, delay: float):
    """Own the in-flight marker, land NEW after `delay`, then serve once."""
    upstream = {"calls": 0}

    def no_fetch(session, url):
        upstream["calls"] += 1
        raise AssertionError(
            "the player's request paid its own upstream fetch instead of bridging "
            "the stale body to the refresh it had already kicked"
        )

    H._proxy_playlist_fetch = no_fetch
    key = H._inflight_key(sess, RUNG)
    event, is_leader = H._inflight_begin(key)
    assert is_leader, "the test owns the in-flight marker before the request"

    def leader() -> None:
        time.sleep(delay)
        H._playlist_cache(sess)[RUNG] = (NEW, time.time())
        H._inflight_finished(key, event)

    thread = threading.Thread(target=leader)
    thread.start()
    started = time.monotonic()
    try:
        body, ctype, _headers, status = H._proxy_playlist_inner(sess.session_id, RUNG)
    finally:
        served_in = time.monotonic() - started
        thread.join()
        H._proxy_playlist_fetch = _REAL_FETCH
    return body, ctype, status, upstream, served_in


def test_a_stale_rung_hands_back_the_refresh_that_lands_inside_the_hedge(monkeypatch):
    """RED before the fix: the refresh lands in 100 ms (measured 107 ms) and the
    player must receive it, not the generation it already held."""
    sess = _session()
    _stale_entry(sess)
    monkeypatch.setattr(H, "_refresh_playlist_async", lambda sid, url: None)

    body, ctype, status, upstream, served_in = _serve_while_refresh_lands_after(sess, 0.10)

    assert status == 200
    assert ctype == "application/vnd.apple.mpegurl"
    assert b"#EXT-X-MEDIA-SEQUENCE:1158" in body, (
        "the player was handed the generation it already held while the current "
        "one was 100 ms away — that is the 2026-11-26 15:17:35 edge freeze"
    )
    assert upstream["calls"] == 0
    assert served_in < getattr(H, "LIVE_STALE_HEDGE_SEC", 0.15) + 0.10, f"serve took {served_in:.3f}s"


def test_a_refresh_that_misses_the_hedge_still_answers_with_the_stale_body(monkeypatch):
    """The bridge is bounded: a refresh slower than the hedge costs the stale body,
    never an error, never an upstream fetch on the request path, never a long wait."""
    sess = _session()
    _stale_entry(sess)
    monkeypatch.setattr(H, "_refresh_playlist_async", lambda sid, url: None)

    body, _ctype, status, upstream, served_in = _serve_while_refresh_lands_after(sess, 0.40)

    assert status == 200
    assert b"#EXT-X-MEDIA-SEQUENCE:1156" in body
    assert upstream["calls"] == 0
    assert served_in < getattr(H, "LIVE_STALE_HEDGE_SEC", 0.15) + 0.15, (
        f"the bridge outlived its own hedge ({served_in:.3f}s)"
    )
