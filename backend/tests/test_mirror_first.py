"""Mirror-first: a walled Twitch/Kick VOD is served from the same YouTube VOD.

Known answer (real archive 2026-11-24, read-only probe): capture
`twitch-live-cellbit-1795473108000`, walled Twitch VOD `2938789341`, public
YouTube copy `CGl2GnJRV4g`. Only the NETWORK leaves are patched here: the
channel listing and the one yt-dlp metadata extract. The resolver, the archive
read, the window merge and the route are the real code.

Run from the backend directory:
    python -m pytest tests/test_mirror_first.py -q
"""
from __future__ import annotations

import json
import sys
import pytest
from fastapi.testclient import TestClient

from app import app  # noqa: F401 - import routers BEFORE channel-listing seam patches
from routers import archive, preview as preview_router
from services.preview.state_model import PreviewSession
from services import archive_db, cross_platform as cp

CAPTURE = "twitch-live-cellbit-1795473108000"
TWITCH = "2938789341"
YOUTUBE = "CGl2GnJRV4g"
MIRROR_URL = f"https://www.youtube.com/watch?v={YOUTUBE}"
SOURCE_START = 1795473114.0  # 2026-11-23T22:31:54Z, the archive row's started_at
MIRROR_RELEASE = 1795473275.0  # yt-dlp release_timestamp, 2026-11-23T22:34:35Z
# The 14 chat hits from the owner's `fantasma` search, scoped to the capture.
HIT_OFFSETS = (
    696.2, 1092.0, 5471.4, 5912.4, 6139.0, 9214.2, 13566.1, 13576.6,
    13754.8, 13790.1, 15330.4, 25018.9, 25171.2, 25377.3,
)
KEY = "7-demonios-ou-mais-todos-os-dias-gta-6|2026-11-23"


def _hits() -> list[dict]:
    return [{
        "kind": "message", "platform": "twitch", "video_id": CAPTURE,
        "offset_sec": t, "channel": "cellbit", "text": "navio fantasma",
        "title": "7 demonios ou mais todos os dias (GTA 6)",
        "date": "2026-11-23T22:31:48+00:00", "score": 1.5,
    } for t in HIT_OFFSETS]


def _seed_archive() -> None:
    archive_db.upsert_video({
        "platform": "twitch", "video_id": CAPTURE, "channel": "cellbit",
        "title": "7 demonios ou mais todos os dias (GTA 6)", "kind": "live",
        "started_at": "2026-11-23T22:31:48+00:00",
        "duration_sec": 26294.44, "canonical_key": KEY,
    })
    archive_db.upsert_video({
        "platform": "twitch", "video_id": TWITCH, "channel": "cellbit",
        "title": "7 demonios ou mais todos os dias (GTA 6)", "kind": "vod",
        "started_at": "2026-11-23T22:31:54Z",
        "duration_sec": 26160.0, "canonical_key": KEY,
    })
    archive_db.mark_vod_unavailable(
        "twitch", TWITCH,
        "TwitchVodUnavailable: subscriber-only Twitch VOD: no rendition is "
        "playable without a channel-subscription cookie",
    )
    # The archive's mirror row has a WRONG started_at (a detection time) and a
    # different canonical_key: neither may be used as the offset proof.
    archive_db.upsert_video({
        "platform": "youtube", "video_id": YOUTUBE, "channel": "cellbitlives",
        "title": "CELLBIT JOGANDO GTA 6 MAIS UMA VEZ", "kind": "stream",
        "started_at": "2026-11-24T06:02:27+00:00",
        "duration_sec": 26005.0,
        "canonical_key": "cellbit-jogando-gta-6-mais-uma-vez-2026-11-24-02-16",
    })


def _listing(*_args, **_kwargs) -> list[dict]:
    return [
        {"id": YOUTUBE, "title": "CELLBIT JOGANDO GTA 6 MAIS UMA VEZ",
         "duration": 26005.0},
        {"id": "tyl-0k0Px8w", "title": "CELLBIT JOGANDO GTA 6 MAIS UMA VEZ",
         "duration": 6731.0},
        {"id": "kd4OVXavTFk", "title": "CELLBIT JOGANDO GTA 6 COMO NUNCA VISTO ANTES",
         "duration": 40195.0},
    ]


