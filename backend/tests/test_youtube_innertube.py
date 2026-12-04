"""InnerTube fast-path helpers."""
import pytest
from unittest.mock import MagicMock, patch

from services.youtube_innertube import (
    _classify_http,
    _classify_playability,
    _CLIENT_PROFILES,
    _created_at_from_player_data,
    _enrich_client_context,
    _is_auto_dubbed_audio,
    _pick_best_audio_format,
    extract_video_id,
    innertube_extract_info,
    innertube_last_playability,
    _parse_hls_variants,
    _record_playability,
)
from services.youtube_session import YouTubeSession


@pytest.fixture(autouse=True)
def _no_governor_pacing():
    """Drop the rate governor's real-time wait to zero for this module.

    Same neutralisation test_rl_counter.py applies to the Twitch/Kick legs:
    innertube_extract_info paces a background extract against the learned
    YouTube budget and can sleep up to rate_budget.MAX_AUTO_WAIT_S. None of
    these tests assert on pacing, and a client race that goes dry mid-suite
    would otherwise add real wall-clock for nothing.

    Only the wait is neutralised — ``_governor_admit()`` still meters every
    /player POST, so the budget is exercised exactly as it is in production.
    The patch targets the source module because youtube_innertube imports
    MAX_AUTO_WAIT_S lazily, inside the function, at call time.
    """
    from services import rate_budget

    saved = rate_budget.MAX_AUTO_WAIT_S
    rate_budget.MAX_AUTO_WAIT_S = 0.0
    yield
    rate_budget.MAX_AUTO_WAIT_S = saved


def test_enrich_client_context_drops_forced_locale():
    ctx = _enrich_client_context({"hl": "en", "gl": "US", "clientName": "WEB"}, "WEB")
    assert "hl" not in ctx
    assert "gl" not in ctx


def test_pick_audio_prefers_original_over_auto_dub():
    streaming = {
        "adaptiveFormats": [
            {
                "mimeType": "audio/mp4; codecs=\"mp4a.40.2\"",
                "url": "https://cdn.example/dub.m4a",
                "bitrate": 200000,
                "audioTrack": {"isAutoDubbed": True},
            },
            {
                "mimeType": "audio/mp4; codecs=\"mp4a.40.2\"",
                "url": "https://cdn.example/orig.m4a",
                "bitrate": 128000,
                "audioTrack": {"displayName": "Portuguese"},
            },
        ],
    }
    picked = _pick_best_audio_format(streaming)
    assert picked is not None
    assert "orig.m4a" in picked["url"]
    assert _pick_best_audio_format({"adaptiveFormats": streaming["adaptiveFormats"][:1]}) is None


def test_extract_video_id_watch():
    assert extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"


def test_parse_hls_variants_dedupes_heights():
    text = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=854x480\n"
        "tier480.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
        "tier720.m3u8\n"
    )
    formats = _parse_hls_variants(text, "https://cdn.example/master.m3u8")
    heights = sorted(f["height"] for f in formats)
    assert heights == [480, 720]


def test_classify_http_retry_on_403():
    assert _classify_http(403) == "retry"
    assert _classify_http(404) == "fatal"


def test_classify_playability_login_retries():
    assert _classify_playability("LOGIN_REQUIRED", None) == "retry"
    assert _classify_playability("LIVE_STREAM_OFFLINE", None) == "fatal"


def test_classify_playability_transient_gates_soft():
    """Bot/consent/sign-in gates reuse the generic 'Video unavailable' reason —
    they must classify SOFT so the fallback ladder runs and nothing poisons
    the 300s fatal cache."""
    # Bot gates under any status.
    assert _classify_playability("LOGIN_REQUIRED", "Video unavailable") == "retry"
    assert _classify_playability("LOGIN_REQUIRED", "Sign in to confirm you're not a bot") == "retry"
    assert _classify_playability("ERROR", "Sign in to confirm you're not a bot") == "retry"
    assert _classify_playability("UNPLAYABLE", "This video is unavailable") == "retry"
    # Soft age gate ("Confirm your age" — sign-in satisfies it) and consent.
    assert _classify_playability("LOGIN_REQUIRED", "Confirm your age") == "retry"
    assert _classify_playability("LOGIN_REQUIRED", "Please confirm your age to continue") == "retry"
    assert _classify_playability("UNPLAYABLE", "This content requires consent") == "retry"
    # Embed-disabled is retryable — other clients still play the video.
    assert _classify_playability(
        "ERROR", "Playback on other websites has been disabled by the video owner"
    ) == "retry"
    # Plain LOGIN_REQUIRED without bot/consent/definitive markers is soft.
    assert _classify_playability("LOGIN_REQUIRED", None) == "retry"
    assert _classify_playability("LOGIN_REQUIRED", "Sign in to watch this video") == "retry"


