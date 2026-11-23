"""Self-check for live-player DVR (REPLAY) + ongoing-VOD helpers.

Run from repo root with:
    python -m backend.tests.test_live_replay
or from the backend directory with:
    python -m tests.test_live_replay

Covers: media-playlist totalduration probing, the growing-VOD crop clamp,
the low_latency master downgrade, the replay ENDLIST snapshot resource, the
per-session playlist TTL, and the previous-broadcast replay guard (a live
channel must never replay an older VOD). Network is stubbed — no upstream
calls.
"""
import time
from pathlib import Path

import pytest

from services import preview
from services.preview import session as session_mod
from services.preview.hls import proxy_playlist
from services.preview.proxy import REPLAY_PLAYLIST_RESOURCE, StalePreviewUrls
from services.preview.session import (
    _apply_growing_vod_duration,
    _manager,
    _playlist_cache,
    _playlist_total_duration,
    _strip_low_latency_param,
    _twitch_login_from_master,
    _kick_slug_from_master,
    open_replay_hls_proxy,
)

LIVE_PLAYLIST = b"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:6
#EXT-X-PART-INF:PART-TARGET=1.0
#EXTINF:6.000,
http://cdn.example.com/seg-1.ts
#EXTINF:6.000,
http://cdn.example.com/seg-2.ts
"""

ARCHIVE_GROWING = b"""#EXTM3U
#EXT-X-TARGETDURATION:6
#EXTINF:6.000,
http://cdn.example.com/arch-1.ts
#EXTINF:6.000,
http://cdn.example.com/arch-2.ts
#EXTINF:6.000,
http://cdn.example.com/arch-3.ts
"""


def _mk_session(sid: str, **over) -> session_mod.PreviewSession:
    kwargs = dict(
        session_id=sid,
        vod_url="http://cdn.example.com/live.m3u8",
        master_url="http://cdn.example.com/live.m3u8",
        entry_url="http://cdn.example.com/media.m3u8",
        platform="Twitch",
        http_headers={},
        allowed_hosts={"cdn.example.com"},
        cache_dir=Path("/tmp/preview-test-" + sid),
        kind="hls",
        crop_start=0.0,
        crop_end=3600.0,
    )
    kwargs.update(over)
    return session_mod.PreviewSession(**kwargs)


import services.preview.hls as hls_mod

_REAL_HTTP_GET_BYTES = hls_mod._http_get_bytes


@pytest.fixture(autouse=True)
def _restore_http_get_bytes():
    yield
    hls_mod._http_get_bytes = _REAL_HTTP_GET_BYTES


def _stub_http_get_bytes(fixture: bytes):
    def _fake(session, url, range_header=None, **_kw):
        return fixture, "application/vnd.apple.mpegurl", {}, 200

    hls_mod._http_get_bytes = _fake


def test_playlist_total_duration() -> None:
    assert _playlist_total_duration(LIVE_PLAYLIST.decode()) == 12.0
    assert _playlist_total_duration("#EXTM3U\n#EXT-X-ENDLIST\n") == 0.0
    assert _playlist_total_duration("garbage") == 0.0


def test_strip_low_latency_param() -> None:
    url = (
        "https://usher.ttvnw.net/api/channel/hls/monstercat.m3u8?"
        "allow_source=true&low_latency=true&p=42&nauth=x&nauthsig=y"
    )
    out = _strip_low_latency_param(url)
    assert out is not None and "low_latency" not in out
    assert "nauth=x" in out and "nauthsig=y" in out and "p=42" in out
    assert "allow_source=true" in out


def test_slug_extraction() -> None:
    assert _twitch_login_from_master(
        "https://usher.ttvnw.net/api/channel/hls/monstercat.m3u8?p=1"
    ) == "monstercat"
    assert _twitch_login_from_master("https://x/y.m3u8") is None
    assert _kick_slug_from_master("https://kick.com/hls/foo/index.m3u8") == "foo"
    assert _kick_slug_from_master("https://playback.live-video.net/x/y.m3u8") is None


def test_apply_growing_vod_duration() -> None:
    _stub_http_get_bytes(ARCHIVE_GROWING)
    sess = _mk_session("g1", crop_end=3600.0, vod_duration=0.0)
    _apply_growing_vod_duration(sess)
    assert sess.growing_vod is True
    assert sess.vod_duration == 18.0
    # 3600 placeholder crop_end replaced with the probed length
    assert sess.crop_end == 18.0

    # Completed VOD (ENDLIST present): duration still probed, flag False.
    _stub_http_get_bytes(ARCHIVE_GROWING + b"#EXT-X-ENDLIST\n")
    sess2 = _mk_session("g2", crop_end=3600.0)
    _apply_growing_vod_duration(sess2)
    assert sess2.growing_vod is False
    assert sess2.vod_duration == 18.0

    # Real client crop_end (< 3600) is preserved.
    _stub_http_get_bytes(ARCHIVE_GROWING)
    sess3 = _mk_session("g3", crop_end=750.0)
    _apply_growing_vod_duration(sess3)
    assert sess3.vod_duration == 18.0
    assert sess3.crop_end == 750.0

    # YouTube sessions are never probed (their metadata path is authoritative).
    _stub_http_get_bytes(ARCHIVE_GROWING)
    sess4 = _mk_session("g4", platform="YouTube")
    _apply_growing_vod_duration(sess4)
    assert sess4.growing_vod is False and sess4.vod_duration == 0.0


def test_replay_snapshot_endpoint() -> None:
    _stub_http_get_bytes(ARCHIVE_GROWING)
    sess = _mk_session("r1", archive_entry_url="http://cdn.example.com/arch-media.m3u8")
    sess.resource_map[REPLAY_PLAYLIST_RESOURCE] = "replay-hls:playlist"
    _manager._sessions["r1"] = sess
    try:
        gen, ctype, _hdrs, status, _cleanup = open_replay_hls_proxy("r1", REPLAY_PLAYLIST_RESOURCE)
        body = b"".join(gen())
        assert status == 200 and ctype == "application/vnd.apple.mpegurl"
        assert body.rstrip().endswith(b"#EXT-X-ENDLIST")
        # segment URIs rewritten through the session proxy (never upstream CDN)
        assert b"cdn.example.com/arch" not in body
        assert b"/api/preview/hls/r1/resource?id=" in body
        assert b"#EXTINF:6.000" in body
        assert sess.archive_duration == 18.0
        # re-snapshot picks up growth (4th segment added upstream)
        _stub_http_get_bytes(ARCHIVE_GROWING + b"#EXTINF:6.000,\nhttp://cdn.example.com/arch-4.ts\n")
        gen2, _c2, _h2, _s2, _cl2 = open_replay_hls_proxy("r1", REPLAY_PLAYLIST_RESOURCE)
        body2 = b"".join(gen2())
        assert body2.count(b"#EXTINF") == 4
        assert sess.archive_duration == 24.0
    finally:
        _manager._sessions.pop("r1", None)


def test_per_session_playlist_ttl() -> None:
    import services.preview.hls as hls_mod

    calls: list[str] = []

    def _fake_fetch(session, upstream_url):
        calls.append(upstream_url)
        return b"#EXTM3U\n#EXTINF:6.0,\nhttp://cdn.example.com/s.ts\n", 200

    real_fetch = hls_mod._fetch_and_rewrite_playlist_streaming
    hls_mod._fetch_and_rewrite_playlist_streaming = _fake_fetch
    try:
        # Live session: media playlist cache (1s old) is STALE at ttl 0.5s.
        live = _mk_session("t1", playlist_ttl_sec=0.5)
        cache = _playlist_cache(live)
        cache["http://cdn.example.com/media.m3u8"] = (b"#EXTM3U\n", time.time() - 1.0)
        _manager._sessions["t1"] = live
        proxy_playlist("t1", "http://cdn.example.com/media.m3u8")
        assert calls == ["http://cdn.example.com/media.m3u8"], "0.5s TTL must refetch a 1s-old media playlist"

        # Live session master keeps the longer default TTL (2s) — cache HIT.
        calls.clear()
        cache["http://cdn.example.com/live.m3u8"] = (b"#EXTM3U\n", time.time() - 1.0)
        proxy_playlist("t1", "http://cdn.example.com/live.m3u8")
        assert calls == [], "master must keep the default 2s TTL"

        # VOD session (no override): media playlist uses default TTL — cache HIT.
        calls.clear()
        vod = _mk_session("t2")
        vcache = _playlist_cache(vod)
        vcache["http://cdn.example.com/media.m3u8"] = (b"#EXTM3U\n", time.time() - 1.0)
        _manager._sessions["t2"] = vod
        proxy_playlist("t2", "http://cdn.example.com/media.m3u8")
        assert calls == [], "VOD sessions keep the default 2s TTL"
    finally:
        hls_mod._fetch_and_rewrite_playlist_streaming = real_fetch
        _manager._sessions.pop("t1", None)
        _manager._sessions.pop("t2", None)


def test_live_session_archive_fields() -> None:
    # create_live_session wires is_live/playlist_ttl/archive resource map.
    import services.preview.hls as hls_mod

    MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\nhttp://cdn.example.com/media.m3u8\n"

    def _fake_fetch(session, upstream_url):
        if upstream_url.endswith("master.m3u8"):
            return MASTER, 200
        return LIVE_PLAYLIST, 200

    def _fake_bytes(session, url, range_header=None, **_kw):
        if url.endswith("master.m3u8"):
            return MASTER, "application/vnd.apple.mpegurl", {}, 200
        return LIVE_PLAYLIST, "application/vnd.apple.mpegurl", {}, 200

    import services.twitch_gql_service as gql_mod

    real_gql = gql_mod.get_vod_playback_sync
    gql_mod.get_vod_playback_sync = lambda vod, **_kw: (
        "http://cdn.example.com/archive-master.m3u8",
        {"Referer": "https://www.twitch.tv/"},
        [],
    )
    real_fetch = hls_mod._fetch_and_rewrite_playlist_streaming
    real_bytes = hls_mod._http_get_bytes
    hls_mod._fetch_and_rewrite_playlist_streaming = _fake_fetch
    hls_mod._http_get_bytes = _fake_bytes
    try:
        sess = preview.create_live_session(
            "http://cdn.example.com/master.m3u8",
            {},
            "Twitch",
            vod_url="",
        )
        assert sess.is_live is True
        # The live rung TTL is the constant, not a literal: it moved 0.5 → 2.0 s
        # because the create-time warm and the click are 0.6-1.2 s apart, so a
        # 0.5 s entry was ALWAYS expired by the time the player asked and the
        # warm could never be reused (measured 2026-10-27, runs/TC-20261027-preview-3s.md).
        from services.preview.session import LIVE_MEDIA_PLAYLIST_TTL_SEC

        assert sess.playlist_ttl_sec == LIVE_MEDIA_PLAYLIST_TTL_SEC
        # create_live_session returns immediately with the master URL; bg prewarm
        # resolves the media variant off the POST critical path. What the POST
        # itself sets is the master — `entry_url` is written by the bg thread, so
        # asserting it here only ever tested whether the bg path was slow enough
        # to lose a race (it no longer is: the master is fetched once, by the
        # resolve, instead of twice).
        assert sess.master_url == "http://cdn.example.com/master.m3u8"
        assert sess.entry_url in (
            "http://cdn.example.com/master.m3u8",
            "http://cdn.example.com/media.m3u8",
        )
        deadline = time.monotonic() + 2.0
        while (
            sess.entry_url == "http://cdn.example.com/master.m3u8"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert sess.entry_url == "http://cdn.example.com/media.m3u8"
        # archive resolve is lazy (off the playback critical path)
        assert sess.archive_url is None and sess.archive_entry_url is None
        assert REPLAY_PLAYLIST_RESOURCE not in sess.resource_map

        sess2 = preview.create_live_session(
            "http://cdn.example.com/master2.m3u8",
            {},
            "Twitch",
            vod_url="https://www.twitch.tv/videos/123456789",
        )
        # deferred: no archive until the first replay request resolves it
        assert sess2.archive_url is None and sess2.archive_entry_url is None
        assert preview._manager._ensure_live_archive(sess2) is True
        assert sess2.archive_url == "http://cdn.example.com/archive-master.m3u8"
        assert sess2.archive_entry_url == "http://cdn.example.com/media.m3u8"
        assert sess2.resource_map.get(REPLAY_PLAYLIST_RESOURCE) == "replay-hls:playlist"
        # idempotent; resolve_upstream triggers the same lazy path
        assert preview._manager._ensure_live_archive(sess2) is True
        assert (
            preview.resolve_upstream(sess2.session_id, REPLAY_PLAYLIST_RESOURCE)
            == "replay-hls:playlist"
        )
        # no archive → replay resource 404s (frontend rail stays off)
        with pytest.raises(ValueError):
            preview.resolve_upstream(sess.session_id, REPLAY_PLAYLIST_RESOURCE)
    finally:
        gql_mod.get_vod_playback_sync = real_gql
        hls_mod._fetch_and_rewrite_playlist_streaming = real_fetch
        hls_mod._http_get_bytes = real_bytes


def test_iter_upstream_bounded_stall_aborts() -> None:
    # Fix C wall-clock watchdog: a 0 B/s upstream read aborts after the
    # deadline instead of hanging the worker for libcurl's 3600s low-speed
    # window; a slow-but-flowing transfer completes (idle reset semantics).
    from services.preview.hls import _iter_upstream_bounded

    class StalledResp:
        closed = False

        def iter_content(self, chunk_size=None):
            time.sleep(10)  # simulate a blocked CDN read (never yields)
            yield b""

        def close(self):
            self.closed = True

    t0 = time.monotonic()
    stalled = StalledResp()
    try:
        list(_iter_upstream_bounded(stalled, 0.5, "stalled.example"))
        raise AssertionError("stall must raise RuntimeError, not complete")
    except RuntimeError as exc:
        assert "stalled" in str(exc)
    assert time.monotonic() - t0 < 5, "deadline must be wall-clock, not the low-speed window"

    class FlowingResp:
        def iter_content(self, chunk_size=None):
            for _i in range(3):
                time.sleep(0.1)  # data keeps flowing — must NOT be cut off
                yield b"x" * 1024

        def close(self):
            pass

    got = b"".join(_iter_upstream_bounded(FlowingResp(), 1.0, "flowing.example"))
    assert got == b"x" * (3 * 1024), "flowing transfer completes under the idle watchdog"


def test_replay_snapshot_reresolves_stale_archive() -> None:
    # Fix E: open_replay_hls_proxy self-heals a StalePreviewUrls (expired usher
    # token -> 409) on the archive media playlist: re-resolve the DVR archive
    # ONCE and retry the snapshot fetch transparently (frontend sees a 200).
    import services.preview.hls as hls_mod

    sess = _mk_session("r3")
    sess.archive_url = "http://cdn.example.com/archive-master.m3u8"
    sess.archive_entry_url = "http://cdn.example.com/archive-media.m3u8"
    sess.resource_map[REPLAY_PLAYLIST_RESOURCE] = "replay-hls:playlist"
    _manager._sessions["r3"] = sess

    calls = {"fetch": 0}

    def _fake_bytes(session, url, range_header=None, **_kw):
        calls["fetch"] += 1
        if calls["fetch"] == 1:
            raise StalePreviewUrls(f"upstream HTTP 410 for {url[:80]}")
        return ARCHIVE_GROWING, "application/vnd.apple.mpegurl", {}, 200

    def _fake_ensure(session):
        # mirrors _ensure_live_archive's success path on re-resolve
        session.archive_url = "http://cdn.example.com/archive-master2.m3u8"
        session.archive_entry_url = "http://cdn.example.com/archive-media2.m3u8"
        session.resource_map[REPLAY_PLAYLIST_RESOURCE] = "replay-hls:playlist"
        return True

    real_bytes = hls_mod._http_get_bytes
    real_ensure = _manager._ensure_live_archive
    hls_mod._http_get_bytes = _fake_bytes
    _manager._ensure_live_archive = _fake_ensure
    try:
        gen, ctype, _hdrs, status, _cleanup = open_replay_hls_proxy(
            "r3", REPLAY_PLAYLIST_RESOURCE
        )
        body = b"".join(gen())
        assert status == 200 and ctype == "application/vnd.apple.mpegurl"
        assert b"#EXTINF:6.000" in body
        assert body.rstrip().endswith(b"#EXT-X-ENDLIST")
        assert calls["fetch"] == 2, "exactly one re-resolve + retry"
        assert sess.archive_entry_url == "http://cdn.example.com/archive-media2.m3u8"
    finally:
        _manager._sessions.pop("r3", None)
        hls_mod._http_get_bytes = real_bytes
        _manager._ensure_live_archive = real_ensure


def test_create_live_session_dedup_reuses_active_session() -> None:
    # create_live_session dedup: an ACTIVE session for the same platform+master
    # URL is reused; closed sessions and different platforms create fresh.
    import services.preview.hls as hls_mod

    MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\nhttp://cdn.example.com/media.m3u8\n"

    def _fake_fetch(session, upstream_url):
        return MASTER, 200

    def _fake_bytes(session, url, range_header=None, **_kw):
        return MASTER, "application/vnd.apple.mpegurl", {}, 200

    real_fetch = hls_mod._fetch_and_rewrite_playlist_streaming
    real_bytes = hls_mod._http_get_bytes
    hls_mod._fetch_and_rewrite_playlist_streaming = _fake_fetch
    hls_mod._http_get_bytes = _fake_bytes
    try:
        s1 = preview.create_live_session(
            "http://cdn.example.com/dedup-master.m3u8", {}, "Twitch"
        )
        s2 = preview.create_live_session(
            "http://cdn.example.com/dedup-master.m3u8", {}, "Twitch"
        )
        assert s2 is s1, "active live session for the same platform+master URL is reused"
        # Closed (DELETE called) sessions are NOT reused — fresh session created.
        _manager.delete_session(s1.session_id)
        s3 = preview.create_live_session(
            "http://cdn.example.com/dedup-master.m3u8", {}, "Twitch"
        )
        assert s3 is not s1
        # Different platform for the same URL is a different stream.
        s4 = preview.create_live_session(
            "http://cdn.example.com/dedup-master.m3u8", {}, "youtube"
        )
        assert s4 is not s3
        _manager.delete_session(s3.session_id)
        _manager.delete_session(s4.session_id)
    finally:
        hls_mod._fetch_and_rewrite_playlist_streaming = real_fetch
        hls_mod._http_get_bytes = real_bytes


def test_dedup_hit_adopts_the_archive_hint() -> None:
    """A pre-warmed session must inherit the popup's DVR hint.

    MEASURED 2026-11-19 on this box: the live strip's hover pre-warm posts
    `POST /api/preview/live` WITHOUT `vod_url`, so the session is created with
    no archive candidate. The popup's own create sends the channel slug and
    then DEDUPES onto that pre-warmed session. Kick serves live video from
    `playback.live-video.net`, so `master_url` carries no slug —
    `_resolve_live_archive` had nothing to resolve, and the rail's
    `replay-playlist` answered 404 for the whole life of the session
    (`archive_duration: 0.0`, sid 4160bb8d / fde41c75). Before the fix a
    warm-then-popup sequence reproduced the 404 even though a cold create with
    the same hint answered 200 with an `#EXTM3U` body.
    """
    import services.preview.hls as hls_mod

    MASTER = (
        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
        b"http://cdn.example.com/media.m3u8\n"
    )

    real_fetch = hls_mod._fetch_and_rewrite_playlist_streaming
    real_bytes = hls_mod._http_get_bytes
    hls_mod._fetch_and_rewrite_playlist_streaming = lambda s, u: (MASTER, 200)
    hls_mod._http_get_bytes = lambda s, u, range_header=None, **k: (
        MASTER, "application/vnd.apple.mpegurl", {}, 200
    )
    try:
        warm = preview.create_live_session(
            "http://cdn.example.com/hint-master.m3u8", {}, "kick"
        )
        assert not getattr(warm, "archive_candidate_url", None), (
            "the pre-warm carries no hint - that is the condition under test"
        )

        popup = preview.create_live_session(
            "http://cdn.example.com/hint-master.m3u8", {}, "kick", "somechannel",
        )
        assert popup is warm, "the popup's create must reuse the pre-warmed session"
        assert popup.archive_candidate_url == "somechannel", (
            "the dedupe hit dropped the only thing that can name the Kick DVR: "
            "the master URL has no slug"
        )
        # An already-present hint is never overwritten by a later caller.
        again = preview.create_live_session(
            "http://cdn.example.com/hint-master.m3u8", {}, "kick", "otherchannel",
        )
        assert again is warm
        assert warm.archive_candidate_url == "somechannel"
    finally:
        hls_mod._fetch_and_rewrite_playlist_streaming = real_fetch
        hls_mod._http_get_bytes = real_bytes
        for s in list(_manager._sessions.values()):
            if "hint-master" in (s.master_url or ""):
                _manager.delete_session(s.session_id)


def test_twitch_archive_info_refuses_previous_vod_while_live() -> None:
    # Replay guard: a LIVE channel's newest listed VOD is a previous
    # broadcast (its current VOD is unpublished until the stream ends) —
    # twitch_archive_info must return None so the frontend rail stays off.
    import services.twitch_gql_service as gql_mod
    from services.live_capture import twitch_archive_info

    real_status = gql_mod.get_channel_stream_status_sync
    real_videos = gql_mod.list_channel_videos_sync
    real_playback = gql_mod.get_vod_playback_sync
    gql_mod.get_channel_stream_status_sync = lambda login: {
        "live": True,
        "started_at": "2026-08-13T10:00:00Z",
    }
    gql_mod.list_channel_videos_sync = lambda login, limit=100, **kw: [
        {
            "id": "111",
            "platform": "Twitch",
            "title": "Yesterday's broadcast",
            "created_at": "2026-08-12T09:00:00Z",
        }
    ]
    playback_calls: list = []
    gql_mod.get_vod_playback_sync = lambda url_or_id, **_kw: playback_calls.append(url_or_id) or (
        "http://cdn.example.com/old-master.m3u8", {}, []
    )
    try:
        assert twitch_archive_info("monstercat") is None
        assert playback_calls == [], "previous broadcast must never reach playback resolution"
    finally:
        gql_mod.get_channel_stream_status_sync = real_status
        gql_mod.list_channel_videos_sync = real_videos
        gql_mod.get_vod_playback_sync = real_playback


def test_twitch_archive_info_allows_just_ended_broadcast_offline() -> None:
    # Stream offline -> the newest VOD IS the just-ended broadcast -> replay ok.
    import services.twitch_gql_service as gql_mod
    from services.live_capture import twitch_archive_info

    real_status = gql_mod.get_channel_stream_status_sync
    real_videos = gql_mod.list_channel_videos_sync
    real_playback = gql_mod.get_vod_playback_sync
    gql_mod.get_channel_stream_status_sync = lambda login: {"live": False, "started_at": None}
    gql_mod.list_channel_videos_sync = lambda login, limit=100, **kw: [
        {
            "id": "222",
            "platform": "Twitch",
            "title": "Just-ended broadcast",
            "created_at": "2026-08-13T10:00:00Z",
        }
    ]
    gql_mod.get_vod_playback_sync = lambda url_or_id, **_kw: (
        "http://cdn.example.com/new-master.m3u8", {"Referer": "https://www.twitch.tv/"}, []
    )
    try:
        info = twitch_archive_info("monstercat")
        assert info is not None
        assert info["vod_id"] == "222"
        assert info["url"] == "http://cdn.example.com/new-master.m3u8"
        assert info["platform"] == "Twitch"
    finally:
        gql_mod.get_channel_stream_status_sync = real_status
        gql_mod.list_channel_videos_sync = real_videos
        gql_mod.get_vod_playback_sync = real_playback


def test_twitch_archive_info_status_failure_keeps_old_behavior() -> None:
    # Transient GQL failure on the stream-status query (None) -> replay must
    # still resolve exactly as before the guard existed.
    import services.twitch_gql_service as gql_mod
    from services.live_capture import twitch_archive_info

    real_status = gql_mod.get_channel_stream_status_sync
    real_videos = gql_mod.list_channel_videos_sync
    real_playback = gql_mod.get_vod_playback_sync
    gql_mod.get_channel_stream_status_sync = lambda login: None  # query failed
    gql_mod.list_channel_videos_sync = lambda login, limit=100, **kw: [
        {
            "id": "333",
            "platform": "Twitch",
            "title": "Latest VOD",
            "created_at": "2026-08-12T09:00:00Z",
        }
    ]
    gql_mod.get_vod_playback_sync = lambda url_or_id, **_kw: (
        "http://cdn.example.com/old-master.m3u8", {}, []
    )
    try:
        info = twitch_archive_info("monstercat")
        assert info is not None and info["vod_id"] == "333"
    finally:
        gql_mod.get_channel_stream_status_sync = real_status
        gql_mod.list_channel_videos_sync = real_videos
        gql_mod.get_vod_playback_sync = real_playback


def test_resolve_live_archive_vod_url_refuses_previous_broadcast() -> None:
    # Replay guard on the frontend-passed vod_url: live channel + VOD created
    # a day before the stream start -> no archive (rail off), and playback
    # resolution is never attempted for the stale VOD.
    import services.twitch_gql_service as gql_mod

    sess = _mk_session(
        "lv1",
        master_url="https://usher.ttvnw.net/api/channel/hls/monstercat.m3u8",
    )
    sess.archive_candidate_url = "https://www.twitch.tv/videos/444"
    _manager._sessions["lv1"] = sess
    real_status = gql_mod.get_channel_stream_status_sync
    real_created = gql_mod.twitch_video_created_at
    real_playback = gql_mod.get_vod_playback_sync
    playback_calls: list = []
    gql_mod.get_channel_stream_status_sync = lambda login: {
        "live": True,
        "started_at": "2026-08-13T10:00:00Z",
    }
    gql_mod.twitch_video_created_at = lambda url_or_id: "2026-08-12T09:00:00Z"
    gql_mod.get_vod_playback_sync = lambda url_or_id, **_kw: playback_calls.append(url_or_id) or (
        "http://cdn.example.com/old-master.m3u8", {}, []
    )
    try:
        assert _manager._resolve_live_archive(sess, sess.archive_candidate_url) is None
        assert playback_calls == [], "previous broadcast must never reach playback resolution"
        # The lazy entry point surfaces the same refusal (archive stays off).
        assert _manager._ensure_live_archive(sess) is False
        assert sess.archive_url is None and sess.archive_entry_url is None
    finally:
        _manager._sessions.pop("lv1", None)
        gql_mod.get_channel_stream_status_sync = real_status
        gql_mod.twitch_video_created_at = real_created
        gql_mod.get_vod_playback_sync = real_playback


def test_resolve_live_archive_vod_url_allows_offline_stream() -> None:
    # vod_url path, stream offline -> the listed VOD is the just-ended
    # broadcast -> replay resolves through the normal playback flow.
    import services.twitch_gql_service as gql_mod

    _stub_http_get_bytes(ARCHIVE_GROWING)
    sess = _mk_session(
        "lv2",
        master_url="https://usher.ttvnw.net/api/channel/hls/monstercat.m3u8",
    )
    sess.archive_candidate_url = "https://www.twitch.tv/videos/555"
    _manager._sessions["lv2"] = sess
    real_status = gql_mod.get_channel_stream_status_sync
    real_created = gql_mod.twitch_video_created_at
    real_playback = gql_mod.get_vod_playback_sync
    gql_mod.get_channel_stream_status_sync = lambda login: {"live": False, "started_at": None}
    gql_mod.twitch_video_created_at = lambda url_or_id: "2026-08-13T10:00:00Z"
    gql_mod.get_vod_playback_sync = lambda url_or_id, **_kw: (
        "http://cdn.example.com/new-master.m3u8", {}, []
    )
    try:
        archive = _manager._resolve_live_archive(sess, sess.archive_candidate_url)
        assert archive is not None
        master, _media = archive
        assert master == "http://cdn.example.com/new-master.m3u8"
    finally:
        _manager._sessions.pop("lv2", None)
        gql_mod.get_channel_stream_status_sync = real_status
        gql_mod.twitch_video_created_at = real_created
        gql_mod.get_vod_playback_sync = real_playback


if __name__ == "__main__":
    test_playlist_total_duration()
    test_strip_low_latency_param()
    test_slug_extraction()
    test_apply_growing_vod_duration()
    test_replay_snapshot_endpoint()
    test_per_session_playlist_ttl()
    test_live_session_archive_fields()
    test_iter_upstream_bounded_stall_aborts()
    test_replay_snapshot_reresolves_stale_archive()
    test_create_live_session_dedup_reuses_active_session()
    test_twitch_archive_info_refuses_previous_vod_while_live()
    test_twitch_archive_info_allows_just_ended_broadcast_offline()
    test_twitch_archive_info_status_failure_keeps_old_behavior()
    test_resolve_live_archive_vod_url_refuses_previous_broadcast()
    test_resolve_live_archive_vod_url_allows_offline_stream()
    print("test_live_replay self-check OK")


def test_a_kick_cdn_master_still_finds_its_channel_through_the_page_urls():
    """THE BUG (2026-11-15): the Kick DVR rail could never open.

    Kick live video is served from `playback.live-video.net`, so the session's
    `master_url` is a CDN URL that contains no `kick.com/`. The archive branch
    called `_kick_slug_from_master(session.master_url)`, got None, and returned
    without ever asking `kick_archive_info` — while
    `kick_archive_info("xqc")` resolved a real master standalone. So the slug
    has to come from a page URL, which the session already holds.

    Measured: master slug None; `_kick_slug_from_master("https://kick.com/xqc")`
    -> 'xqc'; `kick_archive_info("xqc")` -> a real `stream.kick.com` master with
    a vod_id.
    """
    from services.preview.session import _kick_slug_from_master

    cdn_master = (
        "https://fa723fc1b171.us-west-2.playback.live-video.net/api/video/v1/"
        "us-west-2.196233775518.channel.DsuAwCgUc9Bh.m3u8?token=eyJ0eXA"
    )
    assert _kick_slug_from_master(cdn_master) is None, "premise: a CDN master has no slug"

    # The session's own page URLs DO carry it — this is the fallback.
    assert _kick_slug_from_master("https://kick.com/xqc") == "xqc"
    assert _kick_slug_from_master(
        "https://kick.com/xqc/videos/ad189d58-1234-5678-9abc-def012345678"
    ) == "xqc"


def test_concurrent_snapshots_share_one_upstream_fetch() -> None:
    """The rail warm and the seek ask together; ONE upstream fetch must serve both.

    MEASURED 2026-11-15: a Twitch live DVR seek cost 3 429 ms against a 3 000 ms
    budget and its phase trace put 994 ms in this fetch alone, because the same
    archive playlist was fetched twice inside one gesture.

    This is COALESCING and the negative arm is the other test: a SEQUENTIAL
    second request must still re-fetch and see growth, so this must never become
    a time-keyed cache.
    """
    import threading as _threading
    import time as _time

    calls = {"n": 0}
    release = _threading.Event()

    def _slow_get(session, url, *a, **kw):
        calls["n"] += 1
        release.wait(5)
        return ARCHIVE_GROWING, 0, {}, None

    import services.preview.proxy as proxy_mod
    import services.preview.hls as hls_mod

    orig = hls_mod._http_get_bytes
    hls_mod._http_get_bytes = _slow_get
    try:
        sess = _mk_session("r9", archive_entry_url="http://cdn.example.com/arch-media.m3u8")
        sess.resource_map[REPLAY_PLAYLIST_RESOURCE] = "replay-hls:playlist"
        _manager._sessions["r9"] = sess
        bodies: list[bytes] = []

        def _call():
            gen, _c, _h, _s, _cl = open_replay_hls_proxy("r9", REPLAY_PLAYLIST_RESOURCE)
            bodies.append(b"".join(gen()))

        t1 = _threading.Thread(target=_call)
        t1.start()
        _time.sleep(0.05)          # t1 is now inside the upstream fetch
        t2 = _threading.Thread(target=_call)
        t2.start()
        _time.sleep(0.05)
        release.set()
        t1.join(10)
        t2.join(10)

        assert len(bodies) == 2, "both callers must get a body"
        assert calls["n"] == 1, (
            f"the second concurrent caller re-fetched upstream ({calls['n']} calls); "
            "one gesture must cost one fetch"
        )
        assert bodies[0] == bodies[1], "both callers must see the same snapshot"
        assert not hasattr(sess, "_replay_snapshot"), "must not become a cache"
    finally:
        hls_mod._http_get_bytes = orig
        _manager._sessions.pop("r9", None)
