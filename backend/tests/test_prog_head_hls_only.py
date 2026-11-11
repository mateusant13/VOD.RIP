"""A row whose only muxed rows are HLS playlists is a CLASS, not an absence.

MEASURED 2026-11-10 (`b4X7Szb8fH0`, a 28 570 s YouTube VOD, brief
`local://brief-hls-only.md`): the resolve answers SIX muxed rows at 144-1080,
every one of them an `m3u8` playback playlist, and `dash_https = 0`. In
`prog_head._head_tier` that shape fell through BOTH file mechanisms -
`progressive_variants` is empty by construction (a manifest is not a file to
range-read) and `dash_pair` is None (no video-only + audio-only HTTPS pair) - so
the row got a `<vid>_360.noprog.json` verdict and `head_mode` answered
`no_progressive`. That verdict is TRUE and is the wrong class: it is the file
`warm_refresher.warm_youtube_rows` reads to skip the row for six hours, so a row
that CAN be warmed read as unwarmable.

The warm for this class is not a byte prefix (a player fetches the PLAYLIST):
it is that playlist stored where the CLICK path looks it up -
`hls._proxy_playlist_fetch` -> `prefetch_cache.lookup_prefetched_playlist`
(hls.py:2079) -> `data_dir()/prefetch/youtube/<vid>/pl_<sha256[:16]>.m3u8`
(`prefetch_cache.py:136-138`). `vod_head.lookup_playlist` is NOT that store: its
`vod_identity` only matches Twitch/Kick (vod_head.py:183-198).

Every arm below fails on the pre-fix code (measured by swapping the committed
`prog_head.py` back in for one run; the RED output is quoted in the receipt
`runs/TC-20261027-preview-3s.md`).
"""
from __future__ import annotations

import json
import logging
import os
import time

import pytest

from services.preview import prog_head

VID = "b4X7Szb8fH0"
URL = f"https://www.youtube.com/watch?v={VID}"
ENDLIST_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n"
    "#EXTINF:5.0,\nseg0.ts\n#EXTINF:5.0,\nseg1.ts\n#EXT-X-ENDLIST\n"
)


def _hls(height: int, tbr: float = 500.0) -> dict:
    """One muxed HLS rung, shaped like `youtube_innertube._parse_hls_variants`."""
    return {
        "format_id": f"hls-{height}",
        "url": (
            "https://manifest.googlevideo.com/api/manifest/hls_playlist/"
            f"h{height}/index.m3u8?expire=1&ip=1"
        ),
        "protocol": "m3u8_native",
        "ext": "mp4",
        "height": height,
        "vcodec": "avc1",
        "acodec": "mp4a",
        "tbr": tbr,
    }


def _muxed_file(height: int) -> dict:
    return {
        "format_id": f"18-{height}",
        "url": "https://rr1---sn-x.googlevideo.com/videoplayback?x=1",
        "protocol": "https",
        "ext": "mp4",
        "height": height,
        "vcodec": "avc1",
        "acodec": "mp4a",
        "tbr": 530.0,
    }


def _video_only(height: int) -> dict:
    return {
        "format_id": f"adaptive-{height}",
        "url": "https://rr1---sn-x.googlevideo.com/videoplayback?v=1",
        "protocol": "https",
        "ext": "mp4",
        "height": height,
        "vcodec": "avc1",
        "acodec": "none",
        "tbr": 811.0,
    }


def _audio_only() -> dict:
    return {
        "format_id": "audio-140",
        "url": "https://rr1---sn-x.googlevideo.com/videoplayback?a=1",
        "protocol": "https",
        "ext": "m4a",
        "height": 0,
        "vcodec": "none",
        "acodec": "mp4a",
        "tbr": 128.0,
    }


