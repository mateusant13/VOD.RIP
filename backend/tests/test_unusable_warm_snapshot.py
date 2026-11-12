"""A session that cannot serve `master.m3u8` is refused, not registered.

MEASURED DEFECT (2026-11-09, gate run against the live API): 7 of 8 warm
YouTube rows measured `first_frame=none` in 20 s. The click answered
`POST /api/preview/session` 200 and the session resolved
(`extract_source=innertube_anonymous_360p`), but `kind=hls` with an empty
`entry_url` and no custom master, so every `master.m3u8` answered
`404 {"detail":"Preview session has no upstream master yet"}` and the popup
showed a black panel forever. The snapshot was fast and unplayable.

The predicate is the same one `hls.proxy_master` raises on, plus the
synthetic window-HLS master it can build.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services.preview.session import PreviewManager, UnservableSession  # noqa: E402
from services.preview.warm import _SESSION_SNAPSHOT, _put_session_snapshot  # noqa: E402

VID = "LSfGpKm0Fr4"
URL = f"https://www.youtube.com/watch?v={VID}"

SNAPSHOT = {
    "session_id": "deadbeefcafe0001",
    "cache_dir": str(pathlib.Path("tmp") / "unusable-snapshot-cache"),
    "master_url": "/api/preview/hls/deadbeefcafe0001/master.m3u8",
    "entry_url": "",
    "platform": "YouTube",
    "http_headers": {},
    "allowed_hosts": [],
    "kind": "hls",
    "custom_master": None,
    "variant_muxed": {},
    "variant_entries": [],
    "vod_duration": 613.0,
}


def _drop_snapshot() -> None:
    with pytest.MonkeyPatch.context():
        for key in [k for k in _SESSION_SNAPSHOT if k[0] == VID]:
            _SESSION_SNAPSHOT.pop(key, None)


def test_a_snapshot_with_no_upstream_master_is_refused_and_dropped() -> None:
    _drop_snapshot()
    _put_session_snapshot(VID, 360, dict(SNAPSHOT))
    try:
        with pytest.raises(UnservableSession):
            PreviewManager()._reuse_youtube_snapshot(
                URL, 0.0, 0.0, 360, dict(SNAPSHOT), anonymous=False
            )
        assert (VID, 360) not in _SESSION_SNAPSHOT, (
            "the refused snapshot must be dropped so the next warm rebuilds one "
            "that can serve a master"
        )
    finally:
        _drop_snapshot()


def test_the_servability_predicate_spares_a_session_that_can_serve() -> None:
    """Positive control, without a network hop: the predicate is the route's own.

    A `kind=hls` session with any of the three resources `hls.proxy_master` can
    serve must never be refused.
    """
    from services.preview.session import PreviewSession, _servability_error

    def _session(**kw):
        return PreviewSession(
            session_id="abcdef0123456789",
            vod_url=URL,
            master_url="/api/preview/hls/abcdef0123456789/master.m3u8",
            entry_url=kw.get("entry_url", ""),
            platform="YouTube",
            http_headers={},
            allowed_hosts=set(),
            cache_dir=pathlib.Path("tmp") / "servability-cache",
            kind="hls",
        )

    assert _servability_error(_session()) , "empty entry and no custom master cannot serve"
    entry = _session(entry_url="https://manifest.googlevideo.com/api/manifest/hls_variant/x/index.m3u8")
    assert _servability_error(entry) == ""
    custom = _session()
    custom.custom_master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n/api/preview/hls/x/v/360.m3u8"
    assert _servability_error(custom) == ""
    window = _session()
    window.dash_window_hls = True
    assert _servability_error(window) == ""
    progressive = _session()
    progressive.kind = "progressive"
    assert _servability_error(progressive) == ""


def _isolate(monkeypatch) -> None:
    """No snapshot, no leader resolve, no registration side effects: pure decision."""
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "_get_session_snapshot", lambda vid, height: None)
    monkeypatch.setattr(
        preview_session, "_get_session_snapshot_closest", lambda vid, height: None
    )
    monkeypatch.setattr(
        preview_session,
        "_resolve_and_cache_youtube_snapshot",
        lambda url, prefer_height=360: None,
    )
    monkeypatch.setattr(PreviewManager, "_persist_sessions", lambda self: None, raising=False)
    monkeypatch.setattr(
        preview_session,
        "_finalize_youtube_session",
        lambda session, crop_start=0.0, defer_warm=False: session,
    )


def test_a_cold_resolve_with_no_entry_and_no_warm_head_is_refused(monkeypatch) -> None:
    """The third way a dead session was born: entry_url was set to the VOD PAGE.

    Measured 2026-11-09: a resolve that picked nothing fell into the "warm
    session" branch, was handed the watch URL as its entry, and `proxy_master`
    then proxied that HTML page — the census measured the 404 for 4 of 10 rows.
    The branch now requires a warmed head on disk.
    """
    from services.preview import session as preview_session
    from services.preview import vod_head

    _isolate(monkeypatch)
    monkeypatch.setattr(
        preview_session,
        "resolve_stream_info",
        lambda url, prefer_height=360, origin="user", **kwargs: (
            "", {}, "YouTube", [], "hls", None
        ),
    )
    monkeypatch.setattr(vod_head, "warmed_media_playlist", lambda url, platform="": None)
    manager = PreviewManager()
    with pytest.raises((UnservableSession, PermissionError)):
        manager.create_session(URL, prefer_height=360)
    assert not [
        s for s in manager._sessions.values() if s.vod_url == URL  # noqa: SLF001
    ], "a session that cannot serve a master must not reach the registry"