def _metadata(*_args, **_kwargs) -> dict:
    return {
        "id": YOUTUBE, "duration": 26005,
        # `timestamp` is the 06:02Z detection time: release wins.
        "timestamp": 1795500147, "release_timestamp": MIRROR_RELEASE,
    }


@pytest.fixture
def mirror_world(monkeypatch):
    _seed_archive()
    cp._MIRROR_CACHE.clear()
    cp._MIRROR_META_CACHE.clear()

    class _FakeYtdlp:
        @staticmethod
        def list_channel_videos(*_a, **_k):
            return _listing()

    # Same seam the existing cross-platform test uses: the channel-listing
    # module, not the resolver. Importing it at module level would pin the
    # package attribute and break that test's sys.modules patch.
    monkeypatch.setitem(sys.modules, "services.archive_ytdlp", _FakeYtdlp)
    monkeypatch.setattr(
        sys.modules["services"], "archive_ytdlp", _FakeYtdlp, raising=False
    )
    monkeypatch.setattr(cp, "_extract_mirror_metadata", _metadata)
    yield
    cp._MIRROR_CACHE.clear()
    cp._MIRROR_META_CACHE.clear()
    # A shared scratch DB must not leak these rows into context-join tests.
    archive_db.execute(
        "DELETE FROM videos WHERE video_id IN (?,?,?)",
        (CAPTURE, TWITCH, YOUTUBE),
    )


def test_refused_channel_listing_cannot_veto_the_archive_row(monkeypatch, mirror_world):
    """The :7898 failure: a 404 listing turned every join into 'no mirror'."""

    class _Refused:
        @staticmethod
        def list_channel_videos(*_a, **_k):
            raise RuntimeError("HTTP Error 404: Not Found (rate gate)")

    monkeypatch.setitem(sys.modules, "services.archive_ytdlp", _Refused)
    monkeypatch.setattr(
        sys.modules["services"], "archive_ytdlp", _Refused, raising=False
    )
    cp._MIRROR_CACHE.clear()
    plan = cp.mirror_plan_for_source(
        platform="twitch", video_id=TWITCH,
        source_url=f"https://www.twitch.tv/videos/{TWITCH}", walled=True,
    )
    assert plan is not None
    assert plan["video_id"] == YOUTUBE and plan["offset_sec"] == -161.0
    assert "listing" not in plan["evidence"]


def test_refused_listing_miss_is_not_cached_across_requests(monkeypatch, mirror_world):
    calls = []

    class _Refused:
        @staticmethod
        def list_channel_videos(*_a, **_k):
            calls.append(1)
            raise RuntimeError("HTTP Error 404: Not Found (rate gate)")

    monkeypatch.setitem(sys.modules, "services.archive_ytdlp", _Refused)
    monkeypatch.setattr(
        sys.modules["services"], "archive_ytdlp", _Refused, raising=False
    )
    cp._MIRROR_CACHE.clear()
    args = dict(platform="twitch", channel="cellbit",
                duration_sec=40195.0, video_id="2936467645")
    assert cp.find_mirror(**args) is None
    assert cp.find_mirror(**args) is None
    assert len(calls) >= 2 and not cp._MIRROR_CACHE


def test_bot_gated_metadata_uses_the_proven_offset(monkeypatch, mirror_world):
    """A YouTube bot gate must not turn a proved mirror into 'no mirror'."""
    key = cp._mirror_proof_key(YOUTUBE)
    archive_db._meta_set(key, json.dumps({
        "release_timestamp": MIRROR_RELEASE, "duration": 26005,
        "proved_at": 1795473275,
    }))
    def _gated(*_a, **_k):
        raise RuntimeError("Sign in to confirm you're not a bot")
    monkeypatch.setattr(cp, "_extract_mirror_metadata", _gated)
    cp._MIRROR_CACHE.clear()
    cp._MIRROR_META_CACHE.clear()
    try:
        plan = cp.mirror_plan_for_source(
            platform="twitch", video_id=TWITCH,
            source_url=f"https://www.twitch.tv/videos/{TWITCH}", walled=True,
        )
        assert plan is not None
        assert plan["video_id"] == YOUTUBE and plan["offset_sec"] == -161.0
    finally:
        archive_db.execute("DELETE FROM semantic_meta WHERE key = ?", (key,))


