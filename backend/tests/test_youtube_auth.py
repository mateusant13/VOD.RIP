"""YouTube auth — browser cookies only, no WPC."""
from unittest.mock import MagicMock, patch

from services.youtube_auth import (
    auth_status,
    pot_minting_enabled,
    resolve_youtube_browser,
    strengthen_youtube_session,
)


def test_resolve_youtube_browser_manual():
    assert resolve_youtube_browser("chrome", False) == "chrome"


def test_pot_minting_enabled_default():
    """POT minting is the fallback when browser cookies are unavailable."""
    assert pot_minting_enabled() is True
    assert auth_status(True)["pot_auto_available"] is True


def test_strengthen_reads_browser_cookies():
    from services.youtube_session import YouTubeSession

    session = YouTubeSession(cookies_from_browser="edge")
    with patch(
        "services.youtube_auth.browser_cookie_session",
        return_value=("YSC=x", MagicMock()),
    ):
        strong = strengthen_youtube_session(session, "vid", auto_auth=True)
    assert strong.cookie_header == "YSC=x"


def test_a_stale_cookie_entry_is_served_and_refreshed_behind_the_click():
    """The profile walk must never be paid by the request that clicks preview.

    Profiled 2026-11-05: `extract_cookies_from_browser` walks every candidate
    profile (19 `_find_files`, 31 190 `os._walk` entries) and the live resolve
    asked up to 4 browsers in a row - 5.5 s of a 10.6 s cold resolve with no log
    line. A stale entry is a valid cookie, so it is returned at once and ONE
    background thread re-extracts (deduplicated per browser).
    """
    import threading
    import time

    from services import youtube_auth as A

    A._BROWSER_CACHE.clear()
    A._BROWSER_REFRESHING.clear()
    A._BROWSER_FAIL_UNTIL.clear()
    stale_session = MagicMock()
    A._BROWSER_CACHE["edge"] = (
        time.time() - A._BROWSER_CACHE_TTL_SEC - 60,
        "YSC=stale",
        stale_session,
    )

    started = []
    finish = threading.Event()

    def fake_extract(name):
        started.append(name)
        finish.wait(5)
        return "YSC=fresh", MagicMock()

    with patch("services.youtube_auth._extract_browser_cookies", side_effect=fake_extract):
        t0 = time.monotonic()
        header, http = A.browser_cookie_session("edge")
        elapsed = time.monotonic() - t0

    assert header == "YSC=stale" and http is stale_session
    assert elapsed < 0.5, f"the click waited {elapsed:.2f}s for a cookie refresh"
    assert started == ["edge"], "the refresh did not start"

    # A second caller while the refresh runs must not start a second walk.
    with patch("services.youtube_auth._extract_browser_cookies", side_effect=fake_extract):
        A.browser_cookie_session("edge")
    assert started == ["edge"], "two clicks walked the profile directory twice"

    finish.set()
    for _ in range(100):
        if "edge" not in A._BROWSER_REFRESHING:
            break
        time.sleep(0.02)
    assert "edge" not in A._BROWSER_REFRESHING
