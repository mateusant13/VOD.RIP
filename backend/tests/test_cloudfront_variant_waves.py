"""The cloudfront bypass must not pay for layouts it does not need.

Measured 2026-10-30: `cf_ms` was 1 594-4 515 ms on the bypass path, and that
path is exactly what a FIRST click pays on a sub-only Twitch VOD (usher refuses
those). The 14 candidate URLs were probed in one flat pass, so the 7
upload-non-partner URLs - which only exist for an unusual CDN layout - sat in
front of the answer for every ordinary VOD as dead weight.

Two waves fix that: the standard layout is probed first and the partner layout
ONLY when the standard one is dead. Both halves are tested here, because the
regression that matters is the silent one - a partner-layout-only VOD that stops
resolving because nothing ever probes that set again.
"""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import twitch_gql_service as G


META = {
    "seekPreviewsURL": "https://vod-secure.example/abc123/storyboards/1-strip-320x180.jpg",
    "broadcastType": "ARCHIVE",
    "owner": {"login": "somechannel"},
    "createdAt": "2026-10-01T00:00:00Z",
}


class _Resp:
    status = 200
    def __init__(self, body: bytes):
        self._body = body
    def read(self, n: int = -1):
        return self._body[:n] if n and n > 0 else self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _Opener:
    """Answers 200 for every URL NOT under `dead_prefix` - a CDN with one layout."""
    def __init__(self, dead_prefix: str):
        self.dead_prefix = dead_prefix
        self.seen: list = []
    def open(self, req, timeout=10):
        url = req.full_url
        self.seen.append(url)
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        if path.startswith(self.dead_prefix.lstrip("/")):
            raise G.urllib.error.HTTPError(url, 403, "no", {}, None)
        return _Resp(b"#EXTM3U\n")


def test_the_standard_layout_alone_skips_the_partner_wave():
    opener = _Opener(dead_prefix="/somechannel/")
    with patch.object(G, "_GQL_OPENER", opener):
        variants = G._resolve_cloudfront_variants("1234", META)
    seen = opener.seen

    assert variants, "the standard layout answered and must still produce variants"
    assert not [u for u in seen if "/somechannel/" in u], (
        f"the partner layout was probed although the standard one answered: {seen}"
    )
    assert len(seen) == len(G._RESOLUTION_CANDIDATES), seen


def test_a_dead_standard_layout_falls_through_to_the_partner_wave():
    opener = _Opener(dead_prefix="/abc123/")
    with patch.object(G, "_GQL_OPENER", opener):
        variants = G._resolve_cloudfront_variants("1234", META)
    seen = opener.seen

    partner = [u for u in seen if "/somechannel/" in u]
    assert variants, "the partner layout answered and must still produce variants"
    assert partner, f"the partner wave never ran: {seen}"
    assert all("/somechannel/1234/abc123/" in v["url"] for v in variants), variants
    assert len({v["height"] for v in variants}) == len(variants), "a height must appear once"