def test_classify_playability_definitive_fatal():
    """Genuinely gone / hard-blocked videos stay fatal."""
    # NOT the bare phrase: "ERROR" is ambiguous and a bot-gated request returns
    # exactly "This video is unavailable" for a video that plays fine. Measured
    # 2026-10-12 — see the classifier comment; the three videos this branded
    # fatal resolved in 953 / 4,296 / 5,688 ms on the click path.
    assert _classify_playability("ERROR", "This video is unavailable") == "retry"
    assert _classify_playability("ERROR", "This video is private.") == "fatal"
    assert _classify_playability("LOGIN_REQUIRED", "This video is private") == "fatal"
    assert _classify_playability("ERROR", "Video removed by the uploader") == "fatal"
    assert _classify_playability("ERROR", "This video has been removed by the uploader") == "fatal"
    assert _classify_playability("ERROR", "This video has been deleted") == "fatal"
    assert _classify_playability("UNPLAYABLE", "This video is available to members only") == "fatal"
    assert _classify_playability("LOGIN_REQUIRED", "Join this channel to get access") == "fatal"
    assert _classify_playability("ERROR", "This video is age-restricted") == "fatal"
    assert _classify_playability("ERROR", "Video not available in your country") == "fatal"
    assert _classify_playability("ERROR", "Not available in this country") == "fatal"


def test_record_playability_aggregates_deterministically():
    """Multi-probe verdict: any definitive-fatal probe wins; a late soft probe
    must not downgrade it (last-writer-wins is gone)."""
    # soft first, definitive second -> fatal wins with the fatal reason.
    _record_playability("aggtest000001", "LOGIN_REQUIRED", "Video unavailable", "retry")
    _record_playability("aggtest000001", "ERROR", "This video is private.", "fatal")
    assert innertube_last_playability("aggtest000001") == (
        "ERROR", "This video is private.", "fatal"
    )
    # a late soft probe must not downgrade a fatal.
    _record_playability("aggtest000001", "LOGIN_REQUIRED", "Sign in to confirm you're not a bot", "retry")
    assert innertube_last_playability("aggtest000001") == (
        "ERROR", "This video is private.", "fatal"
    )
    # fatal after soft upgrades the stored verdict.
    _record_playability("aggtest000002", "LOGIN_REQUIRED", "Video unavailable", "retry")
    assert innertube_last_playability("aggtest000002")[2] == "retry"
    _record_playability("aggtest000002", "ERROR", "This video is unavailable", "fatal")
    assert innertube_last_playability("aggtest000002") == (
        "ERROR", "This video is unavailable", "fatal"
    )
    # soft-only stays soft.
    _record_playability("aggtest000003", "LOGIN_REQUIRED", "Video unavailable", "retry")
    _record_playability("aggtest000003", "LOGIN_REQUIRED", "Confirm your age", "retry")
    assert innertube_last_playability("aggtest000003")[2] == "retry"


def test_dedupe_prefers_mp4_over_webm_at_same_height():
    from services.youtube_innertube import _dedupe_youtube_formats

    formats = [
        {
            "format_id": "adaptive-302",
            "height": 720,
            "url": "https://x/v?id=1&mime=video%2Fwebm",
            "vcodec": "vp9",
            "acodec": "none",
            "tbr": 3000,
            "protocol": "https",
        },
        {
            "format_id": "adaptive-298",
            "height": 720,
            "url": "https://x/v?id=2&mime=video%2Fmp4",
            "vcodec": "avc1",
            "acodec": "none",
            "tbr": 2500,
            "protocol": "https",
        },
    ]
    merged = _dedupe_youtube_formats(formats)
    assert len(merged) == 1
    assert merged[0]["format_id"] == "adaptive-298"


