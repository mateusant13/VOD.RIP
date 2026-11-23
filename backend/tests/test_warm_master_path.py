"""A fully warm row must not wait on a resolve for its master playlist.

Reproduced 2026-11-08 on the live app (gate arm, Kick
``72e564c1-fb64-45f7-bc6d-caf73e42d90c``): ``/api/preview/warm/status`` answered
``ready=true seconds=10.0 playlist_cached=true`` and the very next
``GET .../master.m3u8`` answered **404 "Preview session has no upstream master
yet"** in 16 ms — repeatedly, until the Kick resolve finished. All 24 warm arms
of ``scripts/verify-warm-instant.mjs`` reported ``ATTRIB:
master-retries(N)-despite-ready`` and the first frame landed at 629-4699 ms
against a 400 ms budget.

Run from backend/:  python -m pytest tests/test_warm_master_path.py -q
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.preview import hls, vod_head

KICK_URL = "https://kick.com/titiltei/videos/72e564c1-fb64-45f7-bc6d-caf73e42d90c"
VID = "72e564c1-fb64-45f7-bc6d-caf73e42d90c"
MEDIA = "https://stream.kick.com/media/hls/160p30/playlist.m3u8"
PLAYLIST = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
    "#EXTINF:4.0,\nseg0.ts\n#EXTINF:4.0,\nseg1.ts\n#EXT-X-ENDLIST\n"
)


def _write_head(root: Path, *, playlist: bool = True, height: int = 160) -> None:
    head = root / "vod_head"
    head.mkdir(parents=True, exist_ok=True)
    (head / f"kick_{VID}_{height}.bin").write_bytes(
        b"\x00" * (vod_head._VOD_HEAD_MIN_BYTES + 1024)
    )  # the on-disk contract refuses a short head
    (head / f"kick_{VID}_{height}.json").write_text(json.dumps({
        "platform": "Kick", "vid": VID, "height": height,
        "total": 400_000, "bytes": vod_head._VOD_HEAD_MIN_BYTES + 1024, "head_seconds": 10.0,
        "media_playlist": MEDIA, "segments": [],
    }), encoding="utf-8")
    if playlist:
        digest = vod_head._playlist_path("Kick", VID, MEDIA).name.rsplit("_pl_", 1)[1]
        (head / f"kick_{VID}_pl_{digest}").write_text(PLAYLIST, encoding="utf-8")


class _Session:
    """The fields the master path reads; a real PreviewSession needs a resolve."""

    kind = "hls"
    vod_url = KICK_URL
    platform = "Kick"
    master_url = ""
    entry_url = ""
    custom_master = None
    is_live = False
    session_id = "probe"
    live_open_at = 0.0

    def __init__(self) -> None:
        self.allowed_hosts: set[str] = set()
        # `_proxy_url` mints one id per upstream URI; a real session carries both
        # maps, and the master path mints exactly one (the media playlist).
        self.resource_map: dict[str, str] = {}
        self.resource_by_id: dict[str, str] = {}
        # `_install_playlist_body` records the ids of the body it just minted.
        self.resource_bodies: dict[str, set[str]] = {}

    def touch(self) -> None:
        pass


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: tmp_path / "vod_head")
    monkeypatch.setattr(vod_head, "_SEGMENT_INDEX", {})
    return tmp_path


def test_warmed_media_playlist_reads_the_head_off_disk(head_dir):
    _write_head(head_dir)
    out = vod_head.warmed_media_playlist(KICK_URL, "Kick")
    assert out is not None, "a warm head with its playlist must yield the media URL"
    media, bandwidth = out
    assert media == MEDIA
    assert bandwidth == int(400_000 * 8 / 10.0)


def test_warmed_media_playlist_refuses_a_head_without_its_playlist(head_dir):
    _write_head(head_dir, playlist=False)
    assert vod_head.warmed_media_playlist(KICK_URL, "Kick") is None, (
        "handing the player a media URL whose body is not on disk is the 404 again"
    )


def test_proxy_master_serves_the_warm_media_playlist_as_the_manifest(head_dir, monkeypatch):
    """The warm store's OWN bytes, in ONE request.

    The old branch answered a 123-byte master that NAMED the media playlist, so
    the player paid a second request whose key is the signed upstream URL —
    rotated signature, cold fetch, and the playlist it then fetched named the new
    token, which missed the segment index too. Measured 2026-11-09
    (`verify-warm-instant.mjs --phase`): a warm Twitch row answered master in
    101 ms from disk and then spent 2 768 ms on a 21 KB playlist/fragment that
    was on disk the whole time.
    """
    _write_head(head_dir)
    session = _Session()
    monkeypatch.setattr(hls, "get_session", lambda sid: session)

    body, ctype, headers, status = hls.proxy_master("probe")

    assert status == 200, "a warm row must never answer 404 'no upstream master yet'"
    assert ctype == "application/vnd.apple.mpegurl"
    text = body.decode()
    assert text.lstrip().startswith("#EXTM3U")
    assert "#EXT-X-STREAM-INF" not in text, (
        "a master here costs a second round trip for a playlist that is on disk"
    )
    assert "#EXTINF" in text, "the served manifest must be the media playlist itself"
    assert f"/api/preview/hls/{session.session_id}/resource?id=" in text, (
        "the segment URLs must go through the local proxy: the raw CDN URL "
        "bypasses the rewrite and the platform's referer check"
    )
    assert "stream.kick.com" in session.allowed_hosts


def test_proxy_master_falls_back_to_naming_the_playlist(head_dir, monkeypatch):
    """A playlist whose body cannot be read still gets the player to the rung."""
    _write_head(head_dir)
    session = _Session()
    monkeypatch.setattr(hls, "get_session", lambda sid: session)
    monkeypatch.setattr(vod_head, "lookup_playlist", lambda session, url: None)

    body, _ctype, _headers, status = hls.proxy_master("probe")

    assert status == 200
    text = body.decode()
    assert "#EXT-X-STREAM-INF" in text
    assert f"/api/preview/hls/{session.session_id}/resource?id=" in text


def test_proxy_master_keeps_its_error_when_nothing_is_warm(head_dir, monkeypatch):
    # No head written: the old path must still refuse rather than invent a master.
    # The refusal is `PreviewMasterUnavailable` (retryable, → 503) and NOT a
    # ValueError (→ 404): a 404 tells the client the SESSION is gone and it
    # destroys one it could have kept.
    from services.preview.proxy import PreviewMasterUnavailable

    monkeypatch.setattr(hls, "get_session", lambda sid: _Session())
    with pytest.raises(PreviewMasterUnavailable, match="no upstream master yet"):
        hls.proxy_master("probe")


def test_a_warm_youtube_head_answers_409_not_503(monkeypatch):
    """The player flips to stream.mp4 in ONE step instead of retrying a 503.

    Measured 2026-11-09 (`verify-warm-instant.mjs --phase`): youtube row1
    `master 1371ms[s=503] x2` → frame 4 086 ms; row2 → frame 8 398 ms, while the
    262 KB head served in 25-33 ms. The 503 was hls.js waiting its full manifest
    retry (1 004 ms per attempt) for a resolve the player does not need.
    """
    from services.preview import prog_head
    from services.preview.proxy import PreviewProgressiveReady

    class _YouTubeSession(_Session):
        kind = "hls"
        vod_url = "https://www.youtube.com/watch?v=UfW8P9M9_sM"
        platform = "YouTube"
        master_url = "/api/preview/hls/probe/master.m3u8"

    monkeypatch.setattr(hls, "get_session", lambda sid: _YouTubeSession())
    monkeypatch.setattr(
        prog_head, "prog_head_status", lambda url: {"ready": True, "seconds": 6.0}
    )
    with pytest.raises(PreviewProgressiveReady):
        hls.proxy_master("probe")


def test_a_cold_youtube_session_keeps_the_retryable_503(monkeypatch):
    from services.preview import prog_head
    from services.preview.proxy import PreviewMasterUnavailable

    class _YouTubeSession(_Session):
        kind = "hls"
        vod_url = "https://www.youtube.com/watch?v=UfW8P9M9_sM"
        platform = "YouTube"
        master_url = "/api/preview/hls/probe/master.m3u8"

    monkeypatch.setattr(hls, "get_session", lambda sid: _YouTubeSession())
    monkeypatch.setattr(
        prog_head, "prog_head_status", lambda url: {"ready": False, "seconds": 0.0}
    )
    with pytest.raises(PreviewMasterUnavailable):
        hls.proxy_master("probe")


def test_warmed_head_height_reports_the_rung_on_disk(head_dir):
    _write_head(head_dir, height=360)
    assert vod_head.warmed_head_height(KICK_URL, "Kick") == 360


def test_warmed_head_height_is_zero_without_a_head(head_dir):
    assert vod_head.warmed_head_height(KICK_URL, "Kick") == 0


def _warm_head_session():
    """The session `create_warm_session`/`_warm_head_session` registers."""
    from services.preview.session import PreviewSession

    return PreviewSession(
        session_id="probe",
        vod_url=KICK_URL,
        master_url="/api/preview/hls/probe/master.m3u8",
        entry_url=KICK_URL,  # provenance: the head answers the playlist
        platform="Kick",
    )


def test_a_warm_head_session_reports_its_single_rung(head_dir):
    """`variant_heights=[]` made the client infer height 0 and POST /quality."""
    from services.preview.session import session_active_height, session_variant_heights

    _write_head(head_dir, height=360)
    session = _warm_head_session()
    assert session_variant_heights(session) == [360]
    assert session_active_height(session) == 360


def test_a_warm_head_session_accepts_a_quality_preference_without_raising(head_dir):
    """The 400 turned a playing preview into `preview_failed reason=playback`."""
    from services.preview.session import _manager, set_session_prefer_height

    _write_head(head_dir, height=360)
    session = _warm_head_session()
    with _manager._lock:
        _manager._sessions["probe"] = session
    try:
        out = set_session_prefer_height("probe", 720)
        assert out is session
        assert out.prefer_height == 720, "the accepted preference must stick"
        assert out.entry_url == KICK_URL, "a one-rung head never re-points the entry"
    finally:
        _manager.delete_session("probe")


def test_a_session_with_no_ladder_and_no_head_still_refuses_a_quality_switch():
    """The 400 stays for a session that truly has nothing to serve."""
    from services.preview.session import (
        PreviewSession,
        _manager,
        set_session_prefer_height,
    )

    session = PreviewSession(
        session_id="probe-empty",
        vod_url=KICK_URL,
        master_url="",
        entry_url="",
        platform="Kick",
    )
    with _manager._lock:
        _manager._sessions["probe-empty"] = session
    try:
        with pytest.raises(ValueError, match="no quality variants"):
            set_session_prefer_height("probe-empty", 720)
        assert session.prefer_height == 0, "a failed switch must not mutate state"
    finally:
        _manager.delete_session("probe-empty")


def test_a_missing_session_is_404_not_400_on_the_quality_route():
    """The client must be able to tell "gone" from "no such tier".

    MEASURED 2026-11-22: a popup bound to an expired session sent
    ``POST /api/preview/session/0ad8fce3d33cf9fe/quality`` 1 518 times in
    16 minutes, every answer a 400. The route is the only session endpoint in
    this tree that answered 400 for a missing session while every sibling
    (``hls.py``, ``proxy.py``, the other ``routers/preview.py`` handlers)
    answers 404 - so a client had no way to stop retrying.
    """
    from fastapi import HTTPException
    from routers import preview as preview_router

    try:
        preview_router.preview_set_quality  # noqa: B018 - surface exists
    except AttributeError:  # pragma: no cover - route renamed
        pytest.skip("quality route renamed")
    import asyncio

    req = preview_router.PreviewQualityUpdateRequest(prefer_height=720)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(preview_router.preview_set_quality("does-not-exist", req))
    assert caught.value.status_code == 404, (
        "a missing session must be 404 so the client stops retrying; "
        f"got {caught.value.status_code} {caught.value.detail!r}"
    )
    assert "not found or expired" in caught.value.detail


def test_a_one_rung_youtube_session_records_the_preference_without_a_resolve(
    monkeypatch,
):
    """A label update must not cost a network re-resolve — nor a 500.

    MEASURED 2026-11-22T14:07:53Z on the live app: a warm-head YouTube session
    (heights=[360]) answered ``POST .../quality`` with
    ``500 "YouTube preview unavailable for this video"`` because the YouTube
    branch paid ``_refresh_youtube_preview_urls(force_fresh=True)`` for a ladder
    that does not exist. The popup was already playing off the disk head, so a
    quality LABEL turned into an error the UI shows.
    """
    import services.preview.session as sess

    calls = []

    def _forbidden(*a, **k):
        calls.append((a, k))
        raise AssertionError("a one-rung session must not re-resolve")

    monkeypatch.setattr(sess, "_refresh_youtube_preview_urls", _forbidden)

    session = sess.PreviewSession(
        session_id="probe-yt-1",
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        master_url="",
        entry_url="https://rr1---sn-x.googlevideo.com/videoplayback?id=x",
        platform="YouTube",
    )
    session.variant_entries = []
    session.kind = "progressive"
    with sess._manager._lock:
        sess._manager._sessions["probe-yt-1"] = session
    try:
        out = sess.set_session_prefer_height("probe-yt-1", 720)
        assert out is session
        assert out.prefer_height == 720, "the preference is still recorded"
        assert not calls, "no re-resolve for a session with nothing to re-sign"
    finally:
        sess._manager.delete_session("probe-yt-1")
