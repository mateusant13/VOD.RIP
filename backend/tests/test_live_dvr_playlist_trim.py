"""A livestream served as a finished DVR must open at its LIVE EDGE, not its start.

Measured 2026-10-30 on a live YouTube channel: the upstream manifest is
``#EXT-X-PLAYLIST-TYPE:VOD`` + ``#EXT-X-ENDLIST`` over the whole DVR — 3 098
lines, 7 940 s — and it was proxied verbatim. hls.js therefore opened it as a
finished VOD at segment 0: the preview showed footage from hours earlier, and
the fragment it asked for was an old CDN-cold segment (1.0-6.0 MB at
0.3-1.0 MB/s measured) instead of the tail the live prewarm had already
fetched. Trimming to the tail fixed both, and the acceptance harness went from
4 156 ms to 1 966 ms on the pinned live arm.

These tests pin the four cases that matter: a DVR is trimmed to its edge, a real
live playlist (Twitch, no ENDLIST) is untouched, a VOD session keeps its
ENDLIST, and the replay snapshot of the archive is never cut.
"""

from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview import session as S  # noqa: E402
# `_trim_live_dvr_playlist` lives in playlist.py (second extraction); reading it
# off `session` worked only while session star-imported the module.
from services.preview.playlist import (  # noqa: E402
    LIVE_DVR_WINDOW_SEGMENTS,
    _trim_live_dvr_playlist,
)


def _playlist(count: int, *, endlist: bool = True, live_type: str = "VOD") -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        f"#EXT-X-PLAYLIST-TYPE:{live_type}",
        "#EXT-X-TARGETDURATION:6",
        '#EXT-X-MAP:URI="/api/preview/hls/abc/resource?id=init0"',
    ]
    for i in range(count):
        lines.append("#EXTINF:5.0,")
        lines.append(f"/api/preview/hls/abc/resource?id=seg{i:04d}")
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _session(live: bool, archive_url: str = "") -> SimpleNamespace:
    return SimpleNamespace(is_live=live, archive_entry_url=archive_url)


def test_dvr_playlist_is_trimmed_to_its_live_edge() -> None:
    text = _playlist(200)
    out = _trim_live_dvr_playlist(text, _session(True), "https://cdn/x/index.m3u8")
    lines = [l for l in out.splitlines() if l]
    assert "#EXT-X-ENDLIST" not in lines
    assert not any(l.startswith("#EXT-X-PLAYLIST-TYPE") for l in lines)
    assert f"#EXT-X-MEDIA-SEQUENCE:{200 - LIVE_DVR_WINDOW_SEGMENTS}" in lines
    segs = [l for l in lines if l.startswith("/api/preview/hls/abc/resource?id=seg")]
    assert len(segs) == LIVE_DVR_WINDOW_SEGMENTS
    # The window is the TAIL: the last segment of the DVR is the last one kept.
    assert segs[-1].endswith("seg0199")
    assert segs[0].endswith(f"seg{200 - LIVE_DVR_WINDOW_SEGMENTS:04d}")
    # The header the player needs survives the trim.
    assert any(l.startswith("#EXT-X-MAP:") for l in lines)
    assert any(l.startswith("#EXT-X-TARGETDURATION") for l in lines)


def test_a_real_live_playlist_is_untouched() -> None:
    """Twitch/Kick media playlists carry no ENDLIST; trimming one would cut it."""
    text = _playlist(50, endlist=False, live_type="EVENT")
    assert _trim_live_dvr_playlist(text, _session(True), "https://cdn/x.m3u8") == text


def test_a_vod_session_keeps_its_endlist() -> None:
    text = _playlist(200)
    assert _trim_live_dvr_playlist(text, _session(False), "https://cdn/x.m3u8") == text


def test_the_replay_snapshot_of_the_archive_is_never_cut() -> None:
    archive = "https://cdn/archive.m3u8"
    text = _playlist(200)
    out = _trim_live_dvr_playlist(text, _session(True, archive_url=archive), archive)
    assert out == text


def test_a_short_dvr_is_left_alone() -> None:
    text = _playlist(LIVE_DVR_WINDOW_SEGMENTS)
    assert _trim_live_dvr_playlist(text, _session(True), "https://cdn/x.m3u8") == text


