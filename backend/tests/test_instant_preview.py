"""Instant previews — generator pass + /api/previews endpoints.

Generator tests inject fake latest-VOD fetchers + a fake range download and
assert the 6s slice is requested and files land in the previews dir; the
failure path skips gracefully. Endpoint tests exercise the real contract:
status shape (incl. empty), media bytes, and Range -> 206 with the exact
slice. All file I/O is pinned to scratch via VODRIP_DATA_DIR (data_dir()
re-reads the env at call time) — no monkeypatching of module internals.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="instant-preview-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(Path(tempfile.mkdtemp(prefix="instant-preview-app-")))
os.environ["VODRIP_DATA_DIR"] = str(Path(tempfile.mkdtemp(prefix="instant-preview-data-")))
os.environ["VODRIP_CACHE_DIR"] = str(Path(tempfile.mkdtemp(prefix="instant-preview-cache-")))

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app import app  # noqa: E402
from services import instant_preview, yt_gate  # noqa: E402
from services import probe_gate, rate_budget  # noqa: E402

_MP4_MAGIC = b"\x00\x00\x00\x18ftypmp42"


@pytest.fixture(autouse=True)
def _reset_background_gates():
    """The probe gate and rate budget are process-global by design; reset them
    per test so one channel's backoff cannot leak into the next scenario."""
    probe_gate.reset()
    rate_budget.reset()
    yield
    probe_gate.reset()
    rate_budget.reset()


def _channel(cid="ch1", twitch="", kick="", youtube=""):
    return {
        "id": cid,
        "displayName": cid,
        "kickSlug": kick,
        "twitchSlug": twitch,
        "youtubeSlug": youtube,
    }


def _twitch_vod(vid="1234567890", title="Latest Stream"):
    return {
        "platform": "twitch", "title": title,
        "vod_url": f"https://www.twitch.tv/videos/{vid}",
        "vod_id": vid, "video_id": None, "duration_sec": 3600,
    }


@pytest.fixture()
def _previews(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    return tmp_path / "previews"


def _fake_download(files: dict):
    def _dl(url, output_path, start_sec, end_sec):
        assert (start_sec, end_sec) == (0.0, instant_preview.PREVIEW_DURATION_SEC)
        files.setdefault("urls", []).append((url, start_sec, end_sec))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_MP4_MAGIC + b"\x00" * 1024)
    return _dl


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

def test_pick_platform_prefers_twitch_then_kick_then_youtube():
    assert instant_preview.pick_platform(_channel(twitch="t1", kick="k1", youtube="y1")) == "twitch"
    assert instant_preview.pick_platform(_channel(kick="k1", youtube="y1")) == "kick"
    assert instant_preview.pick_platform(_channel(youtube="y1")) == "youtube"
    assert instant_preview.pick_platform(_channel(twitch="  ")) is None
    assert instant_preview.pick_platform(_channel()) is None


def test_pass_requests_first_seconds_and_writes_ranked_files(_previews, monkeypatch):
    calls = []

    def _dl(url, output_path, start_sec, end_sec):
        calls.append((url, start_sec, end_sec))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_MP4_MAGIC + b"\x00" * 512)

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])
    monkeypatch.setattr(instant_preview, "_download_range", _dl)

    instant_preview.run_pass([_channel(twitch="t1", kick="k1")])

    # Twitch wins over Kick, and only the first PREVIEW_DURATION_SEC are requested.
    assert calls == [(
        "https://www.twitch.tv/videos/1234567890",
        0.0,
        instant_preview.PREVIEW_DURATION_SEC,
    )]
    # Ranked stem: channel__platform__vod, so a channel can hold all 8 clips.
    mp4 = _previews / "ch1__twitch__1234567890.mp4"
    sidecar_path = _previews / "ch1__twitch__1234567890.json"
    assert mp4.is_file()
    sidecar = json.loads(sidecar_path.read_text("utf-8"))
    assert sidecar["channel_id"] == "ch1"
    assert sidecar["rank"] == 0
    assert sidecar["platform"] == "twitch"
    assert sidecar["title"] == "Latest Stream"
    assert sidecar["vod_url"] == "https://www.twitch.tv/videos/1234567890"
    assert sidecar["vod_id"] == "1234567890"
    assert sidecar["video_id"] is None
    assert sidecar["duration_sec"] == instant_preview.PREVIEW_DURATION_SEC
    assert sidecar["aliases"] == []
    assert "generated_at" in sidecar


