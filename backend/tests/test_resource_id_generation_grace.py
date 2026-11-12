"""A rung id from a SERVED playlist body must survive one rewrite of that body.

Measured 2026-11-12 (§78): the live keepwarm re-mints the master every 5 s, and
`_install_playlist_body` dropped the replaced body's ids at install. A player
holding a body served milliseconds earlier then asked for its rung and got
`404 Resource not found`:

    2026-11-12T04:30:34.013 "GET /api/preview/hls/dd05e1a939c83cad/resource?id=bb00d1540d14d38e" 404
    2026-11-12T04:30:34.284 "GET /api/preview/hls/96029f3056506ae9/resource?id=948b74439b9894c2" 404

while the master that minted those ids had answered in 4-5 ms (a cache hit).
The rule the old code assumed — "the player cannot ask for a replaced body's ids
without refetching the playlist" — is true for a VOD whose playlist is rewritten
once, and false for a live body re-minted under the player.

Two properties are pinned, both at the real callback:

1. generation N-1 still resolves after generation N is installed (the grace);
2. generation N-2 is GONE after the next install (memory stays bounded), so the
   fix cannot be "never evict".
"""

from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.playlist import _install_playlist_body  # noqa: E402
from types import SimpleNamespace  # noqa: E402

URL = "https://usher.ttvnw.net/api/channel/hls/x.m3u8"


def _session():
    return SimpleNamespace(resource_map={})


def test_replaced_body_ids_survive_one_rewrite():
    s = _session()
    gen1 = {"a1": "https://cdn/seg1.ts?token=1", "a2": "https://cdn/seg2.ts?token=1"}
    _install_playlist_body(s, URL, gen1)
    # The player is served this body and holds `a1`.
    assert s.resource_map["a1"] == "https://cdn/seg1.ts?token=1"

    gen2 = {"b1": "https://cdn/seg1.ts?token=2", "b2": "https://cdn/seg2.ts?token=2"}
    _install_playlist_body(s, URL, gen2)

    assert s.resource_map["b1"] == "https://cdn/seg1.ts?token=2", "the new body resolves"
    assert s.resource_map["a1"] == "https://cdn/seg1.ts?token=1", (
        "the SERVED body's id must still resolve after the keepwarm re-mint "
        "(this is the live rung 404)"
    )


def test_two_generations_back_is_dropped():
    s = _session()
    _install_playlist_body(s, URL, {"a1": "https://cdn/seg1.ts?token=1"})
    _install_playlist_body(s, URL, {"b1": "https://cdn/seg1.ts?token=2"})
    _install_playlist_body(s, URL, {"c1": "https://cdn/seg1.ts?token=3"})

    assert "c1" in s.resource_map
    assert "b1" in s.resource_map, "one generation of grace stays"
    assert "a1" not in s.resource_map, (
        "generation N-2 is evicted: the grace is bounded, not a leak"
    )


def test_unchanged_body_keeps_its_ids_across_rewrites():
    """A rewrite of the SAME bytes must not retire anything (the common case:
    the live rung URL does not rotate on every keepwarm tick)."""
    s = _session()
    body = {"a1": "https://cdn/seg1.ts"}
    for _ in range(5):
        _install_playlist_body(s, URL, dict(body))
    assert s.resource_map == {"a1": "https://cdn/seg1.ts"}
    assert s.resource_map_bodies[URL] == ({"a1"}, set())


if __name__ == "__main__":
    test_replaced_body_ids_survive_one_rewrite()
    test_two_generations_back_is_dropped()
    test_unchanged_body_keeps_its_ids_across_rewrites()
    print("3 passed")