def test_join_retargets_every_segment_with_the_proven_offset(mirror_world):
    plan = archive.build_context_join_segments(
        _hits(), window_sec=150, max_sec=3600, max_segments=40
    )
    segs = plan["segments"]
    assert abs(plan["total_sec"] - 1848.2) <= 0.5
    assert plan["skipped_unplayable"] == 0
    assert all(s["platform"] == "youtube" and s["video_id"] == YOUTUBE for s in segs)
    assert segs[0]["start_sec"] == pytest.approx(454.154, abs=1.0)
    assert segs[-1]["end_sec"] == pytest.approx(25285.282, abs=1.0)
    assert plan["mirrored"] == [{
        "from": f"https://www.twitch.tv/videos/{TWITCH}",
        "to": MIRROR_URL,
        "offset_sec": -161.0,
        "evidence": (
            "archive row (same handle, started within 12 h) confirmed by "
            "mirror metadata duration"
        ),
    }], plan["mirrored"]
    assert all(not s.get("mirror_note") for s in segs)


def test_no_offset_keeps_the_segment_and_says_why(monkeypatch, mirror_world):
    monkeypatch.setattr(cp, "_extract_mirror_metadata", lambda *_a, **_k: {
        "id": YOUTUBE, "duration": 26005, "timestamp": 1795500147,
    })
    plan = archive.build_context_join_segments(
        [_hits()[0]], window_sec=150, max_sec=3600, max_segments=40
    )
    seg = plan["segments"][0]
    assert seg["platform"] == "twitch" and seg["video_id"] == TWITCH
    assert seg["start_sec"] == pytest.approx(615.2, abs=1.0)
    assert "no mirror with a proved time offset" in seg["mirror_note"]
    assert plan["mirrored"] == []


def test_segments_outside_the_mirror_are_skipped(monkeypatch, mirror_world):
    # A 1 000 s late mirror is still inside the plausibility bound, but the
    # last window no longer fits its 26 005 s timeline.
    monkeypatch.setattr(cp, "_extract_mirror_metadata", lambda *_a, **_k: {
        "id": YOUTUBE, "duration": 26005,
        "release_timestamp": SOURCE_START - 1000.0,
    })
    plan = archive.build_context_join_segments(
        _hits(), window_sec=150, max_sec=3600, max_segments=40
    )
    assert len(plan["segments"]) == 9
    assert plan["skipped_unplayable"] == 3
    assert all(s["video_id"] == YOUTUBE for s in plan["segments"])


def test_preview_session_switches_a_walled_vod_to_the_mirror(
    monkeypatch, mirror_world
):
    seen: dict = {}

    def fake_pending(url, crop_start, crop_end, **_kwargs):
        seen.update(url=url, crop_start=crop_start, crop_end=crop_end)
        return PreviewSession(
            session_id="mirror-preview", vod_url=url, master_url=url,
            entry_url=url, platform="YouTube", kind="hls",
            crop_start=crop_start, crop_end=crop_end,
        )

    monkeypatch.setattr(preview_router, "create_session_pending", fake_pending)
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda *_a, **_k: False
    )
    from app import app

    with TestClient(app) as client:
        resp = client.post("/api/preview/session", json={
            "url": f"https://www.twitch.tv/videos/{TWITCH}",
            "crop_start": 500.0, "crop_end": 700.0, "prefer_height": 360,
        })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["master_url"].startswith("/api/preview/hls/mirror-preview/")
    assert body["mirrored_from"] == f"https://www.twitch.tv/videos/{TWITCH}"
    assert body["mirror_offset_sec"] == -161.0
    assert body["mirror_note"]
    assert seen["url"] == MIRROR_URL
    assert seen["crop_start"] == pytest.approx(339.0, abs=0.01)
    assert seen["crop_end"] == pytest.approx(539.0, abs=0.01)