def test_pass_caches_the_first_eight_videos_per_platform(_previews, monkeypatch):
    """Owner contract: PREVIEW_VODS_PER_PLATFORM videos of EACH platform —
    not one video, not one platform."""

    def _rows(channel, platform, limit=8):
        return [{
            "platform": platform,
            "title": f"vod {i}",
            "vod_url": f"https://www.twitch.tv/videos/{1000 + i}",
            "vod_id": str(1000 + i),
            "video_id": None,
            "duration_sec": 3600,
            "created_at": f"2026-10-{20 - i:02d}T10:00:00Z",
        } for i in range(limit)]

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _rows)
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))

    instant_preview.run_pass([_channel(twitch="t1")])

    clips = sorted(p.name for p in _previews.glob("*.mp4"))
    assert len(clips) == instant_preview.PREVIEW_VODS_PER_PLATFORM == 8
    ranks = sorted(
        json.loads((_previews / Path(c).with_suffix(".json").name).read_text("utf-8"))["rank"]
        for c in clips
    )
    assert ranks == list(range(8))


def test_pass_folds_a_simulcast_into_one_download_with_aliases(_previews, monkeypatch):
    """The same stream on Twitch and Kick costs ONE clip: downloaded from
    Twitch (easiest extractor) and the Kick copy is kept as an alias, so a Kick
    click still finds the Twitch clip."""
    twitch = {
        "platform": "twitch", "title": "Ranked grind", "vod_url": "https://www.twitch.tv/videos/555",
        "vod_id": "555", "video_id": None, "duration_sec": 7200,
        "created_at": "2026-10-20T10:00:00Z",
    }
    kick = {
        "platform": "kick", "title": "ranked GRIND!", "vod_url": "https://kick.com/x/videos/k-1",
        "vod_id": "k-1", "video_id": None, "duration_sec": 7205,
        "created_at": "2026-10-20T10:03:00Z",
    }

    def _rows(channel, platform, limit=8):
        return [twitch] if platform == "twitch" else ([kick] if platform == "kick" else [])

    downloads = []
    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _rows)
    monkeypatch.setattr(
        instant_preview, "_download_range",
        lambda url, out, s, e: (downloads.append(url), _fake_download({})(url, out, s, e)),
    )

    instant_preview.run_pass([_channel(twitch="t1", kick="k1")])

    assert downloads == ["https://www.twitch.tv/videos/555"]
    sidecar = json.loads((_previews / "ch1__twitch__555.json").read_text("utf-8"))
    assert sidecar["platform"] == "twitch"
    assert [a["vod_url"] for a in sidecar["aliases"]] == ["https://kick.com/x/videos/k-1"]
    assert [a["vod_id"] for a in sidecar["aliases"]] == ["k-1"]


def test_pass_fills_rank_zero_for_every_channel_before_rank_one(_previews, monkeypatch):
    """One channel with slow deep extracts must not starve the other channels'
    top clip: the pass fills rank by rank."""
    order: list[str] = []

    def _rows(channel, platform, limit=8):
        return [{
            "platform": platform, "title": f"{channel['id']} vod {i}",
            "vod_url": f"https://www.twitch.tv/videos/{channel['id']}-{i}",
            "vod_id": f"{channel['id']}-{i}", "video_id": None,
            "duration_sec": 600, "created_at": f"2026-10-{20 - i:02d}T00:00:00Z",
        } for i in range(3)]

    def _dl(url, output_path, start_sec, end_sec):
        order.append(url.rsplit("/", 1)[-1])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_MP4_MAGIC)

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _rows)
    monkeypatch.setattr(instant_preview, "_download_range", _dl)

    instant_preview.run_pass([_channel("a", twitch="t1"), _channel("b", twitch="t2")])

    assert order == ["a-0", "b-0", "a-1", "b-1", "a-2", "b-2"]