def test_innertube_falls_through_clients_on_403():
    master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
        "https://cdn.example/720.m3u8\n"
    )
    ok_player = {
        "playabilityStatus": {"status": "OK"},
        "streamingData": {"hlsManifestUrl": "https://cdn.example/master.m3u8"},
        "videoDetails": {"title": "t", "lengthSeconds": "60", "author": "a"},
    }
    post_resp_fail = MagicMock(status_code=403, raise_for_status=MagicMock())
    post_resp_ok = MagicMock(status_code=200)
    post_resp_ok.json.return_value = ok_player
    post_resp_ok.raise_for_status = MagicMock()

    get_resp = MagicMock(status_code=200, text=master)
    get_resp.raise_for_status = MagicMock()

    mock_http = MagicMock()
    _post_calls = {"n": 0}

    def _post_side_effect(*_args, **_kwargs):
        _post_calls["n"] += 1
        return post_resp_fail if _post_calls["n"] == 1 else post_resp_ok

    mock_http.post.side_effect = _post_side_effect
    mock_http.get.return_value = get_resp
    session = YouTubeSession(visitor_data="test-visitor", cookie_header="YSC=test")

    with patch("services.youtube_innertube._http_for", return_value=mock_http):
        info = innertube_extract_info("dQw4w9WgXcQ", session=session)
    assert info is not None
    assert info["title"] == "t"
    assert mock_http.post.call_count >= 2
    assert len(_CLIENT_PROFILES) >= 2


def test_created_at_from_player_microformat():
    iso = _created_at_from_player_data({
        "microformat": {"playerMicroformatRenderer": {"publishDate": "2024-05-11"}},
    })
    assert iso and iso.startswith("2024-05-11")
    tz = _created_at_from_player_data({
        "microformat": {
            "playerMicroformatRenderer": {"publishDate": "2005-04-23T20:31:52-07:00"},
        },
    })
    assert tz and "2005-04-2" in tz


def test_the_ambiguous_phrase_never_outranks_a_real_removal():
    """The law this file exists to keep falsifiable.

    A bare "This video is unavailable" must NOT be fatal under any status,
    because a bot gate emits it for live videos. A real removal names itself and
    must stay fatal — so the two must never collapse into one rule.
    """
    ambiguous = "This video is unavailable"
    for status in ("ERROR", "UNPLAYABLE", "LOGIN_REQUIRED", "CONTENT_CHECK_REQUIRED"):
        assert _classify_playability(status, ambiguous) == "retry", (
            f"{status} + the ambiguous phrase must stay retryable, got "
            f"{_classify_playability(status, ambiguous)!r}"
        )
    # Every wording a genuinely dead video uses still resolves fatal, one branch
    # earlier, via _DEFINITIVE_PLAYABILITY_MARKERS.
    for reason in (
        "Video removed by the uploader",
        "This video has been removed",
        "This video is private",
        "This video is available to members only",
        "Join this channel to get access",
        "This video has been deleted",
        "This video is no longer available",
        "This video is age-restricted",
        "Video not available in your country",
    ):
        assert _classify_playability("ERROR", reason) == "fatal", (
            f"a real removal must stay fatal: {reason!r}"
        )


def test_anon_serves_bytes_proves_once_per_URL():
    """The proof is a request on the click path - it must be paid once per URL.

    Keyed by URL, NOT by video: the anonymous ladder walks clients
    (`_ANON_360P_ORDER`) and each client builds a DIFFERENT URL for the same
    video, so a per-video verdict would (a) poison the next client's fallback
    with the previous client's 403 - the fallback exists for exactly that case -
    and (b) let a `True` earned by one URL vouch for an unproven one, which is
    the "403 winner cancels the working lane" failure this proof exists for.
    """
    import services.youtube_innertube as mod

    mod._ANON_SERVE_VERDICT.clear()
    calls = []

    class _Resp:
        status = 206

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=1):
            return b"\x00"

        def getcode(self):
            return 206

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        return _Resp()

    def info_for(vid, client):
        return {
            "webpage_url": f"https://www.youtube.com/watch?v={vid}",
            "http_headers": {},
            "formats": [
                {
                    "url": (
                        "https://rr1---sn-x.googlevideo.com/videoplayback"
                        f"?id={vid}&itag=18&c={client}"
                    ),
                    "acodec": "mp4a.40.2",
                    "vcodec": "avc1.42001E",
                },
            ],
        }

    from unittest.mock import patch as _patch

    with _patch("services.http_opener.open_url", side_effect=fake_open):
        assert mod.anon_answer_serves_bytes(info_for_client("ANDROID")) is True
        # The SAME url inside the TTL is free.
        assert mod.anon_answer_serves_bytes(info_for_client("ANDROID")) is True
        assert len(calls) == 1, f"the second click must reuse the verdict: {calls}"
        # A DIFFERENT client's URL for the same video needs its own proof.
        assert mod.anon_answer_serves_bytes(info_for("dQw4w9WgXcQ", "ANDROID_VR")) is True
        assert len(calls) == 2, f"a different URL needs its own proof: {calls}"
        # A different video needs its own proof too.
        assert mod.anon_answer_serves_bytes(info_for("jNQXAC9IVRw", "ANDROID")) is True
        assert len(calls) == 3, f"a different video needs its own proof: {calls}"
    mod._ANON_SERVE_VERDICT.clear()


