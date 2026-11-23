"""Preview extract races fallbacks instead of long sequential chains."""

from unittest.mock import patch

from services.ytdlp_hls import (
    _PREVIEW_EXTRACT_MAX_WALL_SEC,
    _PREVIEW_EXTRACT_RACE_SEC,
    _youtube_extract_preview_race,
    _youtube_info_playable,
)


def test_preview_race_returns_first_playable():
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    opts = {"_youtube_session": None, "socket_timeout": 3}
    # `_wins` proves an InnerTube answer before letting it win the race (see the
    # 403 test below), and the proof needs a MUXED format to point at: a format
    # with both codecs, on a host that carries no signature requirement.
    playable = {
        "formats": [
            {
                "url": "https://x/v.mp4",
                "protocol": "https",
                "height": 720,
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.64001F",
            },
        ],
    }

    def slow_inn(*_a, **_kw):
        # `side_effect` hands the mock's arguments through: `_inn` calls
        # `_try_innertube_info(url, session=..., allow_session_refresh=...,
        # preview_fast=True)`, so a zero-argument stand-in raises TypeError and
        # the lane silently vanishes, leaving this test to pass through the
        # yt-dlp lane alone - which is not what it claims to check.
        import time
        time.sleep(0.3)
        return playable

    def fast_bare():
        return playable

    # WARM FIRST. The first call in a process pays the yt_dlp import and the
    # race pool construction (4-6 s on a loaded box), which is a cold-start cost
    # this test is not about - measuring it against a 5.5 s race budget made the
    # assertion a lie about the code.
    for _ in range(2):
        with patch("services.ytdlp_hls._try_innertube_info", return_value=playable):
            with patch("services.ytdlp_hls._extract_hls_info_quiet", return_value=None):
                _youtube_extract_preview_race(url, opts)
    with patch("services.ytdlp_hls._try_innertube_info", side_effect=slow_inn):
        with patch("services.ytdlp_hls._extract_hls_info_quiet") as ydl:
            ydl.side_effect = [None, playable]
            t0 = __import__("time").monotonic()
            info = _youtube_extract_preview_race(url, opts)
            elapsed = __import__("time").monotonic() - t0

    assert info is not None
    assert _youtube_info_playable(info)
    assert elapsed < _PREVIEW_EXTRACT_RACE_SEC
    # The lane that answered first WINS: the 0.3 s answer must beat the yt-dlp
    # lane, and it may only beat it because it was PROVEN (the proof is what
    # lets an unsigned InnerTube answer pre-empt a signed one).
    assert info is playable, "the first playable answer must be the winner"
    assert info.get("_preview_serves") is True, "the winner must carry its proof"
    assert ydl.call_count <= 1, "the losing lane must not be re-run"


def test_preview_race_budget_constants():
    assert _PREVIEW_EXTRACT_RACE_SEC <= _PREVIEW_EXTRACT_MAX_WALL_SEC


def test_race_refuses_an_innertube_win_whose_url_does_not_serve():
    """A 403 winner CANCELS the yt-dlp lane; the click then never paints.

    Measured 2026-10-31: the race was won by an unsigned ``c=ANDROID_VR`` URL with
    no ``n=`` while the yt-dlp lane (``c=WEB&n=...``, 206) was still running and
    got cancelled - the preview opened in ~600 ms and sat at readyState 0 with one
    403 in the log. The winner now has to PROVE itself with one range request.
    """
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    opts = {"_youtube_session": None, "socket_timeout": 3}
    unsigned = {
        "formats": [
            {"url": "https://x/dead.mp4", "protocol": "https", "height": 360,
             "acodec": "mp4a.40.2", "vcodec": "avc1"},
        ],
        "_preview_audio_format": {"url": "https://x/a.m4a"},
    }
    signed = {
        "formats": [
            {"url": "https://x/live.mp4", "protocol": "https", "height": 360,
             "acodec": "mp4a.40.2", "vcodec": "avc1"},
        ],
        "_preview_audio_format": {"url": "https://x/a.m4a"},
    }

    def serves(info):
        # only the yt-dlp-minted answer is fetchable
        return (info["formats"][0]["url"] == signed["formats"][0]["url"])

    with patch("services.ytdlp_hls._try_innertube_info", return_value=unsigned):
        with patch(
            "services.youtube_innertube.anon_answer_serves_bytes",
            side_effect=serves,
        ):
            with patch("services.ytdlp_hls._extract_hls_info_quiet") as ydl:
                ydl.side_effect = [None, signed]
                info = _youtube_extract_preview_race(url, opts)

    assert info is signed, "the dead innertube answer must not win the race"


