"""Self-check for live-stream detection / DVR helpers.

Run from repo root with:
    python -m backend.tests.test_live_capture
or from the backend directory with:
    python -m tests.test_live_capture
"""
from services.live_capture import (
    _TWITCH_MASTER_CACHE,
    _emit_progress,
    _twitch_master_for_player_type,
    probe_twitch_live_master,
)
from routers import live


def test_progress_hook_shape() -> None:
    calls: list[dict] = []

    def _hook(d: dict) -> None:
        calls.append(d)

    _emit_progress(b"size=123kB time=00:01:23.45 bitrate=...", _hook)
    assert len(calls) == 1, "progress hook should be called once for a time= line"
    d = calls[0]
    assert d.get("status") == "downloading"
    assert d.get("percent") == 0
    assert d.get("speed") == "live 83.45s"
    assert d.get("eta_seconds") is None


def test_live_router_imports() -> None:
    # Smoke test that the router module loads without import errors.
    assert hasattr(live, "router")
    assert hasattr(live, "check_live_status")
    assert hasattr(live, "channel_live_status")


# ---------------------------------------------------------------------------
# vaft stream-rotation probe (no network — decision logic only)
# ---------------------------------------------------------------------------


def _fake_builder(login: str, player_type: str):
    return {"url": f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?pt={player_type}", "player_type": player_type}


def _install_probe_fakes(monkeypatch, has_ads):
    """Stub the three network touches of probe_twitch_live_master."""
    _TWITCH_MASTER_CACHE.clear()
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type", _fake_builder
    )
    monkeypatch.setattr(
        "services.live_capture._twitch_pick_media_variant", lambda u: u
    )
    monkeypatch.setattr(
        "services.live_capture._twitch_media_has_ads", has_ads
    )


def test_probe_picks_first_ad_free_player_type(monkeypatch) -> None:
    # vaft order: embed (dirty), popout (clean) -> popout wins, autoplay never probed.
    _install_probe_fakes(monkeypatch, lambda media_url: "popout" not in media_url)
    seen: list[str] = []
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type",
        lambda login, pt: (seen.append(pt), _fake_builder(login, pt))[1],
    )
    result = probe_twitch_live_master("SomeChannel")
    assert result is not None
    assert result["player_type"] == "popout"
    assert result["ad_free"] is True
    assert "pt=popout" in result["url"]
    assert seen == ["embed", "popout"], "probe should stop at the first clean type"


def test_probe_falls_back_to_embed_when_all_have_ads(monkeypatch) -> None:
    _install_probe_fakes(monkeypatch, lambda media_url: True)
    result = probe_twitch_live_master("monstercat")
    assert result is not None
    assert result["player_type"] == "embed"
    assert result["ad_free"] is False
    assert "pt=embed" in result["url"]


def test_probe_returns_none_when_every_player_type_fails(monkeypatch) -> None:
    _TWITCH_MASTER_CACHE.clear()
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type", lambda login, pt: None
    )
    assert probe_twitch_live_master("downed") is None


def test_probe_cache_serves_hits_without_network(monkeypatch) -> None:
    _install_probe_fakes(monkeypatch, lambda media_url: False)
    seen: list[str] = []
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type",
        lambda login, pt: (seen.append(pt), _fake_builder(login, pt))[1],
    )
    first = probe_twitch_live_master("cacheme")
    second = probe_twitch_live_master("cacheme")
    assert first == second
    assert seen == ["embed"], "cache hit must not rebuild/probe (3s live-poll loop)"


def test_probe_skip_cache_forces_refresh(monkeypatch) -> None:
    _install_probe_fakes(monkeypatch, lambda media_url: False)
    seen: list[str] = []
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type",
        lambda login, pt: (seen.append(pt), _fake_builder(login, pt))[1],
    )
    probe_twitch_live_master("fresh")
    probe_twitch_live_master("fresh", skip_cache=True)
    assert seen == ["embed", "embed"], "rotation must always mint a fresh token"


def test_probe_respects_custom_player_order(monkeypatch) -> None:
    _install_probe_fakes(monkeypatch, lambda media_url: False)
    seen: list[str] = []
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type",
        lambda login, pt: (seen.append(pt), _fake_builder(login, pt))[1],
    )
    probe_twitch_live_master("ord", player_types=("autoplay",), skip_cache=True)
    assert seen == ["autoplay"]


def test_probe_caches_only_when_not_skipped(monkeypatch) -> None:
    _install_probe_fakes(monkeypatch, lambda media_url: True)
    monkeypatch.setattr(
        "services.live_capture._twitch_master_for_player_type", _fake_builder
    )
    probe_twitch_live_master("cacher", skip_cache=True)
    assert "cacher" not in _TWITCH_MASTER_CACHE
    probe_twitch_live_master("cacher")
    assert "cacher" in _TWITCH_MASTER_CACHE