class _Deps:
    """The calls `_head_tier` makes, answered from one raw format list.

    `progressive_variants` reproduces the CONTRACT of the production predicate
    (`session._deduped_progressive_variants`): a manifest row is not a file, so
    an HLS ladder answers EMPTY - the measured fact this whole class exists for.
    """

    def __init__(self, formats, *, info_extra=None):
        self._info = {"formats": formats, "duration": 28570.0}
        self._info.update(info_extra or {})

    def resolve_stream_info(self, url, prefer_height=0, force_fresh=False):
        return ("", {"User-Agent": "test"}, "YouTube", [], "hls", dict(self._info))

    def progressive_variants(self, info):
        return [
            f
            for f in info.get("formats") or []
            if (f.get("url") or "")
            and (f.get("protocol") or "").lower()
            not in (
                "m3u8", "m3u8_native", "m3u8_ffmpeg",
                "http_dash_segments", "dash", "http_dash",
            )
            and (f.get("vcodec") or "none") != "none"
            and (f.get("acodec") or "none") != "none"
            and int(f.get("height") or 0) > 0
        ]

    def pick_variant_by_height(self, pairs, prefer_height):
        # Production `_pick_variant_by_height`: the closest rung at or below the
        # request, else the lowest one above it.
        live = [(h, u) for h, u in pairs if h and u]
        below = [p for p in live if p[0] <= int(prefer_height or 0)]
        if below:
            return max(below, key=lambda p: p[0])[1]
        return sorted(live)[0][1] if live else ""

    def merge_cookies(self, headers, _url):
        return dict(headers or {})

    def total_from_content_range(self, _v):
        return 0

    def open_upstream(self, *_a, **_kw):
        # This class has no byte prefix: opening a byte-range stream is the bug.
        raise AssertionError("the hls warm must not open an upstream byte stream")

    def active_height(self, _s):
        return 360


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """Both roots this lane touches: the head dir and the CLICK's prefetch store."""
    from services import prefetch_cache

    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    monkeypatch.setattr(prefetch_cache, "prefetch_root", lambda: tmp_path / "prefetch")
    prog_head.invalidate_prog_head_index()
    return tmp_path


def _playlist_store_path(upstream_url: str):
    from services.prefetch_cache import _playlist_path

    return _playlist_path("youtube", VID, upstream_url)


# --- the class, at the door -------------------------------------------------

def test_a_muxed_hls_resolve_is_its_own_class(store):
    rows = [_hls(h) for h in (144, 240, 360, 480, 720, 1080)]

    tier = prog_head._head_tier(URL, 360, _Deps(rows), force_fresh=True)

    assert tier is not None and tier.kind == "hls"
    assert tier.url == rows[2]["url"]  # the 360 MEDIA playlist the click asks for
    assert (tier.height, tier.fmt["format_id"]) == (360, "hls-360")

    body = json.loads(
        prog_head._hls_class_path(VID, 360).read_text(encoding="utf-8")
    )
    assert body["reason"] == "hls_only"
    assert body["variant"] == "hls-360"
    assert body["ts"] <= time.time()

    # The no-progressive verdict is TRUE here and is what makes the plan give up:
    # it must not accompany this class.
    assert not prog_head._no_prog_path(VID, 360).exists()
    assert prog_head.no_progressive_tier(VID, 360) is False

    assert prog_head.head_mode(URL, 360) == "hls_only"
    # ... and on the status route's own default height (0), which is the exact
    # falsy-height defect `head_mode`'s docstring records for the verdict files.
    assert prog_head.head_mode(URL, 0) == "hls_only"


def test_a_stale_hls_class_is_absent_on_read_and_unlinked(store):
    path = prog_head._hls_class_path(VID, 360)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "ts": time.time() - prog_head._HLS_ONLY_TTL_SEC - 60,
                "reason": "hls_only",
                "variant": "hls-360",
            }
        ),
        encoding="utf-8",
    )

    assert prog_head.hls_only_tier(VID, 360) is None
    assert not path.exists()
    assert prog_head.head_mode(URL, 360) == "unknown"


