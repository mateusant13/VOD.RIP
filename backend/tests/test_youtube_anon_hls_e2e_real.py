"""The DASH-only YouTube answer must become a PLAYLIST, not an 8 s ffmpeg mux.

Objective, verbatim: "a YouTube video that only has DASH (no PO token) still
needs the local ffmpeg mux - wait_mux 1831 -> mux_ready 8242 ms". The mux is
the slow path by construction; the same video has an HLS master one player
request away from the anonymous clients, so `_prefer_anon_hls_over_the_mux`
swaps the answer.

This guard binds that swap to the real network and to real bytes: the upgraded
answer must carry an HLS master, and that master must lead to a playable
variant and a media segment (fMP4 or transport stream), which is what the
player actually attaches to.
"""
from __future__ import annotations

import time
import urllib.parse
import urllib.request

import pytest

# A video whose muxed progressive URL answers 403 for the anonymous clients -
# i.e. exactly the DASH-only case the objective names. Measured 2026-11-01.
DASH_ONLY_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _dash_only_ladder() -> dict:
    """A video-only DASH ladder: two heights, https googlevideo URLs, no audio.

    This is the shape `_youtube_info_is_dash_only_progressive` accepts - asserted
    below, so the fixture cannot drift away from the predicate it feeds.
    """
    return {
        "id": "dQw4w9WgXcQ",
        "title": "fixture",
        "formats": [
            {
                "format_id": "137",
                "protocol": "https",
                "url": "https://rr1.googlevideo.com/videoplayback?itag=137&mime=video%2Fmp4",
                "height": 1080,
                "vcodec": "avc1.640028",
                "acodec": "none",
                "ext": "mp4",
            },
            {
                "format_id": "136",
                "protocol": "https",
                "url": "https://rr1.googlevideo.com/videoplayback?itag=136&mime=video%2Fmp4",
                "height": 720,
                "vcodec": "avc1.4d401f",
                "acodec": "none",
                "ext": "mp4",
            },
        ],
    }


def _get(url: str, byte_range: str | None = None, timeout: float = 25.0) -> tuple[int, str, bytes]:
    headers = dict(_UA)
    if byte_range:
        headers["Range"] = byte_range
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.headers.get("content-type") or "", resp.read(200_000)


def test_the_fixture_is_what_the_predicate_calls_dash_only():
    from services.preview.session import _youtube_info_is_dash_only_progressive

    assert _youtube_info_is_dash_only_progressive(_dash_only_ladder())


def test_a_playlist_answer_is_left_alone():
    """The swap must not touch an answer that already plays."""
    from services.preview.session import _prefer_anon_hls_over_the_mux

    progressive = {
        "formats": [
            {
                "format_id": "18",
                "protocol": "https",
                "url": "https://rr1.googlevideo.com/videoplayback?itag=18",
                "height": 360,
                "vcodec": "avc1.42001E",
                "acodec": "mp4a.40.2",
                "ext": "mp4",
            }
        ]
    }
    assert _prefer_anon_hls_over_the_mux(progressive, None, "x", "https://y/0") is progressive


@pytest.mark.timeout(180)
def test_dash_only_answer_becomes_a_playable_hls_master():
    from services.preview.session import _prefer_anon_hls_over_the_mux
    from services.youtube_innertube import _info_carries_hls_master

    started = time.monotonic()
    upgraded = _prefer_anon_hls_over_the_mux(
        _dash_only_ladder(), None, "dQw4w9WgXcQ", DASH_ONLY_URL
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)

    assert _info_carries_hls_master(upgraded), (
        f"the DASH-only ladder was not upgraded to a playlist in {elapsed_ms} ms "
        f"(formats={[f.get('format_id') for f in upgraded.get('formats') or []]})"
    )
    master_url = next(
        f["url"]
        for f in upgraded["formats"]
        if (f.get("format_id") or "") == "hls-master"
        or (f.get("protocol") or "").startswith("m3u8")
    )

    status, ctype, body = _get(master_url)
    master_text = body.decode("utf-8", "replace")
    assert status == 200 and master_text.lstrip().startswith("#EXTM3U"), (
        f"{status} {ctype} {master_text[:120]!r}"
    )
    variants = [
        line.strip()
        for line in master_text.splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert variants, master_text[:400]

    variant_url = urllib.parse.urljoin(master_url, variants[0])
    status, ctype, vbody = _get(variant_url)
    assert status == 200, f"variant {status} {variant_url[:100]}"
    vtext = vbody.decode("utf-8", "replace")
    if vtext.lstrip().startswith("#EXTM3U"):
        segments = [
            line.strip()
            for line in vtext.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        assert segments, vtext[:400]
        segment_url = urllib.parse.urljoin(master_url, segments[0])
        status, ctype, sbody = _get(segment_url, byte_range="bytes=0-65535")
        assert status in (200, 206), f"segment {status} {segment_url[:100]}"
    else:
        sbody = vbody

    assert "yt-ump" not in ctype.lower(), f"SABR/protobuf body: {ctype}"
    assert b"ftyp" in sbody[:64] or b"moof" in sbody[:4096] or sbody[:1] == b"\x47", (
        f"not a playable media body: {sbody[:48]!r}"
    )