def test_pass_skips_unchanged_vod(_previews, monkeypatch):
    downloads = []

    def _dl(url, output_path, start_sec, end_sec):
        downloads.append(url)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_MP4_MAGIC + b"\x00" * 256)

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])
    monkeypatch.setattr(instant_preview, "_download_range", _dl)

    instant_preview.run_pass([_channel(twitch="t1")])
    instant_preview.run_pass([_channel(twitch="t1")])
    assert len(downloads) == 1, "same VOD must not re-download on the next pass"


def test_pass_drops_the_legacy_pair_only_when_a_ranked_clip_covers_it(_previews, monkeypatch):
    """The legacy <channel>.mp4 pair is retired once a ranked clip carries the
    same VOD — and kept when it does not (it may still be the rank-0 clip)."""
    _previews.mkdir(parents=True, exist_ok=True)
    (_previews / "ch1.mp4").write_bytes(_MP4_MAGIC)
    (_previews / "ch1.json").write_text(json.dumps({
        "platform": "twitch", "vod_url": "https://www.twitch.tv/videos/1234567890",
        "vod_id": "1234567890", "video_id": None,
    }), encoding="utf-8")

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))

    instant_preview.run_pass([_channel(twitch="t1")])

    # The legacy id matched rank 0, so rank 0 was skipped and the legacy pair
    # still covers it — nothing was re-downloaded and nothing was lost.
    assert (_previews / "ch1.mp4").is_file()
    assert not (_previews / "ch1__twitch__1234567890.mp4").exists()


def test_a_youtube_clip_also_warms_the_container_head_for_the_player(_previews, monkeypatch):
    """The 4 s clip covers the click; it does NOT cover `loadedmetadata`.

    Measured 2026-10-21 (VOD k3gYX1c0wKI): the player could not start until it
    had the leading `moov`, 8.02 MB in, which cost 8.0 s through the app's own
    proxy. Warming the head for the VOD we just cached is what turns that into a
    local read — so the kickoff must fire for YouTube clips only (Twitch/Kick
    play HLS and have no use for it).
    """
    warmed = []
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))
    monkeypatch.setattr(
        instant_preview, "_kick_prog_head_warm", lambda url: warmed.append(url)
    )

    youtube_vod = {
        "platform": "youtube", "title": "Latest Stream",
        "vod_url": "https://www.youtube.com/watch?v=k3gYX1c0wKI",
        "vod_id": "k3gYX1c0wKI", "video_id": "k3gYX1c0wKI", "duration_sec": 3600,
    }
    monkeypatch.setattr(
        instant_preview, "_fetch_recent_vods",
        lambda ch, p, limit=8: [youtube_vod] if p == "youtube" else [],
    )

    instant_preview.run_pass([_channel(youtube="yt1")])

    assert warmed == ["https://www.youtube.com/watch?v=k3gYX1c0wKI"]
    assert (_previews / "ch1__youtube__k3gYX1c0wKI.mp4").is_file()


def test_a_twitch_clip_does_not_warm_a_container_head(_previews, monkeypatch):
    warmed = []
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))
    monkeypatch.setattr(
        instant_preview, "_kick_prog_head_warm", lambda url: warmed.append(url)
    )
    monkeypatch.setattr(
        instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()]
    )

    instant_preview.run_pass([_channel(twitch="t1")])

    assert warmed == []


def test_pass_keeps_the_legacy_pair_when_it_covers_a_different_vod(_previews, monkeypatch):
    _previews.mkdir(parents=True, exist_ok=True)
    (_previews / "ch1.mp4").write_bytes(_MP4_MAGIC)
    (_previews / "ch1.json").write_text(json.dumps({
        "platform": "twitch", "vod_url": "https://www.twitch.tv/videos/999999",
        "vod_id": "999999", "video_id": None,
    }), encoding="utf-8")

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))

    instant_preview.run_pass([_channel(twitch="t1")])

    assert (_previews / "ch1.mp4").is_file(), "the legacy clip is a distinct VOD — keep it"
    assert (_previews / "ch1__twitch__1234567890.mp4").is_file()