# ---------------------------------------------------------------------------
# POST /api/preview/live/rotate/{session_id} orchestration (no network)
# ---------------------------------------------------------------------------


def test_rotate_swaps_session_to_next_player_type(monkeypatch) -> None:
    from routers.preview import _rotate_live_twitch_session

    class FakeSession:
        platform = "Twitch"
        master_url = "https://usher.ttvnw.net/api/channel/hls/monstercat.m3u8?nauth=x"
        entry_url = master_url
        allowed_hosts = {"usher.ttvnw.net"}
        twitch_player_type = "embed"

    calls: list = []
    sess = FakeSession()

    def fake_get_session(sid):
        assert sid == "sid123"
        return sess

    def fake_probe(login, player_types=None, skip_cache=False):
        calls.append((login, tuple(player_types or ()), skip_cache))
        return {
            "url": f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?pt={player_types[0]}",
            "headers": {"Referer": "https://www.twitch.tv/"},
            "player_type": player_types[0],
            "ad_free": True,
        }

    monkeypatch.setattr("routers.preview.get_session", fake_get_session)
    monkeypatch.setattr("services.live_capture.probe_twitch_live_master", fake_probe)

    out = _rotate_live_twitch_session("sid123", None)
    assert out["ok"] is True
    assert out["player_type"] == "popout"  # next after embed (vaft order)
    assert out["ad_free"] is True
    assert out["master_url"] == "/api/preview/hls/sid123/master.m3u8"
    # Session swapped in place — the same proxied URL now serves the new master.
    assert sess.master_url == out["url"]
    assert sess.twitch_player_type == "popout"
    assert sess.allowed_hosts == {"usher.ttvnw.net"}
    # Rotation mints a fresh token (skip_cache) with the next type first.
    assert calls == [("monstercat", ("popout", "embed", "autoplay"), True)]


def test_rotate_rejects_non_twitch_or_non_usher_sessions(monkeypatch) -> None:
    from routers.preview import _rotate_live_twitch_session

    class FakeYouTube:
        platform = "YouTube"
        master_url = "https://example.com/x.m3u8"

    monkeypatch.setattr("routers.preview.get_session", lambda sid: FakeYouTube())
    try:
        _rotate_live_twitch_session("sid", None)
        raise AssertionError("expected ValueError for non-Twitch session")
    except ValueError:
        pass

    class FakeSynthetic:
        platform = "Twitch"
        master_url = "http://localhost:5173/live/master.m3u8"  # e2e synthetic

    monkeypatch.setattr("routers.preview.get_session", lambda sid: FakeSynthetic())
    try:
        _rotate_live_twitch_session("sid", None)
        raise AssertionError("expected ValueError for non-usher master")
    except ValueError:
        pass

    class FakeMissing:
        pass

    monkeypatch.setattr("routers.preview.get_session", lambda sid: None)
    try:
        _rotate_live_twitch_session("sid", None)
        raise AssertionError("expected ValueError for missing session")
    except ValueError:
        pass


def test_rotate_honors_explicit_player_type(monkeypatch) -> None:
    from routers.preview import _rotate_live_twitch_session

    class FakeSession:
        platform = "Twitch"
        master_url = "https://usher.ttvnw.net/api/channel/hls/xqc.m3u8?nauth=x"
        entry_url = master_url
        allowed_hosts = {"usher.ttvnw.net"}
        twitch_player_type = "popout"

    calls: list = []
    sess = FakeSession()
    monkeypatch.setattr("routers.preview.get_session", lambda sid: sess)

    def fake_probe(login, player_types=None, skip_cache=False):
        calls.append(tuple(player_types or ()))
        return {
            "url": f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?pt=a",
            "headers": {},
            "player_type": player_types[0],
            "ad_free": False,
        }

    monkeypatch.setattr("services.live_capture.probe_twitch_live_master", fake_probe)
    out = _rotate_live_twitch_session("sid", "autoplay")
    assert out["player_type"] == "autoplay"
    assert out["ad_free"] is False  # dirty masters still rotate — strip fallback
    assert sess.twitch_player_type == "autoplay"
    assert calls == [("autoplay", "embed", "popout")]


