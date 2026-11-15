"""The requested height must reach the HLS variant picker.

MEASURED 2026-11-15 (download audit F-2): a 160p60 request and a 360p60 request
on the same Twitch VOD both delivered 1280x720@60. `_find_hls_format` sorted by
height and took `[0]`, and `prefer_height` never reached it, so six distinct
renditions were reduced to whatever was tallest.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _twitch_vod_info() -> dict:
    """The shape yt-dlp really returns for a Twitch VOD: one entry per rendition."""
    def f(name, height, tbr):
        return {"format_id": name, "height": height, "tbr": tbr,
                "protocol": "m3u8_native", "url": f"https://x/{name}.m3u8"}

    return {"formats": [
        {"format_id": "Audio_Only", "height": None, "tbr": 75.9,
         "protocol": "m3u8_native", "url": "https://x/a.m3u8"},
        f("160p", 160, 230.0),
        f("360p", 360, 630.0),
        f("480p", 480, 1200.0),
        f("720p60", 720, 3100.0),
        f("1080p60", 1080, 6255.1),
    ]}


def test_every_requested_height_gets_its_own_rendition():
    from services.ytdlp_hls import _find_hls_format

    info = _twitch_vod_info()
    assert int(_find_hls_format(info, prefer_height=160)["height"]) == 160
    assert int(_find_hls_format(info, prefer_height=360)["height"]) == 360
    assert int(_find_hls_format(info, prefer_height=480)["height"]) == 480
    assert int(_find_hls_format(info, prefer_height=720)["height"]) == 720


def test_source_still_means_the_tallest():
    from services.ytdlp_hls import _find_hls_format

    info = _twitch_vod_info()
    assert int(_find_hls_format(info, prefer_height=10_000)["height"]) == 1080
    # No preference at all keeps the historical "best available".
    assert int(_find_hls_format(info)["height"]) == 1080


def test_an_unavailable_height_degrades_downward_not_upward():
    """A user who asks for 900 must get 720, never 1080: asking for less is a cap."""
    from services.ytdlp_hls import _find_hls_format

    info = _twitch_vod_info()
    assert int(_find_hls_format(info, prefer_height=900)["height"]) == 720


def test_a_single_master_entry_is_left_to_the_playlist_walker():
    """A lone hls-master has no height; the variant choice happens downstream."""
    from services.ytdlp_hls import _find_hls_format

    info = {"formats": [{"format_id": "hls-master", "protocol": "m3u8",
                         "url": "https://x/master.m3u8"}]}
    assert _find_hls_format(info, prefer_height=720)["format_id"] == "hls-master"


def test_the_negative_arm_a_missing_height_never_picks_the_wrong_tier():
    """Bounded sanity: whatever is chosen must be <= the request when it exists."""
    from services.ytdlp_hls import _find_hls_format

    info = _twitch_vod_info()
    for want in (160, 360, 480, 720):
        got = int(_find_hls_format(info, prefer_height=want)["height"])
        assert got <= want, f"asked {want}, got {got} — the cap was exceeded upward"