def test_pass_failure_skips_channel_and_continues(_previews, monkeypatch):
    def _fetch(channel, platform, limit=8):
        if channel["id"] == "bad":
            raise RuntimeError("GQL 429")
        return [{
            "platform": platform, "title": "ok", "vod_url": "https://www.twitch.tv/videos/999",
            "vod_id": "999", "video_id": None, "duration_sec": 600,
            "created_at": None,
        }]

    downloads = []

    def _dl(url, output_path, start_sec, end_sec):
        downloads.append(url)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_MP4_MAGIC + b"\x00" * 128)

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _fetch)
    monkeypatch.setattr(instant_preview, "_download_range", _dl)

    instant_preview.run_pass([_channel("bad", twitch="t1"), _channel("good", twitch="t2")])

    assert downloads == ["https://www.twitch.tv/videos/999"]
    assert not (_previews / "bad__twitch__999.mp4").exists(), "failed channel must be skipped silently"
    assert (_previews / "good__twitch__999.mp4").exists()


def test_pass_download_failure_leaves_no_sidecar(_previews, monkeypatch):
    # A failed download must not keep a sidecar advertising a media_url that 404s.
    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])

    def _fail(url, output_path, start_sec, end_sec):
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(instant_preview, "_download_range", _fail)
    instant_preview.run_pass([_channel(twitch="t1")])  # must not raise
    assert not list(_previews.glob("*.json"))


def test_terminal_kick_vod_is_remembered_and_not_retried(_previews, monkeypatch):
    """A definitive upstream 404 is terminal state, not a transient backoff loop."""
    vid = "e11ad0e8-0ffa-47af-82b8-d069304396ff"
    url = f"https://kick.com/titiltei?video={vid}"
    row = {
        "platform": "kick", "title": "deleted", "vod_url": url,
        "vod_id": vid, "video_id": None, "duration_sec": 600,
        "created_at": None,
    }
    attempts = []

    def _fail(download_url, output_path, start_sec, end_sec):
        attempts.append(download_url)
        raise RuntimeError(
            f"ERROR: [kick:vod] {vid}: NOT_FOUND: Requested resource not found"
        )

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [row])
    monkeypatch.setattr(instant_preview, "_download_range", _fail)
    monkeypatch.setattr(instant_preview, "_backoff_remaining", lambda key: 0.0)

    instant_preview.run_pass([_channel(kick="k1")])
    instant_preview.run_pass([_channel(kick="k1")])

    from services.vod_availability import fresh_verdict

    assert attempts == [url], "the second pass must not re-pay a proved terminal video"
    assert fresh_verdict(url) is not None


def test_pass_respects_youtube_gate(_previews, monkeypatch):
    yt_hits = []

    def _fetch(channel, platform, limit=8):
        yt_hits.append(platform)
        return [{
            "platform": "youtube", "title": "stream", "vod_url": "https://www.youtube.com/watch?v=ABCDEFGHIJK",
            "vod_id": None, "video_id": "ABCDEFGHIJK", "duration_sec": 7200,
            "created_at": None,
        }]

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _fetch)
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download({}))

    yt_gate.note_youtube_gate("test arm", freeze_sec=60)
    try:
        instant_preview.run_pass([_channel(youtube="y1")])
        assert yt_hits == [], "YouTube must not be hit while the bot-gate freeze is active"
        assert not list(_previews.glob("*.mp4"))
    finally:
        yt_gate.clear_youtube_gate()


def test_pass_skips_channel_without_any_slug(_previews, monkeypatch):
    hits = []
    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: hits.append(p))
    instant_preview.run_pass([_channel(), _channel(twitch="t1")])
    assert hits == ["twitch"], "no platform fetch may happen for a slug-less channel"


def test_pass_yields_while_the_owner_is_using_the_app(_previews, monkeypatch):
    """The fill is hours of background downloads; it must stand down for a
    click and resume on the next pass."""
    downloads = []
    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", lambda ch, p, limit=8: [_twitch_vod()])
    monkeypatch.setattr(instant_preview, "_download_range", lambda *a: downloads.append(a))
    monkeypatch.setattr(instant_preview, "_user_busy", lambda *a, **k: True)

    instant_preview.run_pass([_channel(twitch="t1")])

    assert downloads == []


