"""A WARM CLICK MUST NOT PAY A ROUND TRIP FOR WHAT IS ALREADY ON DISK.

Measured 2026-11-09 (`verify-warm-instant.mjs --phase`): the best warm arms
finished the whole click in 322-330 ms, and 48-80 ms of that was
`POST /api/preview/session` — a full resolve-path POST for a row whose warm
shell (master, kind, ladder, trim window) was already on disk. The status route
already answered that row from disk in single-digit ms.

So `GET /api/preview/warm/status?...&session=1` now also answers the player body
(`session`) rebuilt from the shell, and the client claims it at `pointerdown`.
These pin the contract that keeps every other row on the unchanged path:

* a Twitch/Kick warm head has ONE rendition and no duration — refused, so those
  rows keep the real create (which answers from its playback cache);
* a row without a shell is refused;
* the plain probe (no `session=1`) mints nothing, so the gate's before/after
  probes cannot leak sessions;
* the rebuilt session is the SAME body the POST returns and skips the one
  network probe on the reuse path (`prove_muxed=False`).

Run from backend/:  python -m pytest tests/test_warm_click_disk_session.py -q
"""
from __future__ import annotations

import asyncio
import dataclasses
import types

import pytest

from services.preview import session as session_mod


@pytest.fixture()
def no_network(monkeypatch):
    """Any upstream touch on this path is a test failure, not a slow test."""
    def _forbidden(*_a, **_k):
        raise AssertionError("the warm session path must not touch the network")

    monkeypatch.setattr(session_mod, "_resolve_pending_session", _forbidden)
    monkeypatch.setattr(session_mod, "create_session", _forbidden)


def test_a_twitch_warm_head_builds_the_session_from_disk(no_network, monkeypatch, tmp_path):
    """A head on disk IS the session: master from the head, no POST machinery.

    MEASURED 2026-11-09 (`verify-warm-instant.mjs --phase`, 76.6% box load):
    15 of 24 warm arms answered `ready=true` and still paid
    `POST /api/preview/session`; the gate's queue/TTFB split then showed the
    SERVER answering in 29-159 ms while the BROWSER queued it for 240-3 996 ms.
    The create was never the resolve (`resolve_stream_info` short-circuits on
    the head) — it was a request the click did not need.
    """
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda url, platform="": ("https://cdn.example/vod/480p/index.m3u8", 800_000),
    )
    monkeypatch.setattr(session_mod, "preview_root", lambda: tmp_path)
    monkeypatch.setattr(session_mod, "_apply_growing_vod_duration", lambda s: None)
    monkeypatch.setattr(
        session_mod, "_finalize_youtube_session", lambda s, crop_start, **kw: s
    )
    url = "https://www.twitch.tv/videos/987654321"
    out = session_mod.create_warm_session(url, 480)
    assert out.platform == "Twitch"
    assert out.kind == "hls"
    assert out.entry_url == url
    assert out.master_url == f"/api/preview/hls/{out.session_id}/master.m3u8"
    # Registered, so the player's master/segment requests can resolve it.
    assert session_mod._manager._sessions[out.session_id] is out


def test_a_clip_and_a_cold_row_are_still_refused(no_network, monkeypatch):
    """A clip has no head at all; a row with no head has nothing to serve."""
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda url, platform="": None,
    )
    with pytest.raises(session_mod.UnservableSession):
        session_mod.create_warm_session(
            "https://www.twitch.tv/somechannel/clip/SomeSlug", 480
        )
    with pytest.raises(session_mod.UnservableSession):
        session_mod.create_warm_session("https://www.twitch.tv/videos/1", 480)


def test_a_row_without_a_shell_is_refused(no_network, monkeypatch):
    monkeypatch.setattr(
        session_mod, "_get_session_snapshot", lambda vid, height: None
    )
    monkeypatch.setattr(
        session_mod, "_get_session_snapshot_closest", lambda vid, height: None
    )
    with pytest.raises(session_mod.UnservableSession):
        session_mod.create_warm_session(
            "https://www.youtube.com/watch?v=nowarmshell", 480
        )


