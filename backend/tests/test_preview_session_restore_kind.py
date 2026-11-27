"""A warm snapshot carrying a cached progressive file restores as PROGRESSIVE.

MEASURED DEFECT (2026-11-12, twitch clip, gate `--phase`): the create body said
`kind=hls, playlist_ready=false`, `master.m3u8` answered 409 on ten tries over
19.4 s while `/stream.mp4` served a real MP4 in 157 ms. The resolve path sets
kind and path together; the SNAPSHOT restore carried the path without the kind,
so the two halves disagreed. This file exercises the real restore method with
the path set, so deleting the invariant at session.py goes RED.
"""
from __future__ import annotations

import pathlib
import sys


BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services.preview.session import PreviewManager  # noqa: E402

VID = "dQw4w9WgXcQ"
URL = f"https://www.youtube.com/watch?v={VID}"
SID = "a1b2c3d4e5f60001"


def _snapshot(tmp_path: pathlib.Path, cached: str | None) -> dict:
    return {
        "session_id": SID,
        "cache_dir": str(tmp_path / "cache"),
        "master_url": f"/api/preview/hls/{SID}/master.m3u8",
        # A host-bearing entry makes the servability predicate pass on its own,
        # so the ONLY thing that can turn this session progressive is the
        # cached-progressive invariant under test.
        "entry_url": "https://manifest.googlevideo.com/api/manifest/hls_variant/x/index.m3u8",
        "platform": "YouTube",
        "http_headers": {},
        "allowed_hosts": [],
        "kind": "hls",
        "custom_master": None,
        "variant_muxed": {},
        "variant_entries": [],
        "vod_duration": 613.0,
        "cached_progressive_path": cached,
    }


def _restore(monkeypatch, snap: dict):
    monkeypatch.setattr(PreviewManager, "_persist_sessions", lambda self: None, raising=False)
    return PreviewManager()._reuse_youtube_snapshot(
        URL, 0.0, 0.0, 360, snap, anonymous=False, prove_muxed=False
    )


def test_snapshot_with_cached_progressive_path_restores_as_progressive(tmp_path, monkeypatch):
    cached = tmp_path / "prog.mp4"
    cached.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    session = _restore(monkeypatch, _snapshot(tmp_path, str(cached)))
    assert session.cached_progressive_path == str(cached)
    assert session.kind == "progressive", (
        "a session that carries a cached progressive file must restore as "
        "progressive, or hls.proxy_master will 409 it forever"
    )


def test_snapshot_without_cached_path_keeps_its_hls_kind(tmp_path, monkeypatch):
    """Control: the first arm is not just 'everything is progressive'."""
    session = _restore(monkeypatch, _snapshot(tmp_path, None))
    assert session.cached_progressive_path is None
    assert session.kind == "hls"