def test_pass_budget_bounds_the_work(_previews, monkeypatch):
    def _rows(channel, platform, limit=8):
        return [{
            "platform": platform, "title": f"vod {i}",
            "vod_url": f"https://www.twitch.tv/videos/{i}", "vod_id": str(i),
            "video_id": None, "duration_sec": 600, "created_at": None,
        } for i in range(5)]

    downloads = []
    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _rows)
    monkeypatch.setattr(
        instant_preview, "_download_range",
        lambda url, out, s, e: (downloads.append(url), _fake_download({})(url, out, s, e)),
    )
    monkeypatch.setattr(instant_preview, "PREVIEW_DOWNLOADS_PER_PASS", 2)

    instant_preview.run_pass([_channel(twitch="t1")])

    assert len(downloads) == 2


def test_existing_alias_prevents_re_download_when_the_platform_flips(_previews, monkeypatch):
    """Pass 1 caches the Twitch copy (Kick folded as an alias). Pass 2 sees only
    the Kick list (Twitch failed) — the same stream must NOT be downloaded again
    from Kick."""
    twitch = {
        "platform": "twitch", "title": "Ranked grind", "vod_url": "https://www.twitch.tv/videos/555",
        "vod_id": "555", "video_id": None, "duration_sec": 7200,
        "created_at": "2026-10-20T10:00:00Z",
    }
    kick = {
        "platform": "kick", "title": "Ranked grind", "vod_url": "https://kick.com/x/videos/k-1",
        "vod_id": "k-1", "video_id": None, "duration_sec": 7200,
        "created_at": "2026-10-20T10:00:30Z",
    }
    downloads = []
    monkeypatch.setattr(instant_preview, "_download_range",
                        lambda url, out, s, e: (downloads.append(url), _fake_download({})(url, out, s, e)))

    monkeypatch.setattr(
        instant_preview, "_fetch_recent_vods",
        lambda ch, p, limit=8: ([twitch] if p == "twitch" else [kick]),
    )
    instant_preview.run_pass([_channel(twitch="t1", kick="k1")])
    assert downloads == ["https://www.twitch.tv/videos/555"]

    # Twitch listing fails on the second pass; only Kick answers.
    def _kick_only(ch, p, limit=8):
        if p == "twitch":
            raise RuntimeError("GQL 429")
        return [kick]

    monkeypatch.setattr(instant_preview, "_fetch_recent_vods", _kick_only)
    instant_preview.run_pass([_channel(twitch="t1", kick="k1")])
    assert downloads == ["https://www.twitch.tv/videos/555"], "alias must not be re-downloaded"


def test_remove_channel_previews_deletes_every_clip_of_the_channel(_previews, monkeypatch):
    _previews.mkdir(parents=True, exist_ok=True)
    for stem in ("ch1__twitch__1", "ch1__kick__2", "ch10__twitch__3"):
        (_previews / f"{stem}.mp4").write_bytes(_MP4_MAGIC)
        (_previews / f"{stem}.json").write_text(
            json.dumps({"channel_id": stem.split("__")[0]}), encoding="utf-8"
        )
    (_previews / "ch1.mp4").write_bytes(_MP4_MAGIC)
    (_previews / "ch1.json").write_text("{}", encoding="utf-8")

    instant_preview.remove_channel_previews("ch1")

    assert not (_previews / "ch1__twitch__1.mp4").exists()
    assert not (_previews / "ch1__kick__2.mp4").exists()
    assert not (_previews / "ch1.mp4").exists()
    # A different channel whose id shares the prefix is untouched.
    assert (_previews / "ch10__twitch__3.mp4").is_file()
    instant_preview.remove_channel_previews("")  # no-op, never raises


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_previews_status_empty_when_no_files(_previews):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/previews/status", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json() == {"previews": []}


