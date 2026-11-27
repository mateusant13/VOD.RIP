"""Live tile frames: SSRF guard, decode, and the 30 s bucket.

The strip's thumbnails could not refresh on the owner's 30 s beat because the
platform CDN URLs answer `max-age=300` and ignore cache-busting queries
(measured 2026-11-24, byte-identical bodies 32 s apart). The fix reads the
newest segment of OUR live rung and decodes one frame, so these tests assert
the two properties that matter: an off-platform URL never opens a socket, and
a real live rung yields a real JPEG.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import live_frame  # noqa: E402


def test_allowed_src_blocks_loopback_and_metadata() -> None:
    assert live_frame.allowed_src("https://sae11.playlist.ttvnw.net/v1/playlist/x.m3u8")
    assert live_frame.allowed_src("https://b3817.j.cloudfront.hls.ttvnw.net/v1/segment/x.ts")
    for bad in (
        "http://127.0.0.1:7903/api/channels",
        "https://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://evil.example.com/x.m3u8",
        "https://twitch.tv.evil.example/x.m3u8",
        "",
    ):
        assert not live_frame.allowed_src(bad), bad


def test_lowest_variant_and_last_segment() -> None:
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000\nhttps://a/lo.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3000000\nhttps://a/hi.m3u8\n"
    )
    assert live_frame._lowest_variant_url(master, "https://a/master.m3u8") == "https://a/lo.m3u8"
    assert live_frame._lowest_variant_url("#EXTM3U\n#EXTINF:2,\na.ts\n", "https://a/p.m3u8") is None


def _first_live_rung(server: str) -> str | None:
    """An entry's `preview_url` from the running app; None when nothing is live."""
    try:
        with urllib.request.urlopen(f"{server}/api/channels/live-status", timeout=120) as resp:
            payload = json.load(resp)
    # Nothing live / app not up: None is the documented answer for this probe.
    except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT
        return None
    for status in (payload.get("statuses") or {}).values():
        for entry in (status or {}).get("live") or []:
            url = entry.get("preview_url")
            if url and live_frame.allowed_src(url):
                return url
    return None


@pytest.mark.skipif(
    os.environ.get("VODRIP_LIVE_FRAME_E2E") != "1",
    reason="real-network test: set VODRIP_LIVE_FRAME_E2E=1 with the app on :7903",
)
def test_real_rung_decodes_a_jpeg_and_the_bucket_is_shared() -> None:
    server = os.environ.get("VODRIP_E2E_SERVER", "http://127.0.0.1:7903")
    src = _first_live_rung(server)
    if not src:
        # skip-until: 2026-12-15 needs VODRIP_LIVE_FRAME_E2E=1 and the app serving a live preview rung on :7903
        pytest.skip("no live entry with a preview rung on this server right now")

    t0 = time.time()
    first = live_frame.frame_jpeg(src)
    first_ms = (time.time() - t0) * 1000
    assert first, "frame_jpeg returned nothing for a live rung"
    # Strict body: a real JPEG, not an HTML error page or an empty buffer.
    assert first[:3] == b"\xff\xd8\xff", first[:16]

    t0 = time.time()
    again = live_frame.frame_jpeg(src)
    cached_ms = (time.time() - t0) * 1000
    assert again == first, "the 30 s bucket must serve the same frame"
    assert cached_ms < first_ms / 2, f"cache did not win: {first_ms:.0f} ms vs {cached_ms:.0f} ms"

def test_frame_route_never_occupies_the_shared_threadpool() -> None:
    """The decode blocks for seconds, so the route must be `async def` and run
    it on its OWN pool.

    MEASURED 2026-11-24: as a plain `def` route it ran on anyio's shared
    40-thread pool; a 9-tile strip asked for 9 decodes every 30 s and the
    cache-only `/api/channels/live-status` (36 ms idle) took 60-90 s from the
    shell, while the strip never painted. This arm fails if the route goes
    back to a sync `def`, which is the exact shape that starved the API.
    """
    import inspect

    from routers.live import _FRAME_POOL, live_frame

    assert inspect.iscoroutinefunction(live_frame), "live_frame must be async def"
    assert _FRAME_POOL._max_workers <= 4, "the decode pool must stay small and private"
