"""A session that cannot serve a master must not claim to be ready.

Measured 2026-11-09 against the running app: a preview session restored from
the durable registry held ``master_url=""`` / ``entry_url=""`` (the warm-head
shortcut in ``resolve_stream_info`` answers ``""``), ``GET /status`` reported
``playlist_ready=true``, and ``master.m3u8`` answered 404 the moment the warm
head that made it servable aged out. The media route must rebuild that state
instead of reporting the session as gone.
"""
from __future__ import annotations

from pathlib import Path


def _no_warm_head(*_args, **_kwargs):
    return None


def test_unservable_hls_session_is_not_ready(monkeypatch):
    from services.preview import session as preview_session

    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist", _no_warm_head
    )
    session = preview_session.PreviewSession(
        session_id="c" * 16,
        vod_url="https://www.twitch.tv/videos/1",
        master_url="",
        entry_url="",
        platform="Twitch",
        kind="hls",
    )

    assert preview_session._servability_error(session)
    # Pre-fix both answered True (the non-YouTube branch was unconditional),
    # which is exactly the lie the client read as "attach, it is ready".
    assert preview_session.preview_playlist_ready(session) is False
    assert preview_session.preview_mux_ready(session) is False


def test_warm_head_alone_keeps_a_session_ready(monkeypatch):
    from services.preview import session as preview_session

    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda *_a, **_k: ("https://cdn.example/media.m3u8", 800_000),
    )
    session = preview_session.PreviewSession(
        session_id="e" * 16,
        vod_url="https://www.twitch.tv/videos/2",
        master_url="",
        entry_url="",
        platform="Twitch",
        kind="hls",
    )

    assert preview_session._servability_error(session) == ""
    assert preview_session.preview_playlist_ready(session) is True


def test_recovery_pays_a_real_resolve_when_warm_head_would_leave_no_master(
    tmp_path, monkeypatch
):
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "preview_root", lambda: Path(tmp_path))
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist", _no_warm_head
    )
    manager = preview_session.PreviewManager()
    session_id = "d" * 16
    with manager._lock:
        manager._sessions[session_id] = preview_session.PreviewSession(
            session_id=session_id,
            vod_url="https://www.twitch.tv/videos/456",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=Path(tmp_path) / session_id,
            kind="hls",
            prefer_height=360,
            needs_recovery=True,
        )

    calls: list[bool] = []

    def fake_resolve(url, prefer_height=720, *, skip_warm_head=False, **_kw):
        calls.append(skip_warm_head)
        if not skip_warm_head:
            # The warm-head shortcut: a resolved stream with NO master URL.
            return "", {}, "Twitch", [], "hls", None
        return (
            "https://usher.example/master.m3u8",
            {},
            "Twitch",
            [{"height": 360, "url": "https://cdn.example/360.m3u8"}],
            "hls",
            None,
        )

    monkeypatch.setattr(preview_session, "resolve_stream_info", fake_resolve)

    session = manager.get_session(session_id)

    # Pre-fix this was `[False]`: the empty resolve was accepted as recovered
    # and the session kept no upstream master at all.
    assert calls == [False, True]
    assert session.needs_recovery is False
    assert session.entry_url == "https://cdn.example/360.m3u8"
    assert preview_session.preview_playlist_ready(session) is True


def test_master_rebuild_restores_a_missing_entry_url(tmp_path, monkeypatch):
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "preview_root", lambda: Path(tmp_path))
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist", _no_warm_head
    )
    manager = preview_session.PreviewManager()
    monkeypatch.setattr(preview_session, "_manager", manager)
    session_id = "f" * 16
    with manager._lock:
        manager._sessions[session_id] = preview_session.PreviewSession(
            session_id=session_id,
            vod_url="https://www.twitch.tv/videos/789",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=Path(tmp_path) / session_id,
            kind="hls",
            prefer_height=360,
        )

    monkeypatch.setattr(
        preview_session,
        "resolve_stream_info",
        lambda url, prefer_height=720, **_kw: (
            "https://usher.example/master.m3u8",
            {},
            "Twitch",
            [],
            "hls",
            None,
        ),
    )

    assert preview_session.rebuild_session_master(session_id) is True
    session = manager.peek_session(session_id)
    assert session is not None
    assert session.master_url == "https://usher.example/master.m3u8"
    assert preview_session.preview_playlist_ready(session) is True


def test_master_rebuild_reports_failure_without_raising(tmp_path, monkeypatch):
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "preview_root", lambda: Path(tmp_path))
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist", _no_warm_head
    )
    manager = preview_session.PreviewManager()
    monkeypatch.setattr(preview_session, "_manager", manager)
    session_id = "a1" * 8
    with manager._lock:
        manager._sessions[session_id] = preview_session.PreviewSession(
            session_id=session_id,
            vod_url="https://www.twitch.tv/videos/999",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=Path(tmp_path) / session_id,
            kind="hls",
        )

    def boom(*_a, **_k):
        raise RuntimeError("upstream resolve down")

    monkeypatch.setattr(preview_session, "resolve_stream_info", boom)

    # The route turns False into a retryable 503; the rebuild itself must never
    # raise, or the request becomes a 500.
    assert preview_session.rebuild_session_master(session_id) is False
    assert manager.peek_session(session_id).recovery_error.startswith("RuntimeError")


def test_ready_means_the_master_route_answers_200(tmp_path, monkeypatch):
    """The predicate and the route must agree, in ONE test (gate-doubt 2026-11-09).

    `playlist_ready=true` is what makes the client attach a player instead of
    showing a spinner; `GET master.m3u8` is what proves that attach can paint.
    The clip defect lived exactly in the gap — the predicate said True while the
    route answered 404 on a session whose warm head had aged out. Pinning the
    predicate alone leaves that gap re-openable: nothing fails if the route
    starts refusing a session the predicate calls ready. So the assertion is the
    request the client actually makes, with its status.
    """
    from services.preview import hls as preview_hls
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "preview_root", lambda: Path(tmp_path))
    monkeypatch.setattr(
        "services.preview.vod_head.warmed_media_playlist",
        lambda *_a, **_k: ("https://cdn.example/media.m3u8", 800_000),
    )
    manager = preview_session.PreviewManager()
    monkeypatch.setattr(preview_session, "_manager", manager)
    monkeypatch.setattr(preview_hls, "get_session", manager.get_session)
    session_id = "b2" * 8
    with manager._lock:
        manager._sessions[session_id] = preview_session.PreviewSession(
            session_id=session_id,
            vod_url="https://www.twitch.tv/videos/321",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=Path(tmp_path) / session_id,
            kind="hls",
            prefer_height=360,
        )
    session = manager.get_session(session_id)

    assert preview_session.preview_playlist_ready(session) is True, (
        "precondition: the predicate must call this session ready"
    )
    body, ctype, _headers, status = preview_hls.proxy_master(session_id)
    assert status == 200, "a session called ready must serve its master"
    assert ctype == "application/vnd.apple.mpegurl"
    assert body.lstrip().startswith(b"#EXTM3U")