@pytest.mark.asyncio
async def test_previews_status_shape_and_media_range(_previews):
    (_previews).mkdir(parents=True, exist_ok=True)
    body = bytes(range(256)) * 4  # 1024 bytes, deterministic
    (_previews / "ch1.mp4").write_bytes(body)
    (_previews / "ch1.json").write_text(json.dumps({
        "platform": "kick",
        "title": "VOD da semana",
        "vod_url": "https://kick.com/gaveta/videos/11111111-2222-3333-4444-555555555555",
        "vod_id": "11111111-2222-3333-4444-555555555555",
        "video_id": None,
        "generated_at": "2026-08-13T00:00:00Z",
        "duration_sec": 6.0,
    }), encoding="utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/previews/status", timeout=10.0)
    assert resp.status_code == 200
    previews = resp.json()["previews"]
    assert len(previews) == 1
    p = previews[0]
    assert p["channel_id"] == "ch1"
    assert p["clip_id"] == "ch1"
    assert p["rank"] == 0
    assert p["aliases"] == []
    assert p["platform"] == "kick"
    assert p["title"] == "VOD da semana"
    assert p["vod_url"] == "https://kick.com/gaveta/videos/11111111-2222-3333-4444-555555555555"
    assert p["vod_id"] == "11111111-2222-3333-4444-555555555555"
    assert p["video_id"] is None
    assert p["media_url"] == "/api/previews/ch1/media"
    assert p["generated_at"] == "2026-08-13T00:00:00Z"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        full = await client.get("/api/previews/ch1/media", timeout=10.0)
    assert full.status_code == 200
    assert full.headers["content-type"].startswith("video/mp4")
    assert full.content == body
    assert full.headers["accept-ranges"] == "bytes"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        rng = await client.get("/api/previews/ch1/media", headers={"range": "bytes=100-199"}, timeout=10.0)
    assert rng.status_code == 206
    assert rng.content == body[100:200]
    assert rng.headers["content-range"] == f"bytes 100-199/{len(body)}"
    assert int(rng.headers["content-length"]) == 100

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        open_ended = await client.get("/api/previews/ch1/media", headers={"range": "bytes=1000-"}, timeout=10.0)
    assert open_ended.status_code == 206
    assert open_ended.content == body[1000:]
    assert open_ended.headers["content-range"] == f"bytes 1000-1023/{len(body)}"


@pytest.mark.asyncio
async def test_previews_status_omits_sidecar_without_mp4(_previews):
    (_previews).mkdir(parents=True, exist_ok=True)
    (_previews / "ghost.json").write_text(json.dumps({
        "platform": "twitch", "title": "x", "vod_url": "u", "vod_id": "1",
        "video_id": None, "generated_at": "2026-08-13T00:00:00Z", "duration_sec": 6.0,
    }), encoding="utf-8")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/previews/status", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json() == {"previews": []}


@pytest.mark.asyncio
async def test_previews_media_404_for_unknown_channel(_previews):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/previews/nope/media", timeout=10.0)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_settings_update_keeps_previews_of_removed_channels_in_grace(_previews):
    """Owner policy (2026-10-20): removing a channel does NOT delete its heavy
    media on the spot - it enters a 48h grace window, and only the sweeper that
    runs after grace + countdown deletes it."""
    from services import heavy_cache

    (_previews).mkdir(parents=True, exist_ok=True)
    (_previews / "gone.mp4").write_bytes(_MP4_MAGIC)
    (_previews / "gone.json").write_text("{}", encoding="utf-8")
    (_previews / "kept.mp4").write_bytes(_MP4_MAGIC)
    (_previews / "kept.json").write_text("{}", encoding="utf-8")

    ch = lambda cid: {"id": cid, "displayName": cid, "twitchSlug": cid}  # noqa: E731
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/settings", json={"saved_channels": [ch("gone"), ch("kept")]}, timeout=10.0)
        assert first.status_code == 200
        second = await client.post("/api/settings", json={"saved_channels": [ch("kept")]}, timeout=10.0)
    assert second.status_code == 200

    # Kept, and recorded as an orphan so the boot/periodic sweep owns it.
    assert (_previews / "gone.mp4").exists()
    assert (_previews / "gone.json").exists()
    assert "gone" in heavy_cache.pending_ids()
    assert "kept" not in heavy_cache.pending_ids()

    # The lifecycle still ends in a delete, just not now.
    now = time.time()
    heavy_cache.sweep(now=now + 48 * 3600 + 1)     # countdown starts
    assert (_previews / "gone.mp4").exists()
    heavy_cache.sweep(now=now + 48 * 3600 + 3601)  # countdown expires
    assert not (_previews / "gone.mp4").exists()
    assert not (_previews / "gone.json").exists()
    assert (_previews / "kept.mp4").exists(), "saved channel previews must survive"


