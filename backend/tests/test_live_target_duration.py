"""A live playlist must declare the TARGETDURATION its segments actually have.

MEASURED 2026-11-24, through the running proxy:
  Twitch usher rung: `#EXT-X-TARGETDURATION:6`, 15 × `#EXTINF:2.0`
  Kick/IVS rung:     `#EXT-X-TARGETDURATION:6`, 14 × `#EXTINF:2.0`

hls.js derives two owner-visible seconds from that tag — its start position
(`edge - TARGETDURATION`, so 6 s instead of 2) and its live reload cadence
(`TARGETDURATION / 2`, so 3 s instead of 1) — and the owner reads the sum as
"as lives tao falando 16 seconds behind inves de 5". The proxy now serves the
spec value: the EXTINF maximum rounded up.

These tests pin the rewrite itself plus the two cases that must NOT move: a
finished playlist (the DVR trim's "has it stopped" clock reads this tag) and a
VOD session.
"""

from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.playlist import (  # noqa: E402
    _normalize_live_target_duration,
    _rewrite_playlist,
)


def _body(durs: list[float], *, target: float | None = 6, endlist: bool = False) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    if target is not None:
        lines.append(f"#EXT-X-TARGETDURATION:{target:g}")
    lines.append("#EXT-X-MEDIA-SEQUENCE:3070")
    for i, d in enumerate(durs):
        lines.append(f"#EXTINF:{d:.3f},live")
        lines.append(f"/api/preview/hls/abc/resource?id=seg{i:04d}")
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _session(live: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        session_id="abc",
        is_live=live,
        archive_entry_url="",
        allowed_hosts=set(),
        resource_map={},
        resource_map_bodies={},
    )


def test_two_second_segments_rewrite_six_to_two() -> None:
    out = _normalize_live_target_duration(_body([2.0] * 14).splitlines())
    assert "#EXT-X-TARGETDURATION:2" in out
    assert "#EXT-X-TARGETDURATION:6" not in out


def test_a_long_segment_sets_the_rounded_up_maximum() -> None:
    out = _normalize_live_target_duration(_body([2.0, 2.0, 6.4]).splitlines())
    assert "#EXT-X-TARGETDURATION:7" in out


def test_an_honest_playlist_is_returned_untouched() -> None:
    lines = _body([2.0] * 5, target=2).splitlines()
    assert _normalize_live_target_duration(lines) is lines


def test_a_missing_tag_is_added_after_the_header() -> None:
    out = _normalize_live_target_duration(_body([2.0] * 3, target=None).splitlines())
    assert out[0] == "#EXTM3U"
    assert out[1] == "#EXT-X-TARGETDURATION:2"


def test_no_extinf_leaves_the_body_alone() -> None:
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:6"]
    assert _normalize_live_target_duration(lines) is lines


def test_the_proxy_rewrite_serves_the_honest_tag_for_a_live_body() -> None:
    out = _rewrite_playlist(_body([2.0] * 6), _session(True), "https://cdn/x/live.m3u8")
    assert "#EXT-X-TARGETDURATION:2" in out
    # The URIs are still proxied, i.e. this did not bypass the rewriting.
    assert "/api/preview/hls/abc/resource?id=" in out


def test_a_finished_live_body_keeps_its_declared_tag() -> None:
    # ENDLIST = the DVR trim's stop clock; rewriting it would change that clock.
    out = _rewrite_playlist(
        _body([2.0] * 6, endlist=True), _session(True), "https://cdn/x/live.m3u8"
    )
    assert "#EXT-X-TARGETDURATION:6" in out


def test_a_vod_session_keeps_its_declared_tag() -> None:
    out = _rewrite_playlist(_body([2.0] * 6), _session(False), "https://cdn/x/vod.m3u8")
    assert "#EXT-X-TARGETDURATION:6" in out


class _FakeUpstream:
    """Just enough of a `requests` response for the streaming rewriter."""

    status_code = 200

    def __init__(self, body: str) -> None:
        self._body = body

    def iter_content(self, chunk_size: int = 8192):  # noqa: ANN201 - requests API
        raw = self._body.encode("utf-8")
        for i in range(0, len(raw), 97):
            yield raw[i : i + 97]

    def close(self) -> None:
        return None


def test_the_player_media_playlist_path_serves_the_honest_tag() -> None:
    # THE PLAYER never calls `_rewrite_playlist`: its media-playlist requests go
    # through `_fetch_and_rewrite_playlist_streaming`. Measured 2026-11-25, a
    # running proxy answered a fresh live session with TARGETDURATION=6 over
    # 14 × EXTINF:2.0 while this test's sibling passed — the rewrite was wired
    # into the path the browser does not use.
    from services.preview.proxy import _fetch_and_rewrite_playlist_streaming

    session = _session(True)
    session.touch = lambda: None
    deps = SimpleNamespace(
        open_upstream=lambda session, url: _FakeUpstream(_body([2.0] * 14))
    )
    body, status = _fetch_and_rewrite_playlist_streaming(
        session, "https://cdn/x/live.m3u8", deps=deps
    )
    text = body.decode("utf-8")
    assert status == 200
    assert "#EXT-X-TARGETDURATION:2" in text, text[:200]
    assert "#EXT-X-TARGETDURATION:6" not in text


def test_the_streaming_path_leaves_a_finished_live_body_alone() -> None:
    from services.preview.proxy import _fetch_and_rewrite_playlist_streaming

    session = _session(True)
    session.touch = lambda: None
    deps = SimpleNamespace(
        open_upstream=lambda session, url: _FakeUpstream(_body([2.0] * 6, endlist=True))
    )
    body, _ = _fetch_and_rewrite_playlist_streaming(
        session, "https://cdn/x/live.m3u8", deps=deps
    )
    assert "#EXT-X-TARGETDURATION:6" in body.decode("utf-8")
