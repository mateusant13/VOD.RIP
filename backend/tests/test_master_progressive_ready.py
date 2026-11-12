"""A warm MP4 that is ready must answer 409, not 404 — measured on the gate.

`verify-warm-instant.mjs --phase`, 2026-11-08: warm YouTube rows answered
`master.m3u8` 404 in 5-6 ms ten to eleven times over 527-577 ms before the
player fell back to `stream.mp4`; first frame 1 250-1 331 ms against a 400 ms
budget, with the warm clip on disk the whole time (`ready=true seconds=6`).

MECHANISM UNPROVEN: the route already answered 409 for a session whose `kind`
read as `progressive` before this change, so the arms may have improved because
the restart re-resolved them to progressive rather than because of the signal
below. The signal covers the RACE (kind sampled as `hls`, flipped before
`proxy_master` runs) and is mapped to 409 where it is consumed. What the tests
pin is behaviour, not the attribution: a session with a local MP4 raises the
progressive signal, the master route turns it into 409, and a session that HAS
a synthetic master still serves it.
"""

import types

import pytest

import services.preview.hls as hls
from services.preview.proxy import PreviewProgressiveReady


def _session(**kw):
    base = dict(
        session_id="s1",
        vod_url="https://example.test/v",
        master_url="https://example.test/master.m3u8",
        entry_url="https://example.test/master.m3u8",
        platform="YouTube",
        kind="hls",
        custom_master=None,
        cached_progressive_path=None,
        mux_status="unnecessary",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _patch_session(monkeypatch):
    holder = {}
    monkeypatch.setattr(hls, "get_session", lambda sid: holder.get("session"))
    return holder


def test_warm_local_mp4_answers_progressive(_patch_session):
    _patch_session["session"] = _session(cached_progressive_path="C:/tmp/warm.mp4")
    with pytest.raises(PreviewProgressiveReady):
        hls.proxy_master("s1", None)


def test_a_synthetic_master_still_wins(_patch_session):
    """The master is the better surface; the 409 only covers "no manifest yet"."""
    _patch_session["session"] = _session(
        cached_progressive_path="C:/tmp/warm.mp4",
        custom_master="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nv.m3u8\n",
    )
    body, ctype, _headers, status = hls.proxy_master("s1", None)
    assert status == 200
    assert body.lstrip().startswith(b"#EXTM3U")
    assert ctype == "application/vnd.apple.mpegurl"


def test_no_local_mp4_keeps_the_old_path(_patch_session):
    """Without a warm file nothing changes: the upstream master is fetched."""
    called = {}

    def _playlist(sid, url):
        called["url"] = url
        return b"#EXTM3U\n", "application/vnd.apple.mpegurl", {}, 200

    hls.proxy_playlist = _playlist
    _patch_session["session"] = _session()
    body, _ctype, _headers, status = hls.proxy_master("s1", None)
    assert status == 200
    assert called["url"] == "https://example.test/master.m3u8"
    assert body.startswith(b"#EXTM3U")


def test_the_master_route_answers_409_and_not_500(monkeypatch):
    """The mapping lives where the signal is CONSUMED (the master handler).

    The first landing put this `except` on `POST /refresh`, which never raises
    it, so the real master path fell through to `except Exception` and answered
    500 for a session that had a ready MP4 (review 2026-11-08, blocker).
    """
    import asyncio
    import types

    import routers.preview as router_mod
    from fastapi import HTTPException

    monkeypatch.setattr(router_mod, "preview_session_kind", lambda sid: "hls")

    def _raise(sid, range_header):
        raise PreviewProgressiveReady("Preview session is progressive - use stream.mp4")

    monkeypatch.setattr(router_mod, "proxy_master", _raise)
    monkeypatch.setattr(
        router_mod, "_parse_prefer_height_query", lambda request: None
    )
    request = types.SimpleNamespace(headers={})

    try:
        asyncio.run(router_mod.preview_hls_master("s1", request))
    except HTTPException as exc:
        assert exc.status_code == 409, f"master answered {exc.status_code}, not 409"
        assert "stream.mp4" in str(exc.detail)
    else:
        raise AssertionError("a ready warm MP4 must answer 409 from the master route")


def test_a_warm_head_answers_409_when_no_synthetic_master(_patch_session, monkeypatch):
    """The 12.4 s retry loop: the head was on disk, the master was signed dead.

    Measured 2026-11-09 (`verify-warm-instant.mjs --phase`, youtube row1
    wqjecNJPAnU): `master.m3u8` answered 503 four times over 12.4 s (first
    attempt 6.1 s) while the status probe read `ready=true seconds=6` before and
    after the click; the frame landed at 13 385 ms. The session's snapshot
    carried an upstream playlist whose signature no longer served, so this route
    proxied it. With the head on disk the answer is 409 — one step to the local
    bytes, never a retry loop.
    """
    import services.preview.prog_head as prog_head

    monkeypatch.setattr(
        prog_head,
        "prog_head_status",
        lambda url: {"ready": True, "bytes": 1_000_000, "seconds": 6.0, "platform": "YouTube"},
    )
    _patch_session["session"] = _session(
        vod_url="https://www.youtube.com/watch?v=wqjecNJPAnU",
        master_url="https://rr1---sn.example.googlevideo.com/videoplayback/expire/1/m.m3u8",
        entry_url="https://rr1---sn.example.googlevideo.com/videoplayback/expire/1/m.m3u8",
    )
    with pytest.raises(PreviewProgressiveReady):
        hls.proxy_master("s1", None)


def test_without_a_warm_head_the_upstream_master_is_untouched(_patch_session, monkeypatch):
    """No head on disk means no local bytes: the old path must stand."""
    import services.preview.prog_head as prog_head

    monkeypatch.setattr(
        prog_head, "prog_head_status", lambda url: {"ready": False, "bytes": 0}
    )
    called = {}

    def _playlist(sid, url):
        called["url"] = url
        return b"#EXTM3U\n", "application/vnd.apple.mpegurl", {}, 200

    monkeypatch.setattr(hls, "proxy_playlist", _playlist)
    _patch_session["session"] = _session(
        vod_url="https://www.youtube.com/watch?v=cold1",
        master_url="https://cdn.example/master.m3u8",
        entry_url="https://cdn.example/media.m3u8",
    )
    body, _ctype, _headers, status = hls.proxy_master("s1", None)
    assert status == 200
    assert called["url"] == "https://cdn.example/master.m3u8"
    assert body.startswith(b"#EXTM3U")


def test_a_live_youtube_session_keeps_its_master(_patch_session, monkeypatch):
    """A live session's synthetic master IS its media playlist; never 409 it."""
    import services.preview.prog_head as prog_head

    monkeypatch.setattr(
        prog_head, "prog_head_status", lambda url: {"ready": True, "bytes": 1}
    )
    _patch_session["session"] = _session(
        vod_url="https://www.youtube.com/watch?v=live1",
        is_live=True,
        master_url="https://cdn.example/master.m3u8",
    )
    monkeypatch.setattr(
        hls, "proxy_playlist",
        lambda sid, url: (b"#EXTM3U\n", "application/vnd.apple.mpegurl", {}, 200),
    )
    _body, _ctype, _headers, status = hls.proxy_master("s1", None)
    assert status == 200
