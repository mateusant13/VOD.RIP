"""A fully warm row must not wait on a resolve for its master playlist.

Reproduced 2026-11-08 on the live app (gate arm, Kick
``72e564c1-fb64-45f7-bc6d-caf73e42d90c``): ``/api/preview/warm/status`` answered
``ready=true seconds=10.0 playlist_cached=true`` and the very next
``GET .../master.m3u8`` answered **404 "Preview session has no upstream master
yet"** in 16 ms — repeatedly, until the Kick resolve finished. All 24 warm arms
of ``scripts/verify-warm-instant.mjs`` reported ``ATTRIB:
master-retries(N)-despite-ready`` and the first frame landed at 629-4699 ms
against a 400 ms budget.

Run from backend/:  python -m pytest tests/test_warm_master_path.py -q
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.preview import hls, vod_head

KICK_URL = "https://kick.com/titiltei/videos/72e564c1-fb64-45f7-bc6d-caf73e42d90c"
VID = "72e564c1-fb64-45f7-bc6d-caf73e42d90c"
MEDIA = "https://stream.kick.com/media/hls/160p30/playlist.m3u8"
PLAYLIST = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
    "#EXTINF:4.0,\nseg0.ts\n#EXTINF:4.0,\nseg1.ts\n#EXT-X-ENDLIST\n"
)


def _write_head(root: Path, *, playlist: bool = True, height: int = 160) -> None:
    head = root / "vod_head"
    head.mkdir(parents=True, exist_ok=True)
    (head / f"kick_{VID}_{height}.bin").write_bytes(
        b"\x00" * (vod_head._VOD_HEAD_MIN_BYTES + 1024)
    )  # the on-disk contract refuses a short head
    (head / f"kick_{VID}_{height}.json").write_text(json.dumps({
        "platform": "Kick", "vid": VID, "height": height,
        "total": 400_000, "bytes": vod_head._VOD_HEAD_MIN_BYTES + 1024, "head_seconds": 10.0,
        "media_playlist": MEDIA, "segments": [],
    }), encoding="utf-8")
    if playlist:
        digest = vod_head._playlist_path("Kick", VID, MEDIA).name.rsplit("_pl_", 1)[1]
        (head / f"kick_{VID}_pl_{digest}").write_text(PLAYLIST, encoding="utf-8")


class _Session:
    """The fields the master path reads; a real PreviewSession needs a resolve."""

    kind = "hls"
    vod_url = KICK_URL
    platform = "Kick"
    master_url = ""
    entry_url = ""
    custom_master = None
    is_live = False
    session_id = "probe"
    live_open_at = 0.0

    def __init__(self) -> None:
        self.allowed_hosts: set[str] = set()
        # `_proxy_url` mints one id per upstream URI; a real session carries both
        # maps, and the master path mints exactly one (the media playlist).
        self.resource_map: dict[str, str] = {}
        self.resource_by_id: dict[str, str] = {}

    def touch(self) -> None:
        pass


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: tmp_path / "vod_head")
    monkeypatch.setattr(vod_head, "_SEGMENT_INDEX", {})
    return tmp_path


def test_warmed_media_playlist_reads_the_head_off_disk(head_dir):
    _write_head(head_dir)
    out = vod_head.warmed_media_playlist(KICK_URL, "Kick")
    assert out is not None, "a warm head with its playlist must yield the media URL"
    media, bandwidth = out
    assert media == MEDIA
    assert bandwidth == int(400_000 * 8 / 10.0)


def test_warmed_media_playlist_refuses_a_head_without_its_playlist(head_dir):
    _write_head(head_dir, playlist=False)
    assert vod_head.warmed_media_playlist(KICK_URL, "Kick") is None, (
        "handing the player a media URL whose body is not on disk is the 404 again"
    )


def test_proxy_master_serves_the_warm_head_instead_of_404(head_dir, monkeypatch):
    _write_head(head_dir)
    session = _Session()
    monkeypatch.setattr(hls, "get_session", lambda sid: session)

    body, ctype, headers, status = hls.proxy_master("probe")

    assert status == 200, "a warm row must never answer 404 'no upstream master yet'"
    assert ctype == "application/vnd.apple.mpegurl"
    text = body.decode()
    assert text.lstrip().startswith("#EXTM3U")
    assert "#EXT-X-STREAM-INF" in text
    assert f"/api/preview/hls/{session.session_id}/resource?id=" in text, (
        "the media URL must go through the local proxy: the raw CDN URL bypasses "
        "the rewrite and the platform's referer check"
    )
    assert "stream.kick.com" in session.allowed_hosts


def test_proxy_master_keeps_its_error_when_nothing_is_warm(head_dir, monkeypatch):
    # No head written: the old path must still refuse rather than invent a master.
    monkeypatch.setattr(hls, "get_session", lambda sid: _Session())
    with pytest.raises(ValueError, match="no upstream master yet"):
        hls.proxy_master("probe")
