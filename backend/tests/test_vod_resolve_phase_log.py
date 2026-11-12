"""A cold VOD resolve must say WHICH phase spent the time.

Measured 2026-10-29 (runs/TC-20261027-preview-3s.md §64.5): the same Twitch VOD
click was 8,568 ms on a process with an empty playback cache and 299-842 ms warm.
The log named the cost nowhere, so the next fix could only be a guess. One INFO
line per cold resolve carries the three phases: gql (playback access token),
usher (master playlist), cf (cloudfront bypass, only when usher failed).
"""

import logging
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import twitch_gql_service as G


MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="chunked",NAME="360p30",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,VIDEO="chunked"
https://video-weaver.example/360p30/index-dvr.m3u8
"""


class _Resp:
    def __init__(self, body: str):
        self._body = body.encode()
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def _phases(caplog):
    return [r.getMessage() for r in caplog.records if "vod resolve phases" in r.getMessage()]


def test_the_usher_path_logs_its_phases(caplog):
    caplog.set_level(logging.INFO, logger=G.logger.name)
    with patch.object(G, "_gql_persisted",
                      return_value={"videoPlaybackAccessToken": {"signature": "s", "value": "v"}}), \
         patch.object(G._GQL_OPENER, "open", return_value=_Resp(MASTER)):
        G._resolve_vod_playback_uncached("123456789", "https://www.twitch.tv/videos/123456789", "test")

    lines = _phases(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert "path=usher" in line
    for field in ("gql_ms=", "usher_ms=", "total_ms="):
        assert field in line, line


def test_the_cloudfront_fallback_logs_its_own_split(caplog):
    caplog.set_level(logging.INFO, logger=G.logger.name)

    def _boom(*a, **kw):
        import urllib.error
        raise urllib.error.URLError("usher down")

    with patch.object(G, "_gql_persisted",
                      return_value={"videoPlaybackAccessToken": {"signature": "s", "value": "v"}}), \
         patch.object(G._GQL_OPENER, "open", side_effect=_boom), \
         patch.object(G, "_get_vod_meta_sync", return_value={}), \
         patch.object(G, "_resolve_cloudfront_variants",
                      return_value=[{"url": "https://cf.example/x.m3u8", "height": 360}]):
        G._resolve_vod_playback_uncached("987654321", "https://www.twitch.tv/videos/987654321", "test")

    line = _phases(caplog)[-1]
    assert "path=cloudfront" in line, line
    assert "cf_ms=" in line and "total_ms=" in line, line


def test_a_cached_resolve_does_not_log_phases_at_all(caplog):
    caplog.set_level(logging.INFO, logger=G.logger.name)
    G._vod_cache_put("555", ("https://u/x.m3u8", {}, [{"url": "https://u/x.m3u8", "height": 360}]))
    with patch.object(G, "_provide_vod_playback_unused", create=True):
        G.get_vod_playback_sync("https://www.twitch.tv/videos/555", origin="test")
    assert _phases(caplog) == []
