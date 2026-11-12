"""`/status` reports the kind the session has NOW, not the one it was created with.

Measured defect (2026-11-01, card arm on a DASH-only YouTube VOD): the create
body said `kind=hls` and the backend promoted the session to `progressive` a
second later (`_try_fallback_from_window_hls`). The client had already bound
hls.js to the window master, which answered 409 for 22 s and never played —
while the same session was serving a playable progressive MP4. The session's
kind is not a constant, so the poll the client already makes has to carry it;
without that field the card had no way to notice the flip.

These tests pin the field and the flip, at the payload the route returns.
"""
from __future__ import annotations

import os
import secrets
import tempfile
from pathlib import Path

os.environ.setdefault(
    "VODRIP_ARCHIVE_DB",
    str(Path(tempfile.mkdtemp(prefix="preview-kind-")) / "archive.db"),
)
os.environ.setdefault("VODRIP_APP_DATA", str(Path(tempfile.mkdtemp(prefix="preview-kind-app-"))))
os.environ.setdefault("VODRIP_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="preview-kind-data-"))))

from services.preview import session as preview_session  # noqa: E402
from services.preview.session import PreviewSession, preview_session_mux_status  # noqa: E402


def _register(monkeypatch, kind: str) -> PreviewSession:
    sid = secrets.token_hex(8)
    cache_dir = Path(tempfile.gettempdir()) / "vodrip-preview-kind" / sid
    cache_dir.mkdir(parents=True, exist_ok=True)
    session = PreviewSession(
        session_id=sid,
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        master_url=f"/api/preview/hls/{sid}/master.m3u8",
        entry_url="https://x/p.mp4",
        platform="YouTube",
        cache_dir=cache_dir,
        kind=kind,
    )
    monkeypatch.setattr(preview_session, "get_session", lambda sid_: session)
    monkeypatch.setattr(preview_session, "peek_session", lambda sid_: session)
    return session


def test_status_carries_the_playback_kind(monkeypatch):
    _register(monkeypatch, "hls")
    status = preview_session_mux_status("whatever")
    assert status["kind"] == "hls", status


def test_status_kind_follows_the_session_after_a_flip(monkeypatch):
    """The whole point: a created-as-HLS session that became progressive says so."""
    session = _register(monkeypatch, "hls")
    assert preview_session_mux_status("whatever")["kind"] == "hls"
    session.kind = "progressive"
    assert preview_session_mux_status("whatever")["kind"] == "progressive"
