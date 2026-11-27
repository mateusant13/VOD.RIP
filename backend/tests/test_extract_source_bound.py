"""The extract-source diagnostic must not turn into a process-lifetime cache.

`services.youtube_diag._LAST_EXTRACT_SOURCE` is written once per successful
YouTube extract. The live-status poll extracts on a channel cadence, so an
unbounded map grows for as long as the API runs (measured 136 entries in five
minutes on a fresh 66-channel app, 2026-11-27). The panel only reads the last
winning extractor for a video, so evicting the oldest entries loses no state.

This file is the assert arm: it goes RED if the eviction is removed or if an
entry is retained twice.
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import youtube_diag  # noqa: E402


def test_extract_source_map_cannot_grow_without_bound():
    youtube_diag._LAST_EXTRACT_SOURCE.clear()
    try:
        cap = youtube_diag._LAST_EXTRACT_SOURCE_MAX
        assert cap > 0, "the diagnostic needs a real bound, not an alibi"
        for i in range(cap + 100):
            youtube_diag._remember_extract_source(f"vid{i:05d}", "innertube")
        assert len(youtube_diag._LAST_EXTRACT_SOURCE) == cap, (
            "one entry per extract must evict the oldest, not accumulate forever"
        )
        assert youtube_diag.last_extract_source("vid00000") == "", (
            "the oldest key must be gone after more than the cap of writes"
        )
        newest = f"vid{cap + 99:05d}"
        assert youtube_diag.last_extract_source(newest) == "innertube"

        # A repeat of an existing key refreshes its position; it never adds a
        # second slot and never changes the bound.
        oldest = next(iter(youtube_diag._LAST_EXTRACT_SOURCE))
        youtube_diag._remember_extract_source(oldest, "ytdlp")
        assert len(youtube_diag._LAST_EXTRACT_SOURCE) == cap
        assert youtube_diag.last_extract_source(oldest) == "ytdlp"
    finally:
        youtube_diag._LAST_EXTRACT_SOURCE.clear()


def test_extract_info_cache_is_byte_bounded():
    from services import ytdlp_hls as yh

    yh._EXTRACT_INFO_CACHE.clear()
    saved_cap = yh._EXTRACT_CACHE_MAX_BYTES
    yh._EXTRACT_CACHE_MAX_BYTES = 1024 * 1024
    try:
        blob = "x" * (128 * 1024)  # a stand-in for a signed format URL
        for i in range(20):
            info = {"id": f"v{i}", "formats": [{"url": blob}]}
            yh._cache_extract_result(f"key{i}", info)
        retained = sum(
            yh._extract_info_retained_bytes(info)
            for _ts, info in yh._EXTRACT_INFO_CACHE.values()
        )
        assert retained <= yh._EXTRACT_CACHE_MAX_BYTES, (
            "multi-MB yt-dlp info dicts must be bounded by bytes, not just "
            "by 128 entries"
        )
        assert len(yh._EXTRACT_INFO_CACHE) < 20, "old entries must be evicted"
        assert "key0" not in yh._EXTRACT_INFO_CACHE
        assert yh._EXTRACT_INFO_CACHE["key19"][1]["id"] == "v19", (
            "the newest resolve must survive eviction"
        )
    finally:
        yh._EXTRACT_CACHE_MAX_BYTES = saved_cap
        yh._EXTRACT_INFO_CACHE.clear()
