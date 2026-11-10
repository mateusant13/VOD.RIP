"""The persisted upstream-gone verdict for a VOD (videos.vod_unavailable_at).

The defect this pins (measured 2026-11-10): Twitch VOD 2883275549 was still
listed and still clickable after Twitch removed it; every click paid 9.0 s of
resolve (24.8 s with the capped boot) to learn the same verdict, and `videos`
recorded nothing (its `status` was the constant 'known' across 20 613 rows).

Each arm below binds one half of that: the stamp, its freshness window (the
decision), its release, and the two shapes that must never be marked (an
unknown URL, a transient 503).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services import archive_db, vod_availability

VOD_URL = "https://www.twitch.tv/videos/2883275549"
VID = "2883275549"


def _seed(video_id: str = VID) -> None:
    now = datetime.now(timezone.utc).isoformat()
    archive_db.execute(
        "INSERT OR REPLACE INTO videos "
        "(platform, video_id, channel, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("twitch", video_id, "someone", "a vod", now, now),
    )


def test_columns_are_additive_and_migration_is_idempotent():
    """The migration runs on every open; a second call must be a no-op and the
    columns must exist on the live schema."""
    conn = archive_db.get_conn()
    archive_db._ensure_vod_unavailable_columns(conn)
    archive_db._ensure_vod_unavailable_columns(conn)  # idempotent
    cols = {r[1] for r in archive_db.query("PRAGMA table_info(videos)")}
    assert {"vod_unavailable_at", "vod_unavailable_reason"} <= cols


def test_a_proved_verdict_is_read_back_with_its_reason():
    _seed()
    vod_availability.remember_gone(VOD_URL, "TwitchVodUnavailable: no playable source")
    assert vod_availability.fresh_verdict(VOD_URL) == "TwitchVodUnavailable: no playable source"
    # and it is ON THE ROW, not in a process-local cache
    assert archive_db.vod_unavailable("twitch", VID)[1] == "TwitchVodUnavailable: no playable source"


def test_a_stale_verdict_is_not_trusted():
    """The window is the guard against a transient fault becoming permanent:
    just inside the TTL refuses, past it the resolve runs again."""
    _seed()
    vod_availability.remember_gone(VOD_URL, "gone")
    fresh = vod_availability.fresh_verdict(VOD_URL)
    assert fresh is not None

    old = (datetime.now(timezone.utc) - timedelta(seconds=vod_availability.FRESH_S + 60)).isoformat()
    archive_db.execute(
        "UPDATE videos SET vod_unavailable_at = ? WHERE platform='twitch' AND video_id = ?",
        (old, VID),
    )
    assert vod_availability.fresh_verdict(VOD_URL) is None


def test_a_successful_resolve_releases_the_verdict():
    _seed()
    vod_availability.remember_gone(VOD_URL, "gone")
    vod_availability.forget(VOD_URL)
    assert vod_availability.fresh_verdict(VOD_URL) is None
    assert archive_db.vod_unavailable("twitch", VID) == (None, None)


def test_an_unparseable_url_can_never_be_marked():
    """Negative control: a channel page has no (platform, video_id), so the
    write is a no-op instead of a row-less UPDATE against the wrong row."""
    vod_availability.remember_gone("https://www.twitch.tv/somechannel", "gone")
    assert vod_availability.fresh_verdict("https://www.twitch.tv/somechannel") is None
    # and a VOD that has no row at all simply answers "no verdict"
    vod_availability.remember_gone("https://www.twitch.tv/videos/999999999", "gone")
    assert vod_availability.fresh_verdict("https://www.twitch.tv/videos/999999999") is None


def test_the_resolve_thread_marks_a_terminal_failure(monkeypatch):
    """The writer: a deferred resolve that fails terminally marks the row even
    though the POST already answered (that is where the verdict is born)."""
    from types import SimpleNamespace

    from services.preview import session as sess
    from services.twitch_gql_service import TwitchVodUnavailable

    class _ManagerRaises:
        def create_session(self, *a, **k):
            raise TwitchVodUnavailable("Twitch reports no playable source")

    monkeypatch.setattr(sess, "_manager", _ManagerRaises())
    _seed()
    shell = SimpleNamespace(
        session_id="t-terminal", resolve_error="", resolve_exc=None,
        mux_status="", resolving=True,
    )
    sess._resolve_pending_session(shell, VOD_URL, 0.0, 0.0, 360)

    assert shell.resolve_exc is not None  # the failure itself is unchanged
    assert vod_availability.fresh_verdict(VOD_URL) == shell.resolve_error


def test_a_transient_failure_is_never_remembered(monkeypatch):
    """The other half of the writer: a gate/network failure must never write the
    marker, or a playable VOD is hidden for the whole window."""
    from types import SimpleNamespace

    from services.preview import session as sess

    class _ManagerTransient:
        def create_session(self, *a, **k):
            raise RuntimeError("kick gate armed, retry later")

    monkeypatch.setattr(sess, "_manager", _ManagerTransient())
    _seed()
    shell = SimpleNamespace(
        session_id="t-transient", resolve_error="", resolve_exc=None,
        mux_status="", resolving=True,
    )
    sess._resolve_pending_session(shell, VOD_URL, 0.0, 0.0, 360)

    assert shell.resolve_exc is not None
    assert vod_availability.fresh_verdict(VOD_URL) is None


def test_the_route_refuses_with_the_stored_verdict_before_any_resolve(monkeypatch):
    """The click path: a fresh marker answers 404 carrying the STORED reason
    (which is what proves the guard answered, not the resolver), and the
    resolver is never reached."""
    from fastapi import HTTPException
    import routers.preview as preview_router
    from models.schemas import PreviewSessionCreateRequest

    def _must_not_resolve(*a, **k):
        raise AssertionError("the resolver was reached despite a fresh gone-verdict")

    monkeypatch.setattr(preview_router, "create_session_pending", _must_not_resolve)

    _seed()
    vod_availability.remember_gone(VOD_URL, "This VOD was removed upstream")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            preview_router.preview_create_session(
                PreviewSessionCreateRequest(url=VOD_URL, crop_start=0.0, crop_end=0.0)
            )
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "This VOD was removed upstream"


def test_without_the_guard_the_same_click_reaches_the_resolver(monkeypatch):
    """RED control for the arm above: with the verdict disabled the identical
    click goes into the resolve, whose failure the route dresses as its generic
    500. Without this pair the 404 above could be coming from anywhere."""
    from fastapi import HTTPException
    import routers.preview as preview_router
    from models.schemas import PreviewSessionCreateRequest

    def _resolver_reached(*a, **k):
        raise RuntimeError("resolver reached")

    monkeypatch.setattr(preview_router, "create_session_pending", _resolver_reached)
    monkeypatch.setattr(vod_availability, "fresh_verdict", lambda url: None)
    # The route's generic handler classifies failures with a playability probe
    # (network). Keep this arm deterministic: the point is only that the click
    # REACHED the resolver and got the generic answer, not what upstream said.
    monkeypatch.setattr(
        preview_router, "youtube_error_response",
        lambda exc, **k: (500, "Preview failed — try again."),
    )

    _seed()
    vod_availability.remember_gone(VOD_URL, "This VOD was removed upstream")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            preview_router.preview_create_session(
                PreviewSessionCreateRequest(url=VOD_URL, crop_start=0.0, crop_end=0.0)
            )
        )
    # Reaching the resolver is what proves the guard is the thing answering above:
    # the route's generic handler turns that failure into its "try again" 500,
    # never into the stored reason.
    assert exc.value.status_code == 500
    assert exc.value.detail != "This VOD was removed upstream"
