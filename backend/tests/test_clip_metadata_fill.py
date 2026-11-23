"""A clip session carries its LENGTH.

Measured 2026-11-09 against the running app with real Twitch clips: the create body
answered `vod_duration=0.0` and `platform=null` for a 37 s clip and a 7 s clip, while
`/api/channel/clips` knew both durations — nothing on the preview path asked the clip
helpers. The fill is a background lookup (0.3-1 s network call) so it can never ride
the click, and a failure must never touch the preview.
"""
from __future__ import annotations

import threading
import types

from routers import preview as preview_router


class _Session(types.SimpleNamespace):
    pass


def _wait(predicate, timeout=3.0):
    done = threading.Event()

    class _Check(threading.Thread):
        def run(self):
            if predicate():
                done.set()
                return
            done.set()

    # Simple bounded wait on the background fill: the helper submits to
    # INFO_EXECUTOR, so poll the session object rather than the executor.
    deadline = threading.Event()
    import time

    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_clip_url_gets_its_duration_and_platform(monkeypatch):
    sess = _Session(
        session_id="abc123",
        vod_duration=0.0,
        platform=None,
        kind="progressive",
    )
    calls = []

    def _fake_info(url):
        calls.append(url)
        return {"duration": 37.4, "platform": "Twitch"}

    import services.twitch_gql_service as gql

    monkeypatch.setattr(gql, "get_clip_info_sync", _fake_info, raising=True)

    preview_router._kickoff_clip_metadata(
        sess, "https://www.twitch.tv/gaules/clip/BigFaithfulHawkDoritosChip-b29zGLFkv4kYGiFG"
    )
    assert _wait(lambda: float(sess.vod_duration or 0) > 0.5, 3.0), "the clip length never landed"
    assert abs(float(sess.vod_duration) - 37.4) < 0.01
    assert sess.platform == "Twitch"
    assert calls, "the clip helper was never called"


def test_a_kick_clip_gets_its_length_without_an_hls_size_fetch(monkeypatch):
    """The Kick duration fill reads the clip memo, not the download sizer.

    Measured 2026-11-23: `get_clip_info_sync` spent 771 ms asking size_estimate
    for a DOWNLOAD size from the HLS master, after the click had already
    resolved the same clip. The preview only needs `duration`.
    """
    import services.kick_api_service as ka
    from services.kick_models import KickVideo

    sess = _Session(session_id="kick1", vod_duration=0.0, platform=None, kind="hls")
    cid = "clip_01M84F46MH6BHK50AC66B76Q8X"
    url = f"https://kick.com/xqc/clips/{cid}"
    seen = []

    def _fake_info(u, **kw):
        seen.append(u)
        return KickVideo(
            id=cid, title="a clip", duration=30.0, channel="xqc",
            m3u8_url="https://clips.kick.com/clips/6b/x/playlist.m3u8",
        )

    monkeypatch.setattr(ka, "get_clip_info_api", _fake_info, raising=True)
    monkeypatch.setattr(
        "services.size_estimate.enrich_info_dict",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("size estimate on the preview path")),
        raising=True,
    )

    preview_router._kickoff_clip_metadata(sess, url)

    assert _wait(lambda: float(sess.vod_duration or 0) > 0.5), "the Kick length never landed"
    assert abs(float(sess.vod_duration) - 30.0) < 0.01
    assert sess.platform == "Kick"
    assert seen == [url]


def test_a_non_clip_url_is_never_looked_up(monkeypatch):
    sess = _Session(session_id="def456", vod_duration=0.0, platform=None)
    calls = []

    import services.twitch_gql_service as gql

    monkeypatch.setattr(gql, "get_clip_info_sync", lambda u: calls.append(u) or {}, raising=True)

    preview_router._kickoff_clip_metadata(sess, "https://www.twitch.tv/videos/2918807240")
    assert calls == [], "a VOD URL was sent to the clip helper"
    assert sess.vod_duration == 0.0


def test_a_failing_lookup_never_touches_the_session(monkeypatch):
    sess = _Session(session_id="ghi789", vod_duration=0.0, platform=None)

    import services.twitch_gql_service as gql

    def _boom(url):
        raise RuntimeError("helix said no")

    monkeypatch.setattr(gql, "get_clip_info_sync", _boom, raising=True)

    preview_router._kickoff_clip_metadata(sess, "https://clips.twitch.tv/SomeSlug")
    # Give the background thread a moment to blow up in the only way allowed.
    import time

    time.sleep(0.3)
    assert sess.vod_duration == 0.0
    assert sess.platform is None


def test_an_already_known_duration_is_not_overwritten(monkeypatch):
    sess = _Session(session_id="jkl012", vod_duration=12.0, platform=None)
    calls = []

    import services.twitch_gql_service as gql

    monkeypatch.setattr(gql, "get_clip_info_sync", lambda u: calls.append(u) or {"duration": 99.0, "platform": "Twitch"}, raising=True)

    preview_router._kickoff_clip_metadata(sess, "https://clips.twitch.tv/SomeSlug")
    assert calls == [], "a session that already knows its length paid for a lookup"
    assert sess.vod_duration == 12.0