def test_the_class_answers_at_any_height_and_kills_every_verdict(store):
    """MEASURED 2026-11-11 on `wdMArdE7vtA`: the pre-fix classifier left `noprog` at
    BOTH 360 and 720, so clearing only the asked height left `head_mode(url, 720)`
    answering `no_progressive` for a video whose playlist was already warm.
    """
    prog_head.note_no_progressive_tier(VID, 360)
    prog_head.note_no_progressive_tier(VID, 720)
    assert prog_head.head_mode(URL, 720) == "no_progressive"

    prog_head.note_hls_only_tier(VID, 360, "hls-360")

    assert not prog_head._no_prog_path(VID, 360).exists()
    assert not prog_head._no_prog_path(VID, 720).exists()
    # The class is a fact about the ROW: the status route's own `prefer_height`
    # (the client's) must see it too.
    assert prog_head.head_mode(URL, 720) == "hls_only"
    assert prog_head.head_mode(URL, 360) == "hls_only"


def test_the_class_outranks_a_verdict_written_beside_it(store):
    """A reader that finds both must answer the class, and drop the verdict."""
    prog_head.note_no_progressive_tier(VID, 360)
    assert prog_head.head_mode(URL, 360) == "no_progressive"

    prog_head.note_hls_only_tier(VID, 360, "hls-360")

    assert prog_head.head_mode(URL, 360) == "hls_only"
    assert not prog_head._no_prog_path(VID, 360).exists()


def test_progressive_and_dash_rows_classify_exactly_as_before(store):
    # PROGRESSIVE: unchanged, and it must never get an hls class.
    muxed = _muxed_file(360)
    tier = prog_head._head_tier(URL, 360, _Deps([muxed]), force_fresh=True)
    assert tier is not None and tier.kind == "progressive"
    assert tier.url == muxed["url"]
    assert not prog_head._hls_class_path(VID, 360).exists()

    # DASH: unchanged - a video-only + audio-only HTTPS pair still muxes.
    tier = prog_head._head_tier(
        URL, 360, _Deps([_video_only(360), _audio_only()]), force_fresh=True
    )
    assert tier is not None and tier.kind == "dash"
    assert (tier.audio or {})["format_id"] == "audio-140"
    assert not prog_head._hls_class_path(VID, 360).exists()

    # NOTHING MUXED, no pair: the no-progressive verdict is still written.
    bare = f"https://www.youtube.com/watch?v=nothing{VID[7:]}"
    tier = prog_head._head_tier(
        bare, 360, _Deps([_video_only(720)]), force_fresh=True
    )
    assert tier is None
    assert prog_head.no_progressive_tier(f"nothing{VID[7:]}", 360) is True
    assert not prog_head._hls_class_path(f"nothing{VID[7:]}", 360).exists()

    # LIVE: no verdict, no class (the live path warms it, not the head leg).
    live_url = f"https://www.youtube.com/watch?v=wdMArdE7vtA"
    live = _Deps(
        [_hls(h) for h in (144, 360, 720)], info_extra={"is_live": True, "duration": 0}
    )
    assert prog_head._head_tier(live_url, 360, live, force_fresh=True) is None
    assert not prog_head._hls_class_path("wdMArdE7vtA", 360).exists()
    assert not prog_head._no_prog_path("wdMArdE7vtA", 360).exists()


# --- the warm action: the playlist, in the store the CLICK reads ------------