def test_a_warm_youtube_shell_rebuilds_the_session_with_no_network(no_network, monkeypatch):
    """The 480 ask lands on the 360 warm: the closest shell carries the ladder."""
    seen = {}
    shell = {"session_id": "warm1", "cache_dir": "C:/tmp/warm1", "master_url": "/m"}
    session = types.SimpleNamespace(session_id="warm1")

    monkeypatch.setattr(session_mod, "_get_session_snapshot", lambda vid, height: None)
    monkeypatch.setattr(
        session_mod,
        "_get_session_snapshot_closest",
        lambda vid, height: (360, shell),
    )
    monkeypatch.setattr(
        session_mod, "_youtube_preview_is_anonymous", lambda: False
    )

    def _reuse(url, crop_start, crop_end, prefer_height, snapshot, **kw):
        seen["args"] = (url, crop_start, crop_end, prefer_height, snapshot)
        seen["kw"] = kw
        return session

    monkeypatch.setattr(session_mod._manager, "_reuse_youtube_snapshot", _reuse)

    def _finalize(s, crop_start, **kw):
        seen["finalize"] = kw
        return s

    monkeypatch.setattr(session_mod, "_finalize_youtube_session", _finalize)

    out = session_mod.create_warm_session(
        "https://www.youtube.com/watch?v=wqjecNJPAnU", 480
    )
    assert out is session
    assert seen["args"] == (
        "https://www.youtube.com/watch?v=wqjecNJPAnU", 0.0, 0.0, 480, shell,
    )
    # The one network call on the reuse path is skipped: this route is disk-only.
    assert seen["kw"]["prove_muxed"] is False
    assert seen["kw"]["anonymous"] is False
    # ...and the finalizer must not undo that with its playlist warm.
    assert seen["finalize"] == {"disk_only": True}


def test_the_finalizer_does_not_fetch_a_playlist_for_a_disk_only_session(monkeypatch):
    """`disk_only` is the route's promise made true, not a comment.

    MEASURED 2026-11-09: `GET warm/status?session=1` cost a constant 2 021 ms
    per call (three calls, same session) because `_finalize_youtube_session`
    ran `proxy_playlist(session_id, session.entry_url)` — a real upstream
    fetch — for a route that answers "no resolve, no network".
    """
    session = types.SimpleNamespace(
        session_id="warmdisk",
        platform="YouTube",
        entry_url="https://manifest.googlevideo.com/x/master.m3u8",
        custom_master="",
        crop_start=0.0,
        crop_end=30.0,
        vod_duration=30.0,
        kind="hls",
        variant_entries=[],
    )
    fetched = []
    monkeypatch.setattr(
        "services.preview.hls.proxy_playlist",
        lambda sid, url: fetched.append((sid, url)),
    )
    monkeypatch.setattr(session_mod, "_try_use_full_mux_cache", lambda s: None)
    monkeypatch.setattr(session_mod, "_youtube_entry_needs_mux", lambda s: False)
    monkeypatch.setattr(session_mod, "_enforce_full_mux_cache_budget", lambda: None)
    monkeypatch.setattr(session_mod, "_schedule_background_full_mux", lambda sid: None)
    monkeypatch.setattr(session_mod, "_init_window_hls_mux_bounds", lambda s: None)
    monkeypatch.setattr(
        "services.youtube_diag.log_preview_session", lambda *a, **k: None
    )

    session_mod._finalize_youtube_session(session, 0.0, disk_only=True)
    assert fetched == []

    # The non-disk path keeps the warm: a cold create still wants the playlist.
    session_mod._finalize_youtube_session(session, 0.0, defer_warm=True)
    assert fetched == [("warmdisk", "https://manifest.googlevideo.com/x/master.m3u8")]


def test_the_status_route_mints_nothing_without_session_1(monkeypatch):
    import routers.preview as router_mod

    called = []
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": True, "bytes": 10, "seconds": 6.0, "platform": "YouTube"},
    )
    # The disk-lane flag is answered on every probe; the session itself is not.
    monkeypatch.setattr(
        "services.preview.session.warm_session_available",
        lambda url, height=0: True,
    )
    monkeypatch.setattr(
        "services.preview.session.create_warm_session",
        lambda url, prefer_height=0: called.append(url),
    )
    out = asyncio.run(
        router_mod.preview_warm_status(url="https://www.youtube.com/watch?v=a")
    )
    assert out["ready"] is True
    assert out["session_available"] is True
    assert "session" not in out
    assert called == []


def test_the_status_route_attaches_the_player_body_when_asked(monkeypatch):
    import routers.preview as router_mod

    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": True, "bytes": 10, "seconds": 6.0, "platform": "YouTube"},
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available",
        lambda url, height=0: True,
    )
    seen = {}
    monkeypatch.setattr(
        "services.preview.session.create_warm_session",
        lambda url, prefer_height=0: seen.setdefault(
            "args", (url, prefer_height)
        ) and types.SimpleNamespace(session_id="warm1"),
    )
    monkeypatch.setattr(
        router_mod, "_preview_session_response", lambda s: {"session_id": s.session_id}
    )
    out = asyncio.run(
        router_mod.preview_warm_status(
            url="https://www.youtube.com/watch?v=a", session=1, prefer_height=480
        )
    )
    assert out["session"] == {"session_id": "warm1"}
    assert seen["args"] == ("https://www.youtube.com/watch?v=a", 480)


