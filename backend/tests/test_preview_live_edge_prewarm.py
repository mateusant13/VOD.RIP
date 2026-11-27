"""The live click must not pay for playlist/segment URLs the player asks for FIRST.

Measured 2026-10-25/26 (runs/live-load-20261025.md): a live open paid two cold
upstream fetches AFTER the (fast) session POST — the media playlist of the LOWEST
rung and its first fragments — because ``create_live_session`` warmed only the
master and the ~720p rung, and warmed no segments at all.

The popup's half of this contract (LivePlayerPopup.tsx): ``startLevel: 0`` (the
LOWEST manifest level) and ``liveSyncDurationCount: 3``, i.e. the fragment that
gates first frame is 3 segments behind the edge. So the warm must target the
TAIL of the window and the BOTTOM of the ladder.

The negative arms matter as much as the positive one:
  - the HEAD of the window must NOT be warmed (a sliding window's first line is
    the oldest segment; no player asks for it on open),
  - a master that is still a master (nested resolution) must not be "warmed" as
    if it were a media playlist,
  - a dead upstream must leave the session usable (best-effort by construction).
"""
from __future__ import annotations

import types

import pytest

from services.preview import session as S


LIVE_MEDIA = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:100
#EXTINF:2.000,
seg100.ts
#EXTINF:2.000,
seg101.ts
#EXTINF:2.000,
seg102.ts
#EXTINF:2.000,
seg103.ts
#EXTINF:2.000,
seg104.ts
#EXTINF:2.000,
seg105.ts
#EXTINF:2.000,
seg106.ts
#EXTINF:2.000,
seg107.ts
"""

LIVE_MEDIA_WITH_MAP = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:2
#EXT-X-MAP:URI="init.mp4"
#EXTINF:2.000,
seg1.m4s
#EXTINF:2.000,
seg2.m4s
"""

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=256x144
144p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1600000,RESOLUTION=1280x720
720p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080
1080p/index.m3u8
"""

BASE = "https://cdn.example/hls/channel/index.m3u8"


def _names(urls):
    return [u.rsplit("/", 1)[-1] for u in urls]


# --- 1. which URLs -----------------------------------------------------------------


def test_warms_the_tail_of_the_window_not_its_head():
    """The TAIL is warmed, and the sync point is warmed FIRST.

    2026-10-30 changed the ORDER on purpose: warming the whole tail at once made
    the five fetches race, and the one the player joins (`liveSyncDurationCount:
    3` behind the edge = seg104) finished LAST. So the contract is now
    "sync point first, then the rest of the tail from the edge backwards" — the
    set is unchanged, the first element is the one that gates first frame.
    """
    _inits, segs = S._live_prewarm_targets(LIVE_MEDIA, BASE)
    names = _names(segs)
    assert names[0] == "seg104.ts", f"the sync point must be warmed first: {names}"
    # span = PREWARM_SEGMENT_COUNT (4): the sync point (104) through the edge
    # (107). It was 5 when PREWARM_SEGMENT_COUNT was 5; the span is the knob.
    assert sorted(names) == ["seg104.ts", "seg105.ts", "seg106.ts", "seg107.ts"]
    assert "seg100.ts" not in names, (
        "the oldest segment in a sliding window is never the first fragment"
    )


def test_the_sync_point_is_inside_the_warmed_window():
    """liveSyncDurationCount: 3 -> the first fragment is 3 segments behind the edge.

    8 segments (100..107), so the fragment the player opens on is seg104 and the
    edge is seg107. Both must be inside the warmed tail or the warm misses the
    very request it exists for.
    """
    _inits, segs = S._live_prewarm_targets(LIVE_MEDIA, BASE)
    names = _names(segs)
    assert "seg104.ts" in names, f"sync point not warmed: {names}"
    assert "seg107.ts" in names, f"live edge not warmed: {names}"


def test_init_segment_is_warmed_for_fmp4_live():
    inits, segs = S._live_prewarm_targets(LIVE_MEDIA_WITH_MAP, BASE)
    assert _names(inits) == ["init.mp4"]
    # A window shorter than the span warms WHOLE (never negative-indexed), still
    # edge-first: the last segment in the window is the live edge.
    assert sorted(_names(segs)) == ["seg1.m4s", "seg2.m4s"], "short windows warm whole"
    assert _names(segs)[0] == "seg2.m4s"


def test_a_playlist_with_no_segments_yields_nothing():
    _inits, segs = S._live_prewarm_targets("#EXTM3U\n#EXT-X-TARGETDURATION:2\n", BASE)
    assert segs == []


# --- 2. which rung -----------------------------------------------------------------


def test_lowest_rung_is_the_one_hls_js_opens_on():
    """prefer_height=0 must land on the BOTTOM of the ladder (startLevel: 0)."""
    picked = S._pick_preview_variant(MASTER, BASE, 0)
    assert picked == "https://cdn.example/hls/channel/144p/index.m3u8"


def test_the_720_rung_is_NOT_what_the_first_frame_asks_for():
    """Pins the defect this change exists for: 720 is a different URL."""
    assert S._pick_preview_variant(MASTER, BASE, 720) != S._pick_preview_variant(MASTER, BASE, 0)


# --- 3. best-effort by construction -------------------------------------------------


def _fake_session(**over):
    base = dict(
        session_id="abcdef1234567890",
        master_url=BASE,
        master_text=MASTER,
        entry_url="https://cdn.example/hls/channel/720p/index.m3u8",
        is_live=True,
        closed=False,
        allowed_hosts=set(),
        http_headers={},
        # The fields `_prewarm_live_edge` reads off a real `PreviewSession`
        # (`custom_master`, `resource_map` for the rung rewrite, the rewritten
        # playlist cache it seeds). Without them every arm here died inside the
        # warm's broad `except` and asserted against an empty world.
        custom_master=None,
        variant_entries=[],
        resource_map={},
        resource_map_bodies={},
        rewritten_playlists={},
        archive_entry_url=None,
    )
    base.update(over)
    return types.SimpleNamespace(**base)


def test_dead_upstream_never_raises(monkeypatch):
    """A dead edge must not raise AND must leave no partial state behind.

    "Does not raise" alone is satisfied by a warm that never tried: it would
    pass here and still leave the click paying the cold fetch it exists to
    remove. So this arm pins both halves — the fetch for the ONE playlist it
    needs was attempted, and the failure stored nothing (no segment, no text on
    the session, no seeded playlist cache).
    """
    sess = _fake_session(master_text="")  # the warm must fetch the master itself

    fetched = []
    stored = []

    def boom(_session, url):
        fetched.append(url)
        raise OSError("upstream gone")

    def boom_segment(_sid, url, *a, **k):
        stored.append(url)
        raise OSError("upstream gone")

    monkeypatch.setattr(S, "get_session", lambda _sid: sess)
    monkeypatch.setitem(
        __import__("sys").modules,
        "services.preview.hls",
        types.SimpleNamespace(
            _playlist_raw_bytes=boom,
            _http_get_bytes=boom,
            fetch_playlist_joining_inflight=boom,
            proxy_segment=boom_segment,
        ),
    )
    assert S._prewarm_live_edge("abcdef1234567890") is None  # must not raise

    assert fetched == [BASE], (
        f"the warm never attempted the upstream fetch it exists for: {fetched}"
    )
    assert stored == [], f"a dead upstream still reported stored segments: {stored}"
    assert sess.master_text == "", "a failed fetch wrote text into the session"
    assert sess.rewritten_playlists == {}, "a failed fetch seeded the playlist cache"


def test_warm_walks_lowest_rung_then_tail_segments(monkeypatch):
    """The end-to-end shape: master -> lowest rung -> tail segments stored."""
    sess = _fake_session()
    fetched = []
    stored = []

    payloads = {BASE: MASTER.encode(), "https://cdn.example/hls/channel/144p/index.m3u8": LIVE_MEDIA.encode()}

    def fake_get(_session, url):
        fetched.append(url)
        return payloads.get(url, b""), "application/vnd.apple.mpegurl", {}, 200

    monkeypatch.setattr(S, "get_session", lambda _sid: sess)
    monkeypatch.setitem(
        __import__("sys").modules,
        "services.preview.hls",
        types.SimpleNamespace(
            # The rung is read through the raw-playlist CACHE (single-flight per
            # upstream key), not `_http_get_bytes`: the warm that hands off here
            # has just fetched this body, so a direct GET would be a duplicate.
            # It returns the BODY, not the (body, ctype, headers, status) tuple.
            _playlist_raw_bytes=lambda _s, url: (fetched.append(url), payloads.get(url, b""))[1],
            _http_get_bytes=fake_get,
            fetch_playlist_joining_inflight=fake_get,
            proxy_segment=lambda _sid, url, *a, **k: stored.append(url),
        ),
    )
    S._prewarm_live_edge("abcdef1234567890")

    assert fetched == [  # master text came from the session — no refetch
        "https://cdn.example/hls/channel/144p/index.m3u8"
    ], fetched
    assert sorted(_names(stored)) == ["seg104.ts", "seg105.ts", "seg106.ts", "seg107.ts"]
    assert _names(stored)[0] == "seg104.ts"


def test_not_a_live_session_is_a_no_op(monkeypatch):
    monkeypatch.setattr(S, "get_session", lambda _sid: _fake_session(is_live=False))
    called = []
    monkeypatch.setitem(
        __import__("sys").modules,
        "services.preview.hls",
        types.SimpleNamespace(
            _playlist_raw_bytes=lambda *a: called.append(a) or b"",
            _http_get_bytes=lambda *a: called.append(a) or (b"", "", {}, 0),
            fetch_playlist_joining_inflight=lambda *a: called.append(a) or (b"", "", {}, 0),
            proxy_segment=lambda *a, **k: called.append(a),
        ),
    )
    S._prewarm_live_edge("abcdef1234567890")
    assert called == []


# --- 4. one fetch per playlist, not three -----------------------------------


def test_the_live_media_entry_is_fetched_ONCE_by_the_prewarm(monkeypatch):
    """A YouTube live master IS its media playlist: ONE fetch, not two.

    Measured 2026-11-01 on a real live session: ONE player
    ``GET /api/preview/hls/<sid>/master.m3u8`` produced TWO
    ``upstream_playlist`` lines for the same fingerprint (672 ms then 500 ms,
    both status=200), and a third followed on the next request. The prewarm
    fetched the master, then fetched the SAME url again as the "rung" -
    ``rung = master`` holds whenever the body carries no ``#EXT-X-STREAM-INF``,
    which is exactly the YouTube live shape.

    REFUTED ALTERNATIVE, recorded because it looked obvious: routing this fetch
    through ``proxy_playlist`` (to join the in-flight key and store the body).
    Measured on a live session - the served body is the REWRITTEN DVR, 654 KB on
    a 6-hour broadcast, the prewarm took **10 172 ms**, and the body was still
    refused by the playlist cache's byte cap. Slower and still uncached, so the
    prewarm keeps the raw manifest and the duplicate is removed here instead.
    """
    fetched = []
    sess = _fake_session(master_text="")  # empty: the prewarm must fetch it

    def fake_bytes(_s, url):
        fetched.append(url)
        return LIVE_MEDIA.encode(), "", {}, 200

    import sys

    monkeypatch.setattr(S, "get_session", lambda _sid: sess)
    monkeypatch.setitem(
        sys.modules,
        "services.preview.hls",
        types.SimpleNamespace(
            _playlist_raw_bytes=fake_bytes,
            _http_get_bytes=fake_bytes,
            fetch_playlist_joining_inflight=lambda _s, url: fake_bytes(_s, url),
            proxy_segment=lambda *_a, **_k: b"",
        ),
    )
    S._prewarm_live_edge("abcdef1234567890")

    assert fetched == [BASE], (
        "one live media playlist, one fetch: the rung is not fetched again when "
        f"the master IS the rung; the prewarm fetched {fetched}"
    )