def _muxed(height: int) -> dict:
    return {
        "url": f"https://x/{height}.mp4",
        "protocol": "https",
        "height": height,
        "acodec": "mp4a.40.2",
        "vcodec": "avc1.64001F",
    }


def test_single_rung_answer_wins_on_the_click_grace_not_the_ladder():
    """MEASURED 2026-11-20 (owner's larokashi clicks): a PROVEN muxed 360 answer
    was in hand at 2.0 s, the session was created in 372 ms, and the picture came
    at 35.9 s because `_wins` holds a single-rung answer until the quality ladder
    lands. A person's click may hold it only for the grace window; a background
    warm keeps the old rule."""
    import time as _t

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    opts = {"_youtube_session": None, "socket_timeout": 3, "cookiefile": "c.jar"}
    single = {"formats": [_muxed(360)]}
    ladder = {"formats": [_muxed(360), _muxed(720)]}

    def slow_ydl(*_a, **_kw):
        _t.sleep(3.0)  # the ladder never lands inside the grace window
        return ladder

    # WARM FIRST (pool construction + yt_dlp import are not what this checks).
    for _ in range(2):
        with patch("services.ytdlp_hls._try_innertube_info", return_value={"formats": [_muxed(360), _muxed(720)]}):
            with patch("services.ytdlp_hls._extract_hls_info_quiet", return_value=None):
                _youtube_extract_preview_race(url, opts)

    with patch("services.ytdlp_hls._try_innertube_info", return_value=dict(single)):
        with patch("services.youtube_innertube.anon_answer_serves_bytes", return_value=True):
            with patch("services.ytdlp_hls._extract_hls_info_quiet", side_effect=slow_ydl):
                t0 = _t.monotonic()
                info = _youtube_extract_preview_race(
                    url, opts, interactive=True, single_rung_grace_sec=0.3
                )
                elapsed = _t.monotonic() - t0

    assert info is not None, "a proven single-rung answer must paint, not spin"
    assert info.get("_preview_serves") is True
    assert info.get("_preview_partial") is True, (
        "a grace-won answer is PARTIAL: it must not become the canonical cached resolve"
    )
    assert elapsed < 2.0, f"click must be answered by the grace window, took {elapsed:.2f}s"


def test_background_warm_still_holds_a_single_rung_answer():
    import time as _t

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    opts = {"_youtube_session": None, "socket_timeout": 3, "cookiefile": "c.jar"}
    single = {"formats": [_muxed(360)]}
    ladder = {"formats": [_muxed(360), _muxed(720)]}

    def slow_ydl(*_a, **_kw):
        _t.sleep(1.2)
        return ladder

    for _ in range(2):
        with patch("services.ytdlp_hls._try_innertube_info", return_value={"formats": [_muxed(360), _muxed(720)]}):
            with patch("services.ytdlp_hls._extract_hls_info_quiet", return_value=None):
                _youtube_extract_preview_race(url, opts)

    with patch("services.ytdlp_hls._try_innertube_info", return_value=dict(single)):
        with patch("services.youtube_innertube.anon_answer_serves_bytes", return_value=True):
            with patch("services.ytdlp_hls._extract_hls_info_quiet", side_effect=slow_ydl):
                info = _youtube_extract_preview_race(
                    url, opts, interactive=False, single_rung_grace_sec=0.3
                )

    assert info is not None
    assert not info.get("_preview_partial"), (
        "a background warm must keep waiting for the ladder - nothing is waiting on it"
    )
    assert len({f["height"] for f in info["formats"]}) >= 2, "the warm must get the full ladder"