def test_youtube_live_info_returns_video_id(monkeypatch) -> None:
    """The videoId comes from the EXTRACT, never from the page scrape.

    Measured 2026-10-30: the /live page scrape matched a videoId from anywhere
    on the channel page — for @gaules it returned the channel's latest VOD
    (`thCz3sGHzHQ`) while the broadcast was `Pu7xsoh-K6k`, so every badge poll
    extracted a finished video and answered "Stream is not live" for a channel
    that was ON AIR. The scrape id is deliberately DIFFERENT here from the
    extract id: a regression that prefers it fails this test.
    """
    from contextlib import contextmanager

    from services.live_capture import youtube_live_info

    class FakeResp:
        content = b'"videoId": "AbCdEfGhIjK"'

    monkeypatch.setattr("services.live_capture.requests.get",
                        lambda *a, **k: FakeResp())

    class FakeYdl:
        def extract_info(self, url, download=False):
            assert "/live" in url, f"must extract the /live URL, got {url}"
            return {
                "id": "ExtractedLive",
                "title": "Test Live",
                "viewer_count": 42,
                "is_live": True,
                "live_status": "is_live",
                "http_headers": {"User-Agent": "x"},
                "formats": [
                    {"format_id": "93", "protocol": "m3u8_native", "height": 360,
                     "vcodec": "avc1.4D401E", "acodec": "mp4a.40.2", "tbr": 962.0,
                     "url": "https://cdn.example.com/93.m3u8"},
                    {"format_id": "301", "protocol": "m3u8_native", "height": 1080,
                     "vcodec": "avc1.64002A", "acodec": "mp4a.40.2", "tbr": 5552.0,
                     "url": "https://cdn.example.com/301.m3u8"},
                ],
            }

    @contextmanager
    def _fake_guard(opts):
        yield FakeYdl()

    monkeypatch.setattr("services.ytdlp_guard.guarded_youtube_dl", _fake_guard)
    out = youtube_live_info("@somechannel")
    assert out is not None
    assert out.get("videoId") == "ExtractedLive"
    # The preview opens on the small MUXED rung and carries no audio group
    # (a muxed playlist listed as audio would decode itself twice).
    assert out["preview_height"] == 360
    assert out["preview_url"] == "https://cdn.example.com/93.m3u8"
    assert not out.get("audio_url")
    # `url` stays the archive source and honours the ≤720p policy, so the
    # 1080p rung is not chosen here (only a ≤720p rung is) — but it is picked
    # by HEIGHT, never by list order.
    assert out["url"] == "https://cdn.example.com/93.m3u8"
    assert out["platform"] == "YouTube"


def test_probe_quick_skips_media_ad_loop(monkeypatch) -> None:
    """quick=True returns after embed GQL+usher build — no media fetches."""
    from services.live_capture import _TWITCH_MASTER_CACHE, probe_twitch_live_master

    _TWITCH_MASTER_CACHE.clear()
    seen: list[str] = []

    def fake_builder(login: str, pt: str):
        seen.append(pt)
        return {"url": f"https://usher.ttvnw.net/hls/{login}?pt={pt}", "player_type": pt}

    monkeypatch.setattr("services.live_capture._twitch_master_for_player_type", fake_builder)
    monkeypatch.setattr(
        "services.live_capture._twitch_pick_media_variant",
        lambda u: (_ for _ in ()).throw(AssertionError("quick must not fetch media")),
    )

    result = probe_twitch_live_master("fastchan", quick=True)
    assert result is not None
    assert result["player_type"] == "embed"
    assert seen == ["embed"]


def test_twitch_live_info_uses_gql_quick_path(monkeypatch) -> None:
    """twitch_live_info must not call yt-dlp on the hot path."""
    from services.live_capture import twitch_live_info

    monkeypatch.setattr(
        "services.twitch_gql_service.get_channel_stream_status_sync",
        lambda login: {
            "live": True,
            "started_at": "2026-08-20T00:00:00Z",
            "title": "Live Title",
            "viewers": 1234,
        },
    )
    monkeypatch.setattr(
        "services.live_capture.probe_twitch_live_master",
        lambda login, quick=False, **kw: {
            "url": f"https://usher.ttvnw.net/hls/{login}?pt=embed",
            "headers": {"Referer": "https://www.twitch.tv/"},
            "player_type": "embed",
            "ad_free": False,
        } if quick else None,
    )

    def fail_ytdlp(*a, **k):
        raise AssertionError("yt-dlp should not run on fast path")

    monkeypatch.setattr("services.live_capture._twitch_live_info_ytdlp_fallback", fail_ytdlp)

    out = twitch_live_info("SomeChannel")
    assert out is not None
    assert out["title"] == "Live Title"
    assert out["viewers"] == 1234
    assert "usher.ttvnw.net" in out["url"]


