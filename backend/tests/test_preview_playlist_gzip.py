"""A VOD media playlist is compressed on the way to the player.

Measured 2026-10-28 on the `vod` arm (12-hour Twitch VOD, page timeline): the
proxied media playlist is ~430 KB of `#EXTM3U` text listing 3 329 segments, and
it cost 472–1 090 ms of a 3 485–5 937 ms time-to-first-frame — the second largest
single item after the 917 KB first segment. The browser must download and parse
all of it before it can request a fragment, so shrinking it is a real first-frame
win with no protocol change.

The rules these tests pin:

1. a large `#EXTM3U` body is gzipped when the client advertises gzip;
2. it is NOT touched when the client does not (no silent breakage);
3. a small playlist (live rungs are ~4 KB) is NOT compressed — the CPU is not
   worth the bytes;
4. a video fragment (not `#EXTM3U`) is NEVER compressed, whatever its size;
5. a stale upstream `Content-Length` never survives into the gzipped response.
"""
from __future__ import annotations

import gzip

import pytest
from starlette.requests import Request

from routers.preview import _PLAYLIST_GZIP_MIN_BYTES, _playlist_response


def _request(accept_encoding: str | None = "gzip, deflate") -> Request:
    headers = [] if accept_encoding is None else [
        (b"accept-encoding", accept_encoding.encode()),
    ]
    return Request({"type": "http", "method": "GET", "path": "/x", "headers": headers})


def _playlist(segments: int) -> bytes:
    body = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10"]
    for i in range(segments):
        body.append("#EXTINF:10.000,")
        body.append(f"resource?id={i:016x}")
    return ("\n".join(body) + "\n").encode()


def test_a_large_playlist_is_gzipped_for_a_gzip_client():
    raw = _playlist(3000)
    assert len(raw) > _PLAYLIST_GZIP_MIN_BYTES
    resp = _playlist_response(_request(), raw, "application/vnd.apple.mpegurl", 200, {})
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.headers["vary"] == "Accept-Encoding"
    assert gzip.decompress(resp.body) == raw
    assert len(resp.body) * 5 < len(raw), "gzip must be worth the CPU on this body"


def test_the_length_header_describes_the_encoded_body():
    raw = _playlist(3000)
    resp = _playlist_response(
        _request(), raw, "application/vnd.apple.mpegurl", 200,
        {"Content-Length": str(len(raw)), "Content-Encoding": "identity"},
    )
    assert resp.headers["content-encoding"] == "gzip"
    assert int(resp.headers["content-length"]) == len(resp.body)


def test_a_client_without_gzip_gets_the_plain_body():
    raw = _playlist(3000)
    resp = _playlist_response(_request(None), raw, "application/vnd.apple.mpegurl", 200, {})
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert resp.body == raw


def test_a_small_playlist_is_left_alone():
    raw = _playlist(3)
    assert len(raw) < _PLAYLIST_GZIP_MIN_BYTES
    resp = _playlist_response(_request(), raw, "application/vnd.apple.mpegurl", 200, {})
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert resp.body == raw


def test_a_video_fragment_is_never_compressed():
    raw = b"\x47\x40\x11\x10" + b"\x00" * (_PLAYLIST_GZIP_MIN_BYTES * 4)
    resp = _playlist_response(_request(), raw, "video/mp2t", 200, {})
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert resp.body == raw


def test_a_str_body_is_passed_through_uncompressed():
    """Only BYTES are compressed. `proxy_playlist` always returns bytes, but a
    regression that hands this a str must not be silently re-encoded — the
    gzip decision is made on bytes, never on `repr(...)` of something else."""
    text = _playlist(3000).decode()
    resp = _playlist_response(_request(), text, "application/vnd.apple.mpegurl", 200, {})
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert resp.body.decode() == text
