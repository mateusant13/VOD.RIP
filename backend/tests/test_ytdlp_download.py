"""Download mirror retry must shift the crop onto the mirror's timeline.

Only the network/process leaves are patched (channel listing, one yt-dlp
metadata extract, the HLS/yt-dlp transfers). The mirror resolver, the shift,
the typed refusal and the result payload are the real code.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager

import pytest

from models.schemas import DownloadState
from routers import downloads as download_router
from services import archive_db, cross_platform as cp, ytdlp_download as yd, ytdlp_guard
from services.twitch_gql_service import TwitchVodUnavailable

TWITCH = "2938789341"
YOUTUBE = "CGl2GnJRV4g"
SOURCE_URL = f"https://www.twitch.tv/videos/{TWITCH}"
MIRROR_URL = f"https://www.youtube.com/watch?v={YOUTUBE}"
SOURCE_DURATION = 26160.0
MIRROR_DURATION = 26005.0
OFFSET = -161.0
WALL = TwitchVodUnavailable(
    "subscriber-only Twitch VOD: no rendition is playable without a "
    "channel-subscription cookie"
)


def _seed_archive() -> None:
    archive_db.upsert_video({
        "platform": "twitch", "video_id": TWITCH, "channel": "cellbit",
        "title": "7 demonios ou mais todos os dias (GTA 6)", "kind": "vod",
        "started_at": "2026-11-23T22:31:54Z", "duration_sec": SOURCE_DURATION,
    })
    archive_db.mark_vod_unavailable(
        "twitch", TWITCH,
        "TwitchVodUnavailable: subscriber-only Twitch VOD: no rendition is "
        "playable without a channel-subscription cookie",
    )
    archive_db.upsert_video({
        "platform": "youtube", "video_id": YOUTUBE, "channel": "cellbitlives",
        "title": "CELLBIT JOGANDO GTA 6 MAIS UMA VEZ", "kind": "stream",
        "started_at": "2026-11-24T06:02:27+00:00",  # detection time: NOT the offset proof
        "duration_sec": MIRROR_DURATION,
    })


@pytest.fixture
def download_world(monkeypatch):
    _seed_archive()
    cp._MIRROR_CACHE.clear()
    cp._MIRROR_META_CACHE.clear()

    class _FakeYtdlp:
        @staticmethod
        def list_channel_videos(*_a, **_k):
            return [{
                "id": YOUTUBE, "title": "CELLBIT JOGANDO GTA 6 MAIS UMA VEZ",
                "duration": MIRROR_DURATION,
            }]

    monkeypatch.setitem(sys.modules, "services.archive_ytdlp", _FakeYtdlp)
    monkeypatch.setattr(
        sys.modules["services"], "archive_ytdlp", _FakeYtdlp, raising=False
    )
    monkeypatch.setattr(cp, "_extract_mirror_metadata", lambda *_a, **_k: {
        "id": YOUTUBE, "duration": MIRROR_DURATION,
        "timestamp": 1795500147, "release_timestamp": 1795473275,
    })
    monkeypatch.setattr(cp, "_platform_vod_rows", lambda *_a, **_k: [])
    monkeypatch.setattr(cp, "_platform_live_status", lambda *_a, **_k: None)
    yield
    cp._MIRROR_CACHE.clear()
    cp._MIRROR_META_CACHE.clear()
    archive_db.execute(
        "DELETE FROM videos WHERE video_id IN (?,?)", (TWITCH, YOUTUBE)
    )


def _retry(crop_start, crop_end):
    return yd._mirror_retry_details(
        original=WALL, platform="twitch", video_id=TWITCH, channel="cellbit",
        broadcast_duration=SOURCE_DURATION, source_url=SOURCE_URL,
        crop_start=crop_start, crop_end=crop_end,
    )


def test_crop_is_shifted_by_the_proven_offset(download_world):
    retry = _retry(600.0, 720.0)
    assert retry is not None
    plan, start, end = retry
    assert plan["offset_sec"] == OFFSET
    assert plan["mirrored_from"] == SOURCE_URL
    assert plan["video_id"] == YOUTUBE
    assert (start, end) == (439.0, 559.0)


def test_partial_window_is_clamped_and_out_of_range_refused(download_world):
    plan, start, end = _retry(100.0, 200.0)
    assert plan["offset_sec"] == OFFSET
    assert (start, end) == (0.0, 39.0)
    with pytest.raises(TwitchVodUnavailable, match="no playable source"):
        _retry(30_000.0, 30_200.0)


def test_download_wiring_shifts_the_crop_and_carries_the_payload(
    monkeypatch, download_world, tmp_path
):
    seen: list[tuple] = []
    out = tmp_path / "clip.mp4"

    class _Info:
        def extract_info(self, *_a, **_k):
            return {"duration": SOURCE_DURATION}

    @contextmanager
    def _fake_guard(*_a, **_k):
        yield _Info()

    def _fake_hls(url, output_path, start_sec, end_sec, *_a, **_k):
        seen.append(("hls", url, start_sec, end_sec))
        if "twitch.tv" in url:
            raise WALL
        raise AssertionError("a walled source must never reach the mirror HLS path")

    def _fake_ydl(url, opts, *_a, **_k):
        seen.append(("ydl", url))
        ranges = opts.get("download_ranges")
        assert ranges is not None
        # The real range callable produces [{'start_time': ..., 'end_time': ...}].
        seen.append(("ranges", list(ranges({}, None))))
        out.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 60_000)

    monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", _fake_guard)
    monkeypatch.setattr(yd, "_download_hls_clip", _fake_hls)
    monkeypatch.setattr(yd, "_ydl_download", _fake_ydl)

    result = yd.download_video_sync(
        SOURCE_URL, str(out), crop_start=600.0, crop_end=720.0,
    )

    assert str(result) == str(out)
    assert result.mirrored_from == SOURCE_URL
    assert result.mirror_offset_sec == OFFSET
    assert (result.crop_start, result.crop_end) == (439.0, 559.0)
    assert seen[0] == ("hls", SOURCE_URL, 600.0, 720.0)
    assert ("ydl", MIRROR_URL) in seen
    ranges = next(entry for entry in seen if entry[0] == "ranges")[1]
    assert abs(ranges[0]["start_time"] - 439.0) < 0.01
    assert abs(ranges[0]["end_time"] - 559.0) < 0.01
    sidecar = json.loads((out.parent / (out.name + ".mirror.json")).read_text())
    assert sidecar == result.as_dict()
    state = DownloadState(download_id="d1", url=SOURCE_URL, output_file=str(out))
    assert download_router._with_mirror_payload(state).extra == sidecar
