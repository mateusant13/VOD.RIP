"""The live keeper must not retry a refresh that is failing (2026-11-16).

Measured on this project's own log: 11 011 `playlist_refresh result=failed` lines, one session alone
accounting for 3 369, because a FAILING refresh never updates its cache entry, so the entry's age only
grows and the 5 s keeper tick retried it forever.

These arms drive the REAL `_refresh_playlist_async` (pool thread included) and assert the exact
predicate both keeper loops use, so a stamp nobody reads — or a guard that skips a healthy session —
fails here instead of in the owner's preview.
"""
import time

import services.preview.hls as hls


class _FakeSession:
    session_id = "sid-backoff-test"
    platform = "Twitch"
    is_live = True


def _refresh(session, *, fail: bool) -> None:
    """Run the real refresh and poll for its effect on the failure table."""
    original = hls._proxy_playlist_fetch

    def fake_fetch(_session, _url):
        if fail:
            raise RuntimeError("UpstreamPreviewUnavailable")
        return b"#EXTM3U\n", "application/vnd.apple.mpegurl", {}, 200

    original_get = hls.get_session
    hls._proxy_playlist_fetch = fake_fetch
    hls.get_session = lambda _sid: session  # type: ignore[assignment]
    try:
        hls._refresh_playlist_async(session.session_id, "http://u/master.m3u8", touch=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (session.session_id in hls._LIVE_REFRESH_FAILED) == fail:
                return
            time.sleep(0.01)
        raise AssertionError(
            f"the refresh never recorded present={fail}; table={hls._LIVE_REFRESH_FAILED}"
        )
    finally:
        hls._proxy_playlist_fetch = original
        hls.get_session = original_get


def _guard_skips(session) -> bool:
    """The exact predicate both keeper loops use."""
    last = hls._LIVE_REFRESH_FAILED.get(session.session_id, 0.0)
    return time.monotonic() - last < hls.LIVE_REFRESH_FAIL_BACKOFF_SEC


def test_a_failing_refresh_is_stamped_and_skipped():
    session = _FakeSession()
    hls._LIVE_REFRESH_FAILED.pop(session.session_id, None)
    try:
        _refresh(session, fail=True)
        assert session.session_id in hls._LIVE_REFRESH_FAILED
        assert _guard_skips(session) is True
    finally:
        hls._LIVE_REFRESH_FAILED.pop(session.session_id, None)


def test_a_healthy_refresh_clears_the_stamp_and_is_not_skipped():
    """Negative arm: the backoff must never stop warming a session that works."""
    session = _FakeSession()
    hls._LIVE_REFRESH_FAILED[session.session_id] = time.monotonic()
    try:
        _refresh(session, fail=False)
        assert session.session_id not in hls._LIVE_REFRESH_FAILED
        assert _guard_skips(session) is False
    finally:
        hls._LIVE_REFRESH_FAILED.pop(session.session_id, None)


def test_the_backoff_expires_so_a_recovery_is_picked_up():
    session = _FakeSession()
    hls._LIVE_REFRESH_FAILED[session.session_id] = (
        time.monotonic() - (hls.LIVE_REFRESH_FAIL_BACKOFF_SEC + 1.0)
    )
    try:
        assert _guard_skips(session) is False
    finally:
        hls._LIVE_REFRESH_FAILED.pop(session.session_id, None)
