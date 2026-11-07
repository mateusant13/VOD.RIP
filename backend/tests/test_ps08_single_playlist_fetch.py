"""PS08: one warm must fetch a playlist ONCE, and the second reader must get it.

Measured motive (audit row PS08, 2026-11-05, real Twitch VOD 2918807240, one
click, probe `tmp/ps08_probe.py`): 4 upstream playlist GETs for two distinct
playlists. `_apply_growing_vod_duration`, `_prewarm_session` and
`_resolve_preview_entry` each called `_http_get_bytes` directly — around the
playlist cache — because the rewritten cache cannot answer them: its bodies
carry local `/api/preview/hls/<sid>/resource?id=…` URIs while these readers parse
the UPSTREAM variant/segment list.

So the raw body is now kept beside the rewritten one and read back inside the
playlist's own TTL (`hls._playlist_raw_bytes`). These tests pin both halves of
that rule:

* two readers in one warm -> ONE upstream GET, identical bytes;
* past the TTL -> a real re-fetch (a growing VOD's playlist must still move).
"""
from __future__ import annotations

import time

import pytest
import services.preview.hls as H
from services.preview import session as S
from services.preview.state_model import PreviewSession

MASTER_URL = "https://cdn.example/master.m3u8"
ENTRY_URL = "https://cdn.example/720p60/index-dvr.m3u8"

# A COMPLETED VOD media playlist: ENDLIST present, so `_apply_growing_vod_duration`
# gives it the 30 s TTL and a second read inside one warm is legal.
MEDIA = (
    b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
    b"#EXTINF:4.0,\nhttps://cdn.example/seg-0.ts\n"
    b"#EXTINF:4.0,\nhttps://cdn.example/seg-1.ts\n"
    b"#EXT-X-ENDLIST\n"
)
MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\n720p60/index-dvr.m3u8\n"


def _session(tmp_path) -> PreviewSession:
    sess = PreviewSession(
        session_id="ps08session0001",
        vod_url="https://www.twitch.tv/videos/1",
        master_url=MASTER_URL,
        entry_url=ENTRY_URL,
        platform="Twitch",
        http_headers={},
        allowed_hosts={"cdn.example"},
        cache_dir=tmp_path,
        kind="hls",
        crop_start=0.0,
        crop_end=30.0,
    )
    sess.touch()
    return sess


@pytest.fixture()
def upstream(monkeypatch):
    """Every `_http_get_bytes` call, and the stub that answers it."""
    calls: list = []

    def _fake(session, url, range_header=None, **_kw):
        calls.append(url)
        body = MASTER if url == MASTER_URL else MEDIA
        return body, "application/vnd.apple.mpegurl", {}, 200

    # `_prewarm_session` / `_apply_growing_vod_duration` / `_resolve_preview_entry`
    # resolve this name from the hls module at call time, which is the seam the
    # read-through lives on.
    monkeypatch.setattr(H, "_http_get_bytes", _fake)
    monkeypatch.setattr(H, "proxy_segment", lambda sid, url, *a, **k: (b"", "", {}, 200))
    return calls


def test_two_readers_in_one_warm_fetch_the_playlist_once(tmp_path, upstream):
    """create-time duration probe, then the warm: ONE GET, identical bytes."""
    sess = _session(tmp_path)
    monkeypatch_session = pytest.MonkeyPatch()
    monkeypatch_session.setattr(S, "get_session", lambda sid: sess)
    try:
        S._apply_growing_vod_duration(sess)
        assert upstream == [ENTRY_URL], "the create-time probe must fetch it once"
        raw_then = H._playlist_raw_bytes(sess, ENTRY_URL)
        assert raw_then == MEDIA, "the second read must be the bytes the probe got"

        S._prewarm_session(sess.session_id, 0.0)
    finally:
        monkeypatch_session.undo()

    assert upstream == [ENTRY_URL], (
        "the warm re-fetched a playlist the same warm had already fetched: "
        f"{upstream}"
    )
    # The player-facing body is still the rewritten one, not the raw bytes.
    rewritten = S._playlist_cache(sess)[ENTRY_URL][0]
    assert b"/api/preview/hls/" in rewritten
    assert b"https://cdn.example/seg-0.ts" not in rewritten


def test_resolving_the_master_twice_fetches_it_once(tmp_path, upstream):
    """The live create resolves the master it is also warming — one GET."""
    sess = _session(tmp_path)
    first = S._resolve_preview_entry(sess, MASTER_URL)
    second = S._resolve_preview_entry(sess, MASTER_URL)
    assert first == second == ENTRY_URL
    assert upstream == [MASTER_URL], f"master fetched twice: {upstream}"


def test_past_the_ttl_the_playlist_is_fetched_again(tmp_path, upstream):
    """A growing VOD's playlist moves: the read-through must expire with it."""
    sess = _session(tmp_path)
    S._apply_growing_vod_duration(sess)
    assert upstream == [ENTRY_URL]
    # Age the stored body past the growing-VOD TTL (2 s).
    sess.playlist_ttl_sec = 2.0
    sess.raw_playlists[ENTRY_URL] = (MEDIA, time.time() - 3.0)
    H._playlist_raw_bytes(sess, ENTRY_URL)
    assert upstream == [ENTRY_URL, ENTRY_URL], (
        "a stale raw body was served instead of re-fetched"
    )
