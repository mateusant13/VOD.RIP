"""/api/info/video quality ladder provenance.

The paste path used to extract with yt-dlp and then decide whether to pay a
second InnerTube pass to fill a capped ladder. Measured 2026-10-30: the paste
that produced 12409 ms had 11208 ms of yt-dlp extract, while the InnerTube
resolve answered in 2471-3293 ms with the full 2160..360 ladder. The ladder now
comes from that single resolve, so what these tests pin is that the ladder the
card shows is the one InnerTube returned — including the audio-only trap, where
a height on a format with no video codec must not become a quality tier.
"""
from __future__ import annotations

import asyncio

import pytest

from services import ytdlp_download as yd


def _fmt(height: int, *, itag: str, vcodec: str = "avc1", acodec: str = "none") -> dict:
    return {
        "format_id": itag,
        "ext": "mp4",
        "height": height,
        "vcodec": vcodec,
        "acodec": acodec,
        "tbr": 1000 + height,
        "url": f"https://cdn.example/{itag}.mp4",
        "protocol": "https",
    }


@pytest.fixture
def info_env(monkeypatch):
    """Drive get_video_info from a stubbed InnerTube row; count yt-dlp extracts."""
    box: dict = {"formats": [], "extract_calls": 0}

    def _fake_inner(url, timeout=None, session=None, *, allow_session_refresh=True,
                    preview_fast=False, source="auto"):
        # `source` is not decoration: the paste path passes "user" so the rate
        # governor cannot queue it. A stub without it raises, `_enrich` swallows
        # the raise, and the test then measures the yt-dlp fallback instead.
        assert source == "user", f"the paste path must ask as a user, got {source!r}"
        return {
            "id": "dQw4w9WgXcQ",
            "title": "T",
            "duration": 213,
            "formats": list(box["formats"]),
        }

    def _fake_extract(url, opts):
        box["extract_calls"] += 1
        raise AssertionError("the yt-dlp extract must not run when InnerTube answered")

    monkeypatch.setattr("services.youtube_innertube.innertube_extract_info", _fake_inner)
    monkeypatch.setattr("services.ytdlp_hls.cached_extract_info", _fake_extract)
    # WS-4 title path must not reach the network either.
    monkeypatch.setattr("services.youtube_innertube.innertube_original_meta", lambda v: None)
    return box


def _run():
    return asyncio.run(
        yd.get_video_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    )


def test_the_full_ladder_reaches_the_card_from_one_resolve(info_env):
    info_env["formats"] = [
        _fmt(144, itag="adaptive-160"),
        _fmt(360, itag="adaptive-133"),
        _fmt(720, itag="adaptive-135"),
        _fmt(1080, itag="adaptive-137"),
        _fmt(2160, itag="adaptive-401"),
        _fmt(360, itag="progressive-18", acodec="mp4a"),
    ]

    info = _run()

    assert info_env["extract_calls"] == 0
    assert info.qualities == ["2160p", "1080p", "720p", "360p", "144p"]


def test_a_capped_ladder_is_answered_as_it_is(info_env):
    """No second resolve fills a 360p-only ladder any more: the ladder the
    player returned is the ladder the card shows."""
    info_env["formats"] = [
        _fmt(360, itag="progressive-18", acodec="mp4a"),
        _fmt(144, itag="adaptive-160"),
    ]

    info = _run()

    assert info_env["extract_calls"] == 0
    assert info.qualities == ["360p", "144p"]


def test_audio_only_formats_do_not_count_as_a_video_tier(info_env):
    """A 2160p audio-only entry must not become a quality label: tiers come
    from video codecs."""
    info_env["formats"] = [
        _fmt(360, itag="progressive-18", acodec="mp4a"),
        _fmt(2160, itag="audio-141", vcodec="none", acodec="mp4a"),
    ]

    info = _run()

    assert info.qualities == ["360p"]