def test_anon_serves_bytes_false_for_one_client_does_not_poison_the_next():
    """A 403 on one client's URL must leave the ladder's fallback reachable."""
    import services.youtube_innertube as mod

    mod._ANON_SERVE_VERDICT.clear()
    probed = []

    import urllib.error

    def fake_open(req, timeout=None):
        probed.append(req.full_url)
        if "ANDROID_VR" not in req.full_url:
            # A real refusal surfaces as HTTPError from the opener, NOT as a
            # response object: treating it as "unproven" would leave the dead
            # client's URL in play (measured 2026-10-31 18:05: an observed 403
            # was logged "unproven" and the session resolved on a dead URL).
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

        class _Resp:
            status = 206

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, n=1):
                return b""

            def getcode(self):
                return 206

        return _Resp()

    from unittest.mock import patch as _patch

    with _patch("services.http_opener.open_url", side_effect=fake_open):
        dead = mod.anon_answer_serves_bytes(info_for_client("ANDROID"))
        alive = mod.anon_answer_serves_bytes(info_for_client("ANDROID_VR"))
    assert dead is False, "the 403 client must be reported dead"
    assert alive is True, "the next client's URL must be PROBED, not inherited as dead"
    # The dead client's URL is asked TWICE now (a single refusal is reopened
    # before it becomes the verdict — see the reopen test below); the alive
    # client's URL is still probed on its own.
    assert len(probed) == 3, f"each URL must reach the network: {probed}"
    assert probed[0] == probed[1], "the refused url is reopened before being dropped"
    assert "ANDROID_VR" in probed[2]
    mod._ANON_SERVE_VERDICT.clear()


def info_for_client(client: str) -> dict:
    return {
        "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "http_headers": {},
        "formats": [
            {
                "url": (
                    "https://rr1---sn-x.googlevideo.com/videoplayback"
                    f"?id=dQw4w9WgXcQ&itag=18&c={client}"
                ),
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.42001E",
            },
        ],
    }


def test_a_single_refusal_is_reopened_before_it_becomes_the_verdict():
    """RED before the reopen: one 403 made the ladder URL dead immediately."""

    """One 403 is the CDN's first-attempt answer, not a dead ladder URL.

    Measured 2026-11-22 on this box: one freshly signed googlevideo URL answered
    403 on its first attempt and 206 on the next eleven. Believing the first
    answer made `progressive-first declined: the muxed URL was REFUSED` fire on
    a playable URL, so the click paid an extra extract and landed at
    `open→playable=4391 ms` on a 360p row.
    """
    import urllib.error

    import services.youtube_innertube as mod

    mod._ANON_SERVE_VERDICT.clear()
    probed: list[str] = []
    answers = [403, 206]

    class _Resp:
        status = 206

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=1):
            return b"\x00" * 7

        def getcode(self):
            return 206

    def fake_open(req, timeout=None):
        probed.append(req.full_url)
        code = answers.pop(0)
        if code == 403:
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
        return _Resp()

    from unittest.mock import patch as _patch

    url = info_for_client("ANDROID")["formats"][0]["url"]
    with _patch("services.http_opener.open_url", side_effect=fake_open):
        assert mod.anon_answer_serves_bytes(info_for_client("ANDROID")) is True
    assert len(probed) == 2, f"the refusal must be reopened once: {probed}"
    assert probed[0] == probed[1], "the reopen must ask for the SAME url"
    # And the recovered verdict is cached, so the next click is free.
    assert mod._anon_verdict_get(url) is True
    mod._ANON_SERVE_VERDICT.clear()


def test_two_refusals_are_the_verdict_and_are_cached():
    """The control: a URL that refuses twice is dead, and remembered as dead."""
    import urllib.error

    import services.youtube_innertube as mod

    mod._ANON_SERVE_VERDICT.clear()
    probed: list[str] = []

    def fake_open(req, timeout=None):
        probed.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    from unittest.mock import patch as _patch

    url = info_for_client("ANDROID")["formats"][0]["url"]
    with _patch("services.http_opener.open_url", side_effect=fake_open):
        assert mod.anon_answer_serves_bytes(info_for_client("ANDROID")) is False
    assert len(probed) == 2
    assert mod._anon_verdict_get(url) is False
    mod._ANON_SERVE_VERDICT.clear()