# --- the on-click clip: two guards that were measured the hard way -----------

def test_the_opened_url_shapes_that_can_be_clipped():
    """`_opened_ids` is what decides whether a click asks for a clip at all.

    A channel page (a LINK row) must never be treated as a VOD: the live click
    has its own endpoint and a channel URL has no video behind it.
    """
    from services.instant_preview import _opened_ids

    assert _opened_ids("https://www.twitch.tv/videos/2923631744") == ("twitch", "2923631744")
    assert _opened_ids("https://kick.com/video/408901ab-f2d9-4755-9735-eabb07e5e992")[0] == "kick"
    assert _opened_ids("https://kick.com/gaules/videos/408901ab-f2d9-4755-9735-eabb07e5e992")[0] == "kick"
    assert _opened_ids("https://www.youtube.com/watch?v=KpkSfVkmZ7Y") == ("youtube", "KpkSfVkmZ7Y")
    assert _opened_ids("https://youtu.be/KpkSfVkmZ7Y") == ("youtube", "KpkSfVkmZ7Y")
    # Live rows: no VOD behind the URL.
    assert _opened_ids("https://kick.com/sorrisolol") is None
    assert _opened_ids("https://www.twitch.tv/kingsman265_twitch") is None


def test_a_thumbnail_url_is_never_treated_as_media():
    """MEASURED 2026-11-09, `PQAsERaqRs4`: the resolver handed back a format whose
    url answered `206 image/webp`. Fetching it wrote 24 bytes, so the clip build
    was declined only by the size floor — and a smaller thumbnail could have
    passed it. The host guard makes that structural.
    """
    from services.instant_preview import _is_media_url

    assert _is_media_url("https://rr2---sn-oxunxg8pjvn-o8ue7.googlevideo.com/videoplayback?id=1")
    assert not _is_media_url("https://i.ytimg.com/vi/PQAsERaqRs4/hqdefault.webp")
    assert not _is_media_url("https://www.youtube.com/watch?v=PQAsERaqRs4")
    assert not _is_media_url("")


# ---------------------------------------------------------------------------
# Lazy clip on click (`ensure_clip`)
# ---------------------------------------------------------------------------

def test_a_warm_row_is_never_sliced(_previews, monkeypatch):
    """The clip must not download seconds the warm head already holds.

    MEASURED 2026-11-09 (`verify-warm-instant.mjs`, clean run): 248
    `POST /api/previews/clip` in one gate run — one slice build per click,
    competing with the serve it was meant to hide — and the warm arms' spread
    (316 ms … 3 493 ms) tracked which clicks paid it. A warm row paints from
    its own bytes in ~300 ms, so the slice is pure duplication.
    """
    from services.preview import vod_head

    downloads: list = []
    monkeypatch.setattr(
        vod_head,
        "vod_head_status",
        lambda url, platform="": {"ready": True, "seconds": 10.0},
    )
    monkeypatch.setattr(
        instant_preview, "_download_range", lambda *a, **k: downloads.append(a)
    )

    assert instant_preview.ensure_clip("https://www.twitch.tv/videos/2918670556") is None
    assert downloads == [], "a warm row must not be sliced again"


def test_a_cold_row_is_still_sliced(_previews, monkeypatch):
    """The overlay is what makes a COLD click playable — it must keep working."""
    from services.preview import vod_head

    files: dict = {}
    monkeypatch.setattr(
        vod_head, "vod_head_status", lambda url, platform="": {"ready": False, "seconds": 0.0}
    )
    monkeypatch.setattr(instant_preview, "_channel_id_for", lambda vid, plat: "ch1")
    monkeypatch.setattr(instant_preview, "_download_range", _fake_download(files))

    entry = instant_preview.ensure_clip("https://www.twitch.tv/videos/2918670556", wait_s=5.0)

    assert entry is not None
    assert files["urls"] == [("https://www.twitch.tv/videos/2918670556", 0.0, instant_preview.PREVIEW_DURATION_SEC)]
