"""A progressive head IS the row's whole warm — it has no playlist to store.

MEASURED 2026-11-15, this box: Twitch's resolver hands back a direct
``.../landscape/h264/360/index.mp4`` (``segments: []``, ``bytes: 270000``,
``head_seconds: 6.0``). ``_warm_progressive`` writes it and never calls
``_store_playlist`` — there is no master to follow — but
``warm_refresher.head_is_fresh`` demanded ``playlist_age_sec(...) is not None``
for EVERY row. A progressive row therefore answered ``(False, 0.02)`` one
millisecond after a successful capture, was re-captured on every pass forever,
and the pass still counted it ``captured``.

Measured cost before the fix: 0 of 60 planned Twitch rows fresh while the head
dir held 449 MB, and 44 of 45 channel/platform pairs with a cold top-8. After:
8 of 45.

The negative arm is the point: an HLS row with a head and NO playlist must
still read stale, because for that shape the playlist really is missing work.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.preview import vod_head  # noqa: E402
from services.preview import warm_refresher  # noqa: E402


def _write_tier(directory: Path, platform: str, vid: str, *, source: str, height: int = 360) -> None:
    """One warmed tier on disk: a .bin and its .json meta (the real shape)."""
    base = directory / f"{platform.lower()}_{vid}_{height}"
    base.with_suffix(".bin").write_bytes(b"\0" * (70 * 1024))  # above _VOD_HEAD_MIN_BYTES
    base.with_suffix(".json").write_text(
        json.dumps(
            {
                "platform": platform,
                "vid": vid,
                "height": height,
                "total": 2_929_971,
                "bytes": 70 * 1024,
                "head_seconds": 6.0,
                "segments": [],
                "source": source,
            }
        ),
        encoding="utf-8",
    )


def _fresh_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: tmp_path)
    vod_head.invalidate_head_index()
    return tmp_path


def test_a_progressive_head_is_fresh_without_any_playlist(tmp_path, monkeypatch):
    """The arm that fails on the old code: MP4 head, no playlist, must be FRESH."""
    d = _fresh_dir(tmp_path, monkeypatch)
    vid = "ProgressiveRow"
    _write_tier(d, "Twitch", vid, source="https://cdn.example/nauth/x/landscape/h264/360/index.mp4?sig=abc")

    assert vod_head.playlist_age_sec("Twitch", vid) is None, "precondition: no playlist on disk"
    assert vod_head.head_is_progressive("Twitch", vid) is True

    fresh, age = warm_refresher.head_is_fresh("Twitch", vid)
    assert fresh is True, "a direct-MP4 head is the whole warm for that shape"
    assert age is not None and age < warm_refresher.HEAD_REFRESH_AFTER_SEC


def test_an_hls_head_without_a_playlist_is_still_stale(tmp_path, monkeypatch):
    """The negative arm: for an HLS row the playlist IS missing work."""
    d = _fresh_dir(tmp_path, monkeypatch)
    vid = "HlsRow"
    _write_tier(d, "Kick", vid, source="https://cdn.example/path/master.m3u8?token=1")

    assert vod_head.head_is_progressive("Kick", vid) is False
    fresh, age = warm_refresher.head_is_fresh("Kick", vid)
    assert fresh is False, "HLS row with no playlist keeps paying the upstream fetch"
    assert age is not None


def test_a_fresh_progressive_head_does_not_go_stale_while_the_bound_holds(tmp_path, monkeypatch):
    """A SECOND PASS must skip it, which is what stops the re-capture loop."""
    d = _fresh_dir(tmp_path, monkeypatch)
    vid = "StaysFresh"
    _write_tier(d, "Twitch", vid, source="https://cdn.example/a/landscape/h264/720/index.mp4")
    assert warm_refresher.head_is_fresh("Twitch", vid)[0] is True

    # an old progressive head crosses the bound and becomes work again
    old = time.time() - (warm_refresher.HEAD_REFRESH_AFTER_SEC + 60.0)
    for p in d.iterdir():
        import os

        os.utime(p, (old, old))
    vod_head.invalidate_head_index()
    fresh, age = warm_refresher.head_is_fresh("Twitch", vid)
    assert fresh is False, "past HEAD_REFRESH_AFTER_SEC the row must be re-captured"
    assert age is not None and age >= warm_refresher.HEAD_REFRESH_AFTER_SEC