def test_twitch_live_info_offline_gql_blocks_quick_probe(monkeypatch) -> None:
    """Offline channels must not report live via the usher quick probe."""
    from services.live_capture import twitch_live_info

    monkeypatch.setattr(
        "services.twitch_gql_service.get_channel_stream_status_sync",
        lambda login: {"live": False, "started_at": None},
    )

    def fail_probe(*a, **k):
        raise AssertionError("quick probe must not run when GQL says offline")

    monkeypatch.setattr("services.live_capture.probe_twitch_live_master", fail_probe)
    assert twitch_live_info("offlinechan") is None


def test_twitch_live_info_gql_failure_falls_back_to_ytdlp(monkeypatch) -> None:
    """Transient GQL failure must not treat usher URL as live proof."""
    from services.live_capture import twitch_live_info

    monkeypatch.setattr(
        "services.twitch_gql_service.get_channel_stream_status_sync",
        lambda login: None,
    )
    monkeypatch.setattr(
        "services.live_capture.probe_twitch_live_master",
        lambda login, quick=False, **kw: {
            "url": f"https://usher.ttvnw.net/hls/{login}?pt=embed",
            "headers": {},
            "player_type": "embed",
            "ad_free": False,
        },
    )
    monkeypatch.setattr(
        "services.live_capture._twitch_live_info_ytdlp_fallback",
        lambda login: None,
    )
    assert twitch_live_info("maybeoffline") is None


def test_youtube_live_info_innertube_vod_not_live(monkeypatch) -> None:
    """Innertube VOD metadata on the /live page must not paint the LIVE badge."""
    from services.live_capture import youtube_live_info

    class FakeResp:
        content = b'"videoId": "AbCdEfGhIjK"'

    monkeypatch.setattr("services.live_capture.requests.get", lambda *a, **k: FakeResp())
    monkeypatch.setattr(
        "services.youtube_innertube.innertube_extract_info",
        lambda url, timeout=None: {
            "title": "Old Broadcast",
            "is_live": False,
            "live_status": None,
            "formats": [{"protocol": "m3u8", "height": 720, "url": "https://cdn.example.com/vod.m3u8"}],
        },
    )

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def extract_info(self, url, download=False):
            return {"is_live": False}

    monkeypatch.setattr("yt_dlp.YoutubeDL", _FakeYDL)
    out = youtube_live_info("@offlinechannel")
    assert out == {"reason": "Stream is not live"}


if __name__ == "__main__":
    test_progress_hook_shape()
    test_live_router_imports()
    print("live_capture self-check OK")


def test_a_failed_probe_may_not_be_answered_by_the_upcoming_latch(monkeypatch):
    """R15's in-app divergence: a live channel answered `is_live:false`.

    The yt-dlp backoff latch is evidence that yt-dlp said LIVE_UPCOMING before.
    When InnerTube fails to answer, that latch used to be consumed as a verdict
    ("Live has not started yet" with `not_started: True`), which hides a tile for
    a channel that is ON AIR. A failed probe must answer "unknown" and be retried.
    """
    from services import live_capture as L

    monkeypatch.setattr(L, "_yt_live_last_vid", lambda key: "VID_LATCHED")
    monkeypatch.setattr(L, "_yt_live_probe", lambda vid: {"__probe_failed": True})
    monkeypatch.setattr(
        L.live_upcoming_backoff, "is_backing_off", lambda vid: True
    )
    monkeypatch.setattr(
        L, "_yt_live_memo_get", lambda key: None
    )

    payload = L.youtube_live_info("somechannel")

    assert payload is not None
    assert not payload.get("not_started"), "a failed probe claimed the channel is not live"
    assert payload.get("probe_failed") is True
    assert L._yt_live_memo_ttl(payload) == 0.0, "an unknown answer must not be memoised"


def test_a_probe_that_answers_not_live_still_honours_the_latch(monkeypatch):
    """The latch keeps its purpose: no repeat yt-dlp egress on an upcoming live."""
    from services import live_capture as L

    monkeypatch.setattr(L, "_yt_live_last_vid", lambda key: "VID_LATCHED")
    monkeypatch.setattr(L, "_yt_live_probe", lambda vid: {"is_live": False})
    monkeypatch.setattr(L.live_upcoming_backoff, "is_backing_off", lambda vid: True)
    monkeypatch.setattr(L.live_upcoming_backoff, "retry_in", lambda vid: 60.0)
    monkeypatch.setattr(L.live_upcoming_backoff, "is_exhausted", lambda vid: False)
    monkeypatch.setattr(L.live_upcoming_backoff, "attempts", lambda vid: 1)
    monkeypatch.setattr(L, "_yt_live_memo_get", lambda key: None)

    payload = L.youtube_live_info("somechannel")

    assert payload.get("not_started") is True
