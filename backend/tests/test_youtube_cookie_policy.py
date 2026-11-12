"""YouTube cookie + format policy — manual auth only on hot path.

These arms pin a POLICY, so they must start from an empty cookie environment. They
did not, and a full run exposed it (2026-11-08, 3 215 passed / 3 failed): the two
arms below failed only in company, with the whole youtube family green (278 passed).
`apply_ytdlp_cookie_opts` first asks `find_fresh_cookie_cache()`, which scans the
REAL appdata cache dir and then the bridge export, so a cookie file left by an
earlier test made it pop `cookiesfrombrowser` (KeyError) — and
`youtube_session_from_values` falls back to `_bridge_youtube_session()`, so stored
bridge cookies made the anonymous arm report `anonymous is False`. Both are product
behaviour and both are the wrong input for a policy test.
"""
import pytest
from unittest.mock import MagicMock, patch

from services.youtube_session import apply_ytdlp_cookie_opts, youtube_session_from_values
from services.youtube_session import YouTubeSession


@pytest.fixture(autouse=True)
def _empty_cookie_environment(tmp_path, monkeypatch):
    """No appdata cookie cache and no bridge cookies: only what the arm sets."""
    from services import youtube_auth, youtube_session

    monkeypatch.setattr(youtube_auth, "_cookie_cache_dir", lambda: tmp_path / "no-cache")
    # The scan also falls back to the BRIDGE export ("Falls back to the bridge
    # export ... when no browser cache is fresh"), so an empty cache dir alone
    # still let a cookie path through: measured in the next full run, the
    # KeyError came back. The lookup itself is what must answer "nothing".
    monkeypatch.setattr(youtube_auth, "find_fresh_cookie_cache", lambda: None)
    monkeypatch.setattr(youtube_session, "_bridge_youtube_session", lambda: None)


def test_auto_auth_tries_browser_before_anonymous():
    with patch(
        "services.youtube_auth.load_best_browser_session",
        return_value=(None, None, None),
    ) as load:
        s = youtube_session_from_values(auto_auth=True)
    load.assert_called_once_with(None, True)
    assert s.anonymous is True


def test_manual_browser_loads_once():
    with patch(
        "services.youtube_auth.load_best_browser_session",
        return_value=("chrome", "YSC=x", MagicMock()),
    ) as load:
        s = youtube_session_from_values(cookies_from_browser="chrome", auto_auth=True)
    load.assert_called_once_with("chrome", False)
    assert s.cookies_from_browser == "chrome"


def test_apply_ytdlp_cookie_opts_skips_auto_browser():
    opts: dict = {}
    session = YouTubeSession()
    apply_ytdlp_cookie_opts(opts, session, auto_auth=True)
    assert "cookiesfrombrowser" not in opts


def test_apply_ytdlp_cookie_opts_explicit_browser():
    opts: dict = {}
    session = YouTubeSession(cookies_from_browser="edge")
    apply_ytdlp_cookie_opts(opts, session, auto_auth=True)
    assert opts["cookiesfrombrowser"] == ("edge",)


def test_find_media_format_progressive_fallback():
    from services.ytdlp_hls import _find_media_format

    info = {
        "formats": [
            {
                "url": "https://cdn.example/v.mp4",
                "protocol": "https",
                "height": 720,
                "vcodec": "avc1",
                "acodec": "mp4a",
            },
        ],
    }
    fmt = _find_media_format(info)
    assert fmt["height"] == 720
