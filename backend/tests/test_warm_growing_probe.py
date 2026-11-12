"""The growing-VOD probe must not fetch the VOD PAGE.

Measured 2026-11-09 with the warm gate's `--phase` timeline, 8 rows per platform:

    session-create   Twitch 181-236 ms   Kick 115-128 ms   YouTube 35-50 ms

A warm Twitch/Kick session sets `session.entry_url` to the VOD PAGE for
provenance, and `_apply_growing_vod_duration` used to GET that entry — an HTML
page — on every warm click, then sum `#EXTINF` from HTML. That bought nothing and
cost the whole session-create budget. The media playlist it wants is already on
disk (the warm pass stored it); these arms pin that the probe reads the head and
never goes upstream for a page entry.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from services.preview import session as session_mod
from services.preview import vod_head

MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:10
#EXTINF:10.000,
seg0.ts
#EXTINF:10.000,
seg1.ts
#EXT-X-ENDLIST
"""


def _warm_session(entry_url: str) -> SimpleNamespace:
    """The attributes `_apply_growing_vod_duration` touches, nothing else."""
    return SimpleNamespace(
        kind="hls",
        platform="Twitch",
        dash_window_hls=False,
        entry_url=entry_url,
        vod_url="https://www.twitch.tv/videos/2914873637",
        growing_vod=False,
        playlist_ttl_sec=0.0,
        vod_duration=0.0,
        crop_start=0.0,
        crop_end=3600.0,
        resource_map={},
    )


@pytest.fixture
def no_network(monkeypatch):
    """Any upstream fetch from the probe fails the test loudly."""
    calls: list[str] = []

    def _boom(session, upstream_url, *a, **k):
        calls.append(upstream_url)
        raise AssertionError(f"the growing probe fetched {upstream_url!r}")

    monkeypatch.setattr(
        "services.preview.hls._playlist_raw_bytes",
        lambda session, url, *a, **k: _boom(session, url),
        raising=False,
    )
    return calls


def test_warm_page_entry_reads_the_head_and_never_fetches(monkeypatch, no_network):
    media_url = "https://video-weaver.fft3.hls.ttvnw.net/v1/playlist/abc.m3u8?p=1"
    monkeypatch.setattr(
        vod_head, "warmed_media_playlist", lambda url, platform="": (media_url, 0)
    )
    monkeypatch.setattr(vod_head, "lookup_playlist", lambda session, url: MEDIA_PLAYLIST.encode())

    session = _warm_session("https://www.twitch.tv/videos/2914873637")
    session_mod._apply_growing_vod_duration(session)

    assert no_network == [], f"the probe went upstream: {no_network}"
    assert session.growing_vod is False, "an ENDLIST body is a completed VOD"
    assert session.vod_duration == 20.0, "duration must come from the head's EXTINF sum"
    assert session.crop_end == 20.0, "the 3600 placeholder is replaced by the probed length"


def test_warm_page_entry_without_a_head_does_nothing(monkeypatch, no_network):
    monkeypatch.setattr(vod_head, "warmed_media_playlist", lambda url, platform="": None)

    session = _warm_session("https://kick.com/titiltei/videos/unknown")
    session_mod._apply_growing_vod_duration(session)

    assert no_network == []
    assert session.vod_duration == 0.0, "no head, no duration — and no page fetch either"


def test_a_real_playlist_entry_still_probes_and_seeds_the_cache(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        "services.preview.hls._playlist_raw_bytes",
        lambda session, url, *a, **k: (seen.append(url) or MEDIA_PLAYLIST.encode()),
    )
    session = _warm_session("https://video-weaver.fft3.hls.ttvnw.net/v1/playlist/x.m3u8")
    session.playlist_cache = {}
    session_mod._apply_growing_vod_duration(session)

    assert seen == ["https://video-weaver.fft3.hls.ttvnw.net/v1/playlist/x.m3u8"]
    assert session.vod_duration == 20.0