def test_the_status_route_never_attaches_a_session_for_a_cold_row(monkeypatch):
    import routers.preview as router_mod

    called = []
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": False, "bytes": 0, "seconds": 0.0, "platform": "YouTube"},
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available",
        lambda url, height=0: True,
    )
    monkeypatch.setattr(
        "services.preview.session.create_warm_session",
        lambda url, prefer_height=0: called.append(url),
    )
    out = asyncio.run(
        router_mod.preview_warm_status(
            url="https://www.youtube.com/watch?v=cold", session=1, prefer_height=480
        )
    )
    assert "session" not in out
    assert called == []


def test_the_status_route_does_not_build_a_session_the_flag_refuses(monkeypatch):
    """`session_available: false` means the GET must not even try to mint.

    This is the regression fix itself: the client reads the flag from the hover
    warm, but a client that asks anyway must not pay the build on a row the
    predicate already refused.
    """
    import routers.preview as router_mod

    called = []
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": True, "bytes": 10, "seconds": 6.0, "platform": "YouTube"},
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available",
        lambda url, height=0: False,
    )
    monkeypatch.setattr(
        "services.preview.session.create_warm_session",
        lambda url, prefer_height=0: called.append(url),
    )
    out = asyncio.run(
        router_mod.preview_warm_status(
            url="https://www.youtube.com/watch?v=a", session=1, prefer_height=480
        )
    )
    assert out["session_available"] is False
    assert "session" not in out
    assert called == []


def test_the_availability_predicate_answers_disk_only(monkeypatch):
    """True/False come from the disk and nothing else.

    A YouTube URL is true only when the store still holds a snapshot for it (the
    store itself drops an expired signature); a Twitch/Kick URL is true only
    when a warm head with a servable playlist is on disk.
    """
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda url, platform="": None,
    )
    assert session_mod.warm_session_available("https://www.twitch.tv/videos/1") is False
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda url, platform="": ("https://cdn.example/v.m3u8", 800_000),
    )
    assert session_mod.warm_session_available("https://www.twitch.tv/videos/1") is True
    monkeypatch.setattr(session_mod, "_get_session_snapshot", lambda vid, h: None)
    monkeypatch.setattr(session_mod, "_get_session_snapshot_closest", lambda vid, h: None)
    assert session_mod.warm_session_available(
        "https://www.youtube.com/watch?v=nowarmshell"
    ) is False
    monkeypatch.setattr(
        session_mod, "_get_session_snapshot_closest",
        lambda vid, h: (360, {"session_id": "s"}),
    )
    assert session_mod.warm_session_available(
        "https://www.youtube.com/watch?v=nowarmshell", 480
    ) is True


def test_a_playlist_entry_still_reaches_the_cached_head(monkeypatch):
    """The fallback the 409 sends the player to must actually answer.

    Measured 2026-11-09 (youtube row1 wqjecNJPAnU): the warm snapshot's
    `entry_url` is a media playlist, so `open_progressive_proxy` used to refuse
    an `hls` session — even though the local head was on disk — and the click
    had nothing to fall back to.
    """
    from services.preview import proxy as proxy_mod

    session = types.SimpleNamespace(
        session_id="s1",
        vod_url="https://www.youtube.com/watch?v=wqjecNJPAnU",
        platform="YouTube",
        kind="hls",
        entry_url="https://rr1---sn.example.googlevideo.com/videoplayback/m.m3u8",
        custom_master=None,
        is_live=False,
        cached_progressive_path=None,
    )
    deps = session_mod._proxy_deps()
    calls = {}

    def _splice(sess, range_header):
        calls["range"] = range_header
        return (lambda: iter([b"ftyp-head"]), "video/mp4", {"Content-Length": "9"}, 206,
                lambda: None)

    deps = dataclasses.replace(
        deps,
        get_session=lambda sid: session,
        prog_head_splice=_splice,
    )
    gen, ctype, _hdrs, status, _cleanup = proxy_mod.open_progressive_proxy(
        "s1", "bytes=0-", deps=deps
    )
    assert status == 206
    assert ctype == "video/mp4"
    assert b"".join(gen()) == b"ftyp-head"
    assert calls["range"] == "bytes=0-"


def test_the_probe_refuses_a_call_with_no_url_instead_of_answering_false():
    """MEASURED 2026-11-10: an audit armed with `?platform=&video_id=` read 40/40
    `ready=false` while the SAME rows answered 84/104 warm through `?url=` —
    the wrong-parameter body is indistinguishable from a total warm regression.
    The endpoint probes a URL, so a missing one is a caller error (400), never
    data."""
    from fastapi import HTTPException

    from routers.preview import preview_warm_status

    with pytest.raises(HTTPException) as caught:
        asyncio.run(preview_warm_status(url="", session=1, prefer_height=0))
    assert caught.value.status_code == 400
    assert "url is required" in str(caught.value.detail)

    with pytest.raises(HTTPException) as blank:
        asyncio.run(preview_warm_status(url="   ", session=0, prefer_height=0))
    assert blank.value.status_code == 400
