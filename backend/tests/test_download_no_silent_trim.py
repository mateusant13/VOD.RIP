"""A download must never silently shorten the window the user asked for.

Defect (measured 2026-11-23): `download_video`/`download_clip` called
`_cap_estimated_bytes`, which kept the estimate under a 1 GB ceiling by
REWRITING the crop — a 40-minute 1080p request became a shorter one and the
player never told the user. The owner asked for a 30-minute 1080p window and it
was truncated. The cap is gone; the requested crop is downloaded as-is.

RED ARM: restore `_cap_estimated_bytes` + the `if cap_warning: req.crop_end =
adj_end` block and `test_a_40_minute_1080p_window_is_not_trimmed` fails with
`crop_end` below 2400.
"""
from __future__ import annotations

import asyncio

import pytest

from routers import downloads
from models.schemas import DownloadRequest


def _meta_1080p_40min() -> dict:
    # ~8.5 Mbps 1080p over 2400 s -> ~2.55 GB, well over the old 1 GB ceiling.
    return {
        "duration": 2400.0,
        "size_by_quality": {"1080p": 2_550_000_000},
        "title": "t",
        "channel": "c",
        "thumbnail": None,
        "duration_string": None,
    }


def _drive(monkeypatch, req: DownloadRequest):
    captured: dict = {}

    async def _meta(_req, _platform):
        return _meta_1080p_40min()

    class _Mgr:
        def start_download(self, **kwargs):
            captured.update(kwargs)
            return "dl-test"

    monkeypatch.setattr(downloads, "_resolve_queue_meta", _meta)
    monkeypatch.setattr(downloads, "_validate_download_url", lambda _u: "Twitch")
    monkeypatch.setattr(downloads, "require_hls_crop", lambda *_a, **_k: None)
    monkeypatch.setattr(downloads, "build_output_path", lambda *_a, **_k: "X:/tmp/out.mp4")
    monkeypatch.setattr(downloads, "safe_makedirs", lambda *_a, **_k: None)
    monkeypatch.setattr(downloads, "download_mgr", _Mgr())
    monkeypatch.setattr(downloads, "download_video", downloads.download_video)

    asyncio.run(downloads.download_video(req))
    return captured


def test_a_40_minute_1080p_window_is_not_trimmed(monkeypatch):
    req = DownloadRequest(
        url="https://www.twitch.tv/videos/1234567890",
        quality="1080p",
        crop_start=0.0,
        crop_end=2400.0,
    )
    captured = _drive(monkeypatch, req)

    assert captured["crop_start"] == 0.0
    assert captured["crop_end"] == 2400.0, (
        "the requested 40-minute window was silently trimmed to fit a byte cap"
    )
    # the estimate is still reported for the progress bar, and it is the FULL one
    assert captured["estimated_bytes"] >= 2_000_000_000


def test_the_video_response_no_longer_advertises_a_cap(monkeypatch):
    req = DownloadRequest(
        url="https://www.twitch.tv/videos/1234567890",
        quality="1080p",
        crop_start=0.0,
        crop_end=2400.0,
    )
    captured: dict = {}

    async def _meta(_req, _platform):
        return _meta_1080p_40min()

    class _Mgr:
        def start_download(self, **kwargs):
            captured.update(kwargs)
            return "dl-test"

    monkeypatch.setattr(downloads, "_resolve_queue_meta", _meta)
    monkeypatch.setattr(downloads, "_validate_download_url", lambda _u: "Twitch")
    monkeypatch.setattr(downloads, "require_hls_crop", lambda *_a, **_k: None)
    monkeypatch.setattr(downloads, "build_output_path", lambda *_a, **_k: "X:/tmp/out.mp4")
    monkeypatch.setattr(downloads, "safe_makedirs", lambda *_a, **_k: None)
    monkeypatch.setattr(downloads, "download_mgr", _Mgr())

    result = asyncio.run(downloads.download_video(req))
    assert "cap_warning" not in result