def test_the_warm_lands_the_playlist_in_the_store_the_click_reads(store, monkeypatch):
    rows = [_hls(h) for h in (144, 360, 720)]
    calls = []
    monkeypatch.setattr(
        prog_head,
        "_fetch_hls_playlist",
        lambda upstream, _headers: (calls.append(upstream), ENDLIST_BODY)[1],
    )

    assert prog_head._youtube_prog_head_warm(URL, VID, 360, _Deps(rows)) is True

    # ONE upstream fetch, of the rung the click asks for.
    assert calls == [rows[1]["url"]]
    path = _playlist_store_path(rows[1]["url"])
    assert path.is_file()
    # Verbatim: `lookup_prefetched_playlist` re-rewrites the stored UPSTREAM body
    # per session, so the contract is byte-for-byte what upstream served.
    assert path.read_text(encoding="utf-8") == ENDLIST_BODY
    assert "#EXT-X-ENDLIST" in path.read_text(encoding="utf-8")
    # The prefix path was not touched: no head bytes, no byte-range stream.
    assert not (store / "prog_head" / f"{VID}_360.bin").exists()


def test_a_second_warm_is_a_cache_hit_and_does_not_re_fetch(
    store, monkeypatch, caplog
):
    rows = [_hls(h) for h in (144, 360, 720)]
    monkeypatch.setattr(
        prog_head, "_fetch_hls_playlist", lambda _u, _h: ENDLIST_BODY
    )
    assert prog_head._youtube_prog_head_warm(URL, VID, 360, _Deps(rows)) is True

    def _boom(*_a, **_kw):
        raise AssertionError("re-fetched a playlist that is already on disk")

    monkeypatch.setattr(prog_head, "_fetch_hls_playlist", _boom)
    with caplog.at_level(logging.INFO, logger=prog_head.logger.name):
        assert prog_head._youtube_prog_head_warm(URL, VID, 360, _Deps(rows)) is True
    assert any(
        "CACHE HIT" in record.getMessage() for record in caplog.records
    ), "a cache hit must say so"


def test_a_body_without_endlist_is_not_stored(store, monkeypatch):
    """The click's reader refuses a body without ENDLIST - a warm it cannot read.

    `prefetch_cache.lookup_prefetched_playlist` answers None for exactly this
    body, so storing it would leave the row cold with a file that looks warm.
    """
    rows = [_hls(360)]
    growing = "#EXTM3U\n#EXTINF:5.0,\nseg0.ts\n"
    monkeypatch.setattr(prog_head, "_fetch_hls_playlist", lambda _u, _h: growing)

    assert prog_head._youtube_prog_head_warm(URL, VID, 360, _Deps(rows)) is False
    assert not _playlist_store_path(rows[0]["url"]).exists()


def test_playlist_bodies_per_video_are_bounded(store):
    """MEASURED 2026-11-11 on `wdMArdE7vtA`: three resolves left THREE 3.4 MB
    playlists in one video dir, because the store key is the exact signed URL and
    a new resolve mints a new signature. Bodies past `_HLS_PLAYLIST_KEEP` can never
    be hit (`lookup_prefetched_playlist` matches the URL exactly)."""
    directory = _playlist_store_path("https://x/seed.m3u8").parent
    directory.mkdir(parents=True, exist_ok=True)
    base = time.time() - 300
    for index, name in enumerate(("pl_aaa.m3u8", "pl_bbb.m3u8", "pl_ccc.m3u8")):
        path = directory / name
        path.write_text(ENDLIST_BODY, encoding="utf-8")
        os.utime(path, (base + index, base + index))

    prog_head._prune_hls_playlists(directory)

    assert sorted(p.name for p in directory.glob("pl_*.m3u8")) == [
        "pl_bbb.m3u8",
        "pl_ccc.m3u8",
    ]


def test_a_failed_playlist_fetch_stores_nothing_and_keeps_the_class(store, monkeypatch):
    rows = [_hls(360)]
    monkeypatch.setattr(prog_head, "_fetch_hls_playlist", lambda _u, _h: None)

    assert prog_head._youtube_prog_head_warm(URL, VID, 360, _Deps(rows)) is False
    assert not _playlist_store_path(rows[0]["url"]).exists()
    # The class is a FACT about the row, not about the fetch: still reported.
    assert prog_head.head_mode(URL, 360) == "hls_only"