@pytest.mark.parametrize("count", [LIVE_DVR_WINDOW_SEGMENTS + 1])
def test_one_segment_over_the_window_trims_exactly_one(count: int) -> None:
    lines = _trim_live_dvr_playlist(
        _playlist(count), _session(True), "https://cdn/x.m3u8"
    ).splitlines()
    segs = [l for l in lines if "resource?id=seg" in l]
    assert len(segs) == LIVE_DVR_WINDOW_SEGMENTS
    assert segs[0].endswith("seg0001")


def test_an_upstream_media_sequence_is_carried_into_the_window() -> None:
    """The kept window must keep the upstream indices, or hls.js re-numbers."""
    text = _playlist(100).replace(
        "#EXT-X-TARGETDURATION:6", "#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:500"
    )
    out = _trim_live_dvr_playlist(text, _session(True), "https://cdn/x.m3u8")
    assert f"#EXT-X-MEDIA-SEQUENCE:{500 + 100 - LIVE_DVR_WINDOW_SEGMENTS}" in out


def test_tags_that_introduce_a_segment_survive_the_trim() -> None:
    """A discontinuity inside the kept window must not be dropped with the head."""
    text = _playlist(40).replace(
        "#EXTINF:5.0,\n/api/preview/hls/abc/resource?id=seg0030",
        "#EXT-X-DISCONTINUITY\n#EXT-X-PROGRAM-DATE-TIME:2026-10-30T09:00:00Z\n"
        "#EXTINF:5.0,\n/api/preview/hls/abc/resource?id=seg0030",
    )
    out = _trim_live_dvr_playlist(text, _session(True), "https://cdn/x.m3u8")
    lines = out.splitlines()
    assert "#EXT-X-DISCONTINUITY" in lines
    assert any(l.startswith("#EXT-X-PROGRAM-DATE-TIME:") for l in lines)
    # ...and it is still attached to segment 30, the one it introduces.
    i = lines.index("#EXT-X-DISCONTINUITY")
    uri = next(l for l in lines[i:] if "resource?id=seg" in l)
    assert uri.endswith("seg0030")


def test_a_segment_lines_never_lose_their_uri() -> None:
    """Every #EXTINF in the output is followed by a URI and the counts agree."""
    out = _trim_live_dvr_playlist(_playlist(90), _session(True), "https://cdn/x.m3u8")
    lines = [l for l in out.splitlines() if l]
    assert sum(1 for l in lines if l.startswith("#EXTINF")) == len(
        [l for l in lines if "resource?id=seg" in l]
    )


def test_an_offset_less_byte_range_leaves_the_playlist_whole() -> None:
    """A cut before an implicit-range fragment points at bytes that no longer exist."""
    text = _playlist(40).replace(
        "#EXTINF:5.0,\n/api/preview/hls/abc/resource?id=seg0035",
        "#EXTINF:5.0,\n#EXT-X-BYTERANGE:1000\n/api/preview/hls/abc/resource?id=seg0035",
    )
    assert _trim_live_dvr_playlist(text, _session(True), "https://cdn/x.m3u8") == text


def test_a_broadcast_that_ends_stops_the_reload_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ended DVR must end the list, or hls.js reloads a frozen playlist forever."""
    text = _playlist(40)
    live = _session(True)
    first = _trim_live_dvr_playlist(text, live, "https://cdn/x.m3u8")
    assert "#EXT-X-ENDLIST" not in first  # one unchanged count proves nothing

    later = S.time.time() + 10_000
    monkeypatch.setattr(S.time, "time", lambda: later)
    ended = _trim_live_dvr_playlist(text, live, "https://cdn/x.m3u8")
    assert "#EXT-X-ENDLIST" in ended


def test_a_growing_dvr_is_never_declared_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    live = _session(True)
    now = S.time.time()
    for i, count in enumerate((40, 41, 42, 43)):
        monkeypatch.setattr(S.time, "time", lambda i=i: now + 60 * i)
        out = _trim_live_dvr_playlist(_playlist(count), live, "https://cdn/x.m3u8")
        assert "#EXT-X-ENDLIST" not in out
