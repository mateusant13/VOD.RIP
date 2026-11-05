"""The VOD/archive prewarm must hand its playlist bytes to the player.

Measured motive (runs/TC-20261027-preview-3s.md §48.2, page timeline on the real
route): the first media-playlist request of a Twitch VOD preview cost
**429 960 B in 472–1 090 ms** — and `_prewarm_session` had already downloaded that
exact playlist a moment earlier and discarded the bytes, because it only warmed
segments. The live warm has seeded the rewritten rung into the playlist cache since
§16; the VOD warm did not.

A seed is only useful if it is the shape the player will be served: `proxy_playlist`
returns the **rewritten** body (proxied segment URLs), never the raw upstream one.
So these tests assert the stored body is rewritten, not merely present.
"""
from __future__ import annotations

import time

import pytest

from services.preview import session as S


MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nrung.m3u8\n"
RUNG = (
    "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
    "#EXTINF:4.0,\nhttps://video.example/seg-0.ts\n"
    "#EXTINF:4.0,\nhttps://video.example/seg-1.ts\n"
)


class _Session:
    session_id = "sess0123456789"
    platform = "Twitch"
    is_live = False
    kind = "hls"
    custom_master = False
    master_url = "https://video.example/master.m3u8"
    entry_url = "https://video.example/rung.m3u8"
    playlist_ttl_sec = 30.0
    master_text = ""
    allowed_hosts = {"video.example"}
    growing_vod = False

    def __init__(self):
        self.playlist_cache: dict = {}

    def touch(self, *a, **k):
        return None


@pytest.fixture()
def wired(monkeypatch):
    sess = _Session()
    stored: list = []
    segments: list = []

    monkeypatch.setattr(S, "get_session", lambda sid: sess)

    def _cache_playlist(session, url, body, now):
        session.playlist_cache[url] = (body, now)
        stored.append((url, body))
        return True

    monkeypatch.setattr(S, "_cache_playlist", _cache_playlist)

    def _get_bytes(session, url):
        if url == sess.entry_url:
            return RUNG.encode(), "application/vnd.apple.mpegurl", {}, 200
        return MASTER.encode(), "application/vnd.apple.mpegurl", {}, 200

    # `_prewarm_session` imports these two from hls INSIDE the function, so the
    # seam to patch is the hls module, not this one.
    import services.preview.hls as H

    monkeypatch.setattr(H, "_http_get_bytes", _get_bytes)
    monkeypatch.setattr(H, "proxy_segment", lambda sid, url: segments.append(url))

    monkeypatch.setattr(
        S, "_rewrite_playlist",
        # `**kw`: `_rewrite_playlist` gained `parsed=` (one walk per warm), and a
        # fixture with the old signature raises inside the seed's try/except, so
        # the warm silently seeds NOTHING instead of failing loudly.
        lambda content, session, url, **kw: content.replace(
            "https://video.example/seg-", "/api/preview/hls/x/raw?u=https%3A%2F%2Fvideo.example%2Fseg-"
        ),
    )
    return sess, stored, segments


def test_the_playlist_is_seeded_for_the_player(wired):
    sess, stored, _segments = wired
    S._prewarm_session("sess0123456789", 0.0)
    assert sess.entry_url in sess.playlist_cache, "the prewarm must seed the media playlist"


def test_the_seeded_body_is_the_rewritten_one(wired):
    """A raw body would be served to the player unproxied — worse than a miss."""
    sess, _stored, _segments = wired
    S._prewarm_session("sess0123456789", 0.0)
    body, _now = sess.playlist_cache[sess.entry_url]
    assert b"/api/preview/hls/" in body
    assert b"https://video.example/seg-0.ts" not in body


def test_the_seed_is_cheap_because_the_bytes_were_already_fetched(wired, monkeypatch):
    """No second upstream fetch: the seed reuses the text the warm already holds."""
    sess, _stored, _segments = wired
    import services.preview.hls as H

    calls: list = []
    orig = H._http_get_bytes

    def _counting(session, url):
        calls.append(url)
        return orig(session, url)

    monkeypatch.setattr(H, "_http_get_bytes", _counting)
    S._prewarm_session("sess0123456789", 0.0)
    assert calls.count(sess.entry_url) == 1, calls


def test_segments_are_still_warmed(wired):
    """Seeding must not replace the work the warm already did."""
    _sess, _stored, segments = wired
    S._prewarm_session("sess0123456789", 0.0)
    assert any("seg-" in s for s in segments), segments


def test_a_failing_seed_does_not_break_the_warm(wired, monkeypatch):
    _sess, _stored, segments = wired

    def _boom(*a, **k):
        raise RuntimeError("cache refused")

    monkeypatch.setattr(S, "_cache_playlist", _boom)
    S._prewarm_session("sess0123456789", 0.0)  # must not raise
    assert segments, "the segment warm must still have run"


# ---------------------------------------------------------------------------
# The guard that made all of the above dead code for Twitch VOD
# ---------------------------------------------------------------------------

def test_a_synthetic_master_with_a_playlist_entry_is_still_warmed(wired):
    """Twitch VOD builds a synthetic master too, but its entry URL is a real
    index-dvr.m3u8. Refusing to warm it cost the arm 1 090-1 313 ms."""
    sess, _stored, segments = wired
    sess.custom_master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n/api/preview/hls/x/resource?id=1\n"
    S._prewarm_session("sess0123456789", 0.0)
    assert sess.entry_url in sess.playlist_cache
    assert segments, "segments must still be warmed for a synthetic-master VOD"


def test_a_synthetic_master_pointing_at_a_media_file_is_refused(wired):
    """The guard exists because entry_url can be a multi-GB file: never fetch it."""
    sess, _stored, segments = wired
    sess.custom_master = "#EXTM3U\n#EXTINF:4.0,\n/api/preview/hls/x/resource?id=1\n"
    sess.entry_url = "https://video.example/whole-vod.mp4"
    fetched: list = []

    import services.preview.hls as H
    orig = H._http_get_bytes

    def _counting(session, url):
        fetched.append(url)
        return orig(session, url)

    H._http_get_bytes = _counting
    try:
        S._prewarm_session("sess0123456789", 0.0)
    finally:
        H._http_get_bytes = orig
    assert fetched == [], "a multi-GB entry URL must not be touched"
    assert segments == []
