"""A LIVE media playlist must never inherit the master's 60 s cache TTL.

Measured 2026-10-31 on the owner's own session (§112): for YouTube live the
resolved entry URL *is* the media playlist (the googlevideo manifest serves
segments directly), but `_playlist_ttl_for` returned the master TTL for it
because it compared URLs and not the body. The server then answered the same
`MEDIA-SEQUENCE:1125` body on 14 consecutive player reloads and the preview
froze at `currentTime` 29.89 s with no error and nothing in flight.

The long TTL is correct for a real master (#EXT-X-STREAM-INF: a stable rung
list) and lethal for a media playlist that moves every target duration. These
tests pin both halves plus the consequence the player actually pays: a media
body cached a few seconds ago must NOT be served again.
"""

from __future__ import annotations

import pathlib
import sys
import time
from types import SimpleNamespace

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview import hls as H  # noqa: E402
from services.preview.session import (  # noqa: E402
    LIVE_MASTER_PLAYLIST_TTL_SEC,
    PLAYLIST_REWRITE_TTL_SEC,
)

_MASTER_URL = "/api/preview/hls/sid/master?id=m0"

_MASTER_BODY = (
    b"#EXTM3U\n"
    b"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480\n"
    b"variant480.m3u8\n"
    b"#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
    b"variant720.m3u8\n"
)

_MEDIA_BODY = (
    b"#EXTM3U\n"
    b"#EXT-X-VERSION:3\n"
    b"#EXT-X-TARGETDURATION:2\n"
    b"#EXT-X-MEDIA-SEQUENCE:1125\n"
    b"#EXTINF:2.000,\n"
    b"seg1125.m4s\n"
    b"#EXTINF:2.000,\n"
    b"seg1126.m4s\n"
)


def _session(*, is_live: bool, entry_body: bytes | None = None, ttl_sec: float = 0.0):
    """A session whose MASTER URL is also its resolved ENTRY (the YouTube live
    shape). `entry_body` seeds the rewritten-playlist cache, which is where a
    still-unfetched master body would be read from."""
    sess = SimpleNamespace(
        is_live=is_live,
        master_url=_MASTER_URL,
        master_text="",
        playlist_ttl_sec=ttl_sec,
        rewritten_playlists={},
    )
    if entry_body is not None:
        sess.rewritten_playlists[_MASTER_URL] = (entry_body, time.time())
    return sess


def test_a_live_media_playlist_entry_does_not_get_the_master_ttl():
    """The defect itself: URL equality is not body identity."""
    sess = _session(is_live=True, entry_body=_MEDIA_BODY)
    assert H._playlist_ttl_for(sess, _MASTER_URL) == PLAYLIST_REWRITE_TTL_SEC, (
        "a MEDIA playlist served at the master URL moves every target duration; "
        f"a {LIVE_MASTER_PLAYLIST_TTL_SEC}s TTL freezes the live edge"
    )


def test_a_live_entry_with_the_session_target_duration_uses_it():
    sess = _session(is_live=True, entry_body=_MEDIA_BODY, ttl_sec=2.0)
    assert H._playlist_ttl_for(sess, _MASTER_URL) == 2.0, (
        "a media playlist is cached for the session's own target duration"
    )


def test_a_real_live_master_keeps_the_long_ttl():
    sess = _session(is_live=True, entry_body=_MASTER_BODY)
    assert H._playlist_ttl_for(sess, _MASTER_URL) == LIVE_MASTER_PLAYLIST_TTL_SEC, (
        "a rung list does not move, so the master keeps its minute"
    )


def test_a_live_master_text_on_the_session_is_honoured():
    """The session's own master_text is the authority when it is already read."""
    sess = _session(is_live=True)
    sess.master_text = _MASTER_BODY.decode()
    assert H._playlist_ttl_for(sess, _MASTER_URL) == LIVE_MASTER_PLAYLIST_TTL_SEC
    sess.master_text = _MEDIA_BODY.decode()
    assert H._playlist_ttl_for(sess, _MASTER_URL) == PLAYLIST_REWRITE_TTL_SEC


def test_a_stale_media_body_is_not_served_again():
    """The player-visible consequence: a 3 s old media playlist is stale."""
    sess = _session(is_live=True, entry_body=_MEDIA_BODY)
    sess.rewritten_playlists[_MASTER_URL] = (_MEDIA_BODY, time.time() - 3.0)
    assert H._playlist_cached(sess, _MASTER_URL) is None, (
        "serving a 3 s old media playlist re-freezes the live edge"
    )


def test_a_fresh_master_body_is_still_served():
    """Positive control: the same 3 s age is FINE for a rung list."""
    sess = _session(is_live=True, entry_body=_MASTER_BODY)
    sess.rewritten_playlists[_MASTER_URL] = (_MASTER_BODY, time.time() - 3.0)
    assert H._playlist_cached(sess, _MASTER_URL) is not None, (
        "the short TTL must not have replaced the master's minute"
    )


def test_a_vod_session_is_unchanged():
    sess = _session(is_live=False, entry_body=_MEDIA_BODY)
    assert H._playlist_ttl_for(sess, _MASTER_URL) == PLAYLIST_REWRITE_TTL_SEC, (
        "a VOD session never had the master TTL and must not acquire it"
    )


def test_a_stale_media_playlist_at_the_master_url_is_served_instantly(monkeypatch):
    """The click's manifest fetch must not block on a media playlist that IS the entry.

    Measured 2026-11-01 on the YouTube live click path: `GET master.m3u8` at
    click+320 finished at click+3 267 - a 2 947 ms upstream fetch out of a
    5 464 ms first frame - because the stale serve refused every URL equal to
    `master_url`, and for YouTube live that URL carries a MEDIA playlist.
    """
    refreshes = []
    monkeypatch.setattr(H, "_refresh_playlist_async", lambda sid, url, **kw: refreshes.append(url))
    sess = _session(is_live=True, entry_body=_MEDIA_BODY)
    sess.rewritten_playlists[_MASTER_URL] = (_MEDIA_BODY, time.time() - 3.0)

    served = H._live_stale_rung(sess, _MASTER_URL)

    assert served == _MEDIA_BODY, "a 3 s old media playlist is inside the stale grace and must be served"
    assert refreshes == [_MASTER_URL], "the stale serve must refresh behind the player, not instead of it"


def test_a_stale_real_master_at_the_master_url_is_still_refused(monkeypatch):
    """Negative control: a real master's rung URLs are signed per response."""
    refreshes = []
    monkeypatch.setattr(H, "_refresh_playlist_async", lambda sid, url, **kw: refreshes.append(url))
    sess = _session(is_live=True, entry_body=_MASTER_BODY)
    sess.rewritten_playlists[_MASTER_URL] = (_MASTER_BODY, time.time() - 3.0)

    assert H._live_stale_rung(sess, _MASTER_URL) is None
    assert refreshes == []
