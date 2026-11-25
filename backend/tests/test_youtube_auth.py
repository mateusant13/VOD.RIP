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


def test_a_stale_cookie_entry_is_served_and_refreshed_behind_the_click(monkeypatch):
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
    # Hermetic: this test is about the CACHED entry, so the project's own cookie
    # store must not answer first. MEASURED 2026-11-25 in a full warm slice: the
    # real store returned this box's live browser cookies and the assertion
    # compared them to the injected stale header ("APISID=... == 'YSC=stale'"),
    # which is also how a real credential ended up in test output.
    from services import cookie_store

    monkeypatch.setattr(cookie_store, "pull_netscape", lambda platform: "")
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
        # The patch is process-wide: background resolves may walk OTHER
        # browsers. Only the browser under test is the click's critical path.
        if name == "edge":
            finish.wait(5)
        return "YSC=fresh", MagicMock()

    with patch("services.youtube_auth._extract_browser_cookies", side_effect=fake_extract):
        t0 = time.monotonic()
        header, http = A.browser_cookie_session("edge")
        elapsed = time.monotonic() - t0

    assert header == "YSC=stale" and http is stale_session
    assert elapsed < 0.5, f"the click waited {elapsed:.2f}s for a cookie refresh"
    assert [n for n in started if n == "edge"] == ["edge"], "the refresh did not start"

    # A second caller while the refresh runs must not start a second walk.
    with patch("services.youtube_auth._extract_browser_cookies", side_effect=fake_extract):
        A.browser_cookie_session("edge")
    assert [n for n in started if n == "edge"] == ["edge"], "two clicks walked the profile directory twice"

    finish.set()
    for _ in range(100):
        if "edge" not in A._BROWSER_REFRESHING:
            break
        time.sleep(0.02)
    assert "edge" not in A._BROWSER_REFRESHING


def test_a_populated_store_never_walks_the_browser_trees(monkeypatch):
    """The boot warm must not walk Chrome's tree for a v10 key.

    MEASURED 2026-11-16: a py-spy dump caught `live-transport-warm` inside
    `yt_dlp/cookies.py` `_get_windows_v10_key` -> `_find_files` -> `os._walk` —
    291 790 read ops in 0.3 s — to build a header this project's own store held.
    """
    from services import cookie_store, youtube_auth

    monkeypatch.setattr(
        cookie_store, "pull_netscape",
        lambda platform: "# Netscape HTTP Cookie File\n"
                         ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tstore-sid\n",
    )
    import yt_dlp.cookies as yt_cookies

    def _no_walk(*a, **kw):
        raise AssertionError("yt-dlp walked the browser tree with the store populated")

    monkeypatch.setattr(yt_cookies, "extract_cookies_from_browser", _no_walk)
    youtube_auth._BROWSER_CACHE.clear()
    header, http = youtube_auth.browser_cookie_session("chrome")
    assert header == "SID=store-sid"
    assert http.cookies.get("SID") == "store-sid"


def test_an_empty_store_still_falls_back_to_the_browser(monkeypatch):
    """The fast path is not a replacement: a fresh install has no rows."""
    from services import cookie_store, youtube_auth

    monkeypatch.setattr(cookie_store, "pull_netscape", lambda platform: "")
    assert youtube_auth._store_cookie_header() is None
