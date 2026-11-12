"""A LIVE YouTube URL must be able to become a preview at all.

Objective, verbatim (owner): "from the first click of the user on the frontend,
the previews of anything even livestreams, occur in less then 3 seconds."

Measured defect (2026-11-07, this box, real app): pasting a live URL into the
URL card produced NO MEDIA — zero `<video>` in the DOM after 45 s, twice — and
the server said why:

    WARNING services.preview.session: preview resolve produced no output in
    15000 ms - failing it (url=https://www.youtube.com/watch?v=...)

The anonymous ladder cannot answer a broadcast at all (measured: 2 245 ms spent,
`None` returned — a live video has no muxed progressive rung), so the click fell
through to the auth chain (6 747 ms warm, and over the 15 s resolve monitor
cold). ONE ANDROID client (`live_fast=True`) answers a live video in 2 559 ms
cold / 292 ms warm with `m3u8_native` formats, which is a playlist attach, not a
mux.

`_live_broadcast_answer` is the decision that admits exactly that answer and
nothing else: a live status AND an HLS playlist. These arms pin both halves,
including the two answers it must REFUSE, because accepting either of them would
trade a VOD's ladder away for one client's list.
"""
from __future__ import annotations

import time

from services.preview.session import _live_broadcast_answer, _playlist_says_live


class _Done:
    """A future that already finished — `_live_broadcast_answer` only needs
    `.result(timeout=...)`."""

    def __init__(self, value=None, exc: BaseException | None = None):
        self._value = value
        self._exc = exc

    def result(self, timeout=None):  # noqa: ARG002 - future-compatible signature
        if self._exc is not None:
            raise self._exc
        return self._value


def _live_hls_answer() -> dict:
    """The shape `live_fast=True` returns for a broadcast (6 m3u8_native rungs)."""
    return {
        "id": "live-fixture",
        "live_status": "is_live",
        "formats": [
            {"format_id": f"hls-{h}", "protocol": "m3u8_native", "height": h,
             "url": f"https://manifest.googlevideo.com/api/manifest/hls_variant/{h}"}
            for h in (144, 240, 360, 480, 720, 1080)
        ],
    }


def _vod_answer() -> dict:
    """A video's own answer: HLS master, but nothing is live."""
    return {
        "id": "vod-fixture",
        "live_status": "not_live",
        "formats": [
            {"format_id": "hls-master", "protocol": "m3u8_native", "height": 1080,
             "url": "https://manifest.googlevideo.com/api/manifest/hls_variant"},
        ],
    }


def test_a_live_hls_answer_is_taken():
    answer = _live_hls_answer()
    taken = _live_broadcast_answer(_Done(answer), "v")
    assert taken is answer


def test_a_vod_answer_is_refused():
    """The auth chain's ladder is better than one client's list; do not steal it."""
    assert _live_broadcast_answer(_Done(_vod_answer()), "v") is None


def test_a_live_answer_without_hls_is_refused():
    """A live status alone is not enough — DASH-only would drop into the mux."""
    dash_live = {
        "id": "live-dash",
        "live_status": "is_live",
        "formats": [
            {"format_id": "137", "protocol": "https", "height": 1080,
             "url": "https://rr1---sn.googlevideo.com/videoplayback?x=1"},
        ],
    }
    assert _live_broadcast_answer(_Done(dash_live), "v") is None


def test_no_probe_and_failed_probe_are_both_a_miss():
    assert _live_broadcast_answer(None, "v") is None
    assert (
        _live_broadcast_answer(
            _Done(exc=RuntimeError("probe failed")), "v"
        )
        is None
    )


def test_a_probe_that_has_not_answered_yet_does_not_block():
    """An unfinished probe must return immediately (the caller polls it)."""

    class _Pending:
        def result(self, timeout=None):
            raise TimeoutError("not yet")

    started = time.monotonic()
    assert _live_broadcast_answer(_Pending(), "v") is None
    assert time.monotonic() - started < 0.05, "a pending probe must not spend the budget"


# ---------------------------------------------------------------- the session flag --
#
# The ANSWER above is the click's media leg. Whether the SESSION knows it is a
# broadcast is a different door, and it decides `_prewarm_live_edge` (whether the
# first fragments are warmed for the click) and `playlist_ttl_sec` (2 s live, 30 s
# VOD). Measured 2026-11-07: neither create door set it, so a live click took the
# VOD warm. The flag is now also read off the playlist body the warm already
# holds - this arm pins both halves of that rule, including the VOD it must
# never mislabel.

_LIVE_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
    "#EXT-X-MEDIA-SEQUENCE:118996\n"
    "#EXTINF:4.000,\nhttps://rr1---sn-x/x/seg.ts\n#EXTINF:4.000,\nhttps://rr1---sn-x/y/seg.ts\n"
)

_VOD_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
    "#EXTINF:4.000,\nhttps://rr1---sn-x/x/seg.ts\n#EXT-X-ENDLIST\n"
)

_GROWING_VOD_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-PLAYLIST-TYPE:VOD\n"
    "#EXT-X-TARGETDURATION:4\n#EXTINF:4.000,\nhttps://rr1---sn-x/x/seg.ts\n"
)


def test_a_playlist_without_endlist_is_a_broadcast():
    assert _playlist_says_live(_LIVE_BODY) is True


def test_a_playlist_that_has_ended_is_not_a_broadcast():
    assert _playlist_says_live(_VOD_BODY) is False


def test_a_playlist_declared_vod_is_not_a_broadcast_even_while_it_grows():
    assert _playlist_says_live(_GROWING_VOD_BODY) is False


def test_the_endlist_tag_is_read_where_it_actually_lives():
    """ENDLIST is a TRAILING tag: a 992 KB body must still be classified right."""
    big_live = "#EXTM3U\n" + ("#EXTINF:4.000,\nhttps://rr1---sn-x/s.ts\n" * 20000)
    assert len(big_live) > 4096
    assert _playlist_says_live(big_live) is True
    assert _playlist_says_live(big_live + "#EXT-X-ENDLIST\n") is False


def test_the_vod_warm_hands_a_broadcast_to_the_live_arm(monkeypatch):
    """A broadcast's warm is the EDGE, so a live body must REROUTE, not relabel.

    Measured 2026-11-07 (YouTube live, session 54112f76): the VOD warm ran first
    because the live flag only arrived from this body one second later, and it
    warmed segment 0 of the DVR while the player opened three fragments back from
    the edge — the gate was a 298 KB fragment at 1 030 ms TTFB the warm had never
    asked for. This pins the hand-off in BOTH directions: a live body calls the
    live arm and warms no segment here, and an ended body still warms normally.
    """
    from types import SimpleNamespace

    import services.preview.session as sess

    calls = {"live": [], "segments": []}

    def fake_session(_sid):
        return SimpleNamespace(
            # The reroute is YouTube-gated (a Kick/Twitch live session already
            # carries the flag from `create_live_session`), so the arms pin both:
            # YouTube broadcasts reroute, an ENDED YouTube playlist does not.
            platform="YouTube",
            is_live=False,
            growing_vod=False,
            playlist_ttl_sec=30,
            custom_master=False,
            entry_url="https://rr1---sn-x/x/index-dvr.m3u8",
            http_headers={},
            api_headers={},
        )

    monkeypatch.setattr(sess, "get_session", fake_session)
    monkeypatch.setattr(sess, "_prewarm_open_rung_url", lambda _s: "")
    monkeypatch.setattr(sess, "_prewarm_live_edge", lambda sid, **_kw: calls["live"].append(sid))
    import services.preview.hls as hls

    body = {"text": _LIVE_BODY}
    reads = []

    def fake_raw(_session, url):
        reads.append(url)
        return body["text"].encode()

    monkeypatch.setattr(hls, "_playlist_raw_bytes", fake_raw)
    # The segment proxy returns the (data, ctype, headers, status) tuple the warm
    # unpacks; returning None would make the loop raise into its own `except` and
    # let the "no segment warmed" arm pass for the wrong reason.
    monkeypatch.setattr(
        hls,
        "proxy_segment",
        lambda *a, **k: (calls["segments"].append(a), (b"x", "video/mp2t", {}, 200))[1],
    )

    sess._prewarm_session("sid-live", 0.0)
    assert reads, "the warm must have read the playlist body at all"
    assert calls["live"] == ["sid-live"], "a live body must hand the warm to the edge arm"
    assert calls["segments"] == [], "the DVR head must not be warmed for a broadcast"

    calls["live"].clear()
    reads.clear()
    body["text"] = _VOD_BODY
    sess._prewarm_session("sid-vod", 0.0)
    # The ENDED arm must have gone THROUGH the body read: `calls["live"] == []`
    # alone is also what an early return (or a swallowed exception) produces.
    assert reads, "the ended playlist must be parsed, not skipped"
    assert calls["live"] == [], "an ENDED playlist is not a broadcast and must not reroute"


def test_a_growing_vod_is_classified_right_at_size():
    """`PLAYLIST-TYPE` is a HEADER tag: a 992 KB growing VOD must not be called live."""
    big_growing = (
        "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n"
        + ("#EXTINF:4.000,\nhttps://rr1---sn-x/s.ts\n" * 20000)
    )
    assert len(big_growing) > 4096
    assert _playlist_says_live(big_growing) is False


# ------------------------------------------------------------ live NOW vs WAS live --
#
# The session flag and the live ANSWER both hang off `live_status`, so the
# question "is this a broadcast right now?" is load-bearing. InnerTube answers it
# with `videoDetails.isLive`, while `videoDetails.isLiveContent` only means "this
# video IS OR WAS a stream" — an archived broadcast carries it forever. Measured
# 2026-11-07 on real payloads through this app's own client:
#
#   live now (`jiua2V9q9V0`)   isLive=True  isLiveContent=True   lengthSeconds='0'
#   archived  (`25JEQqgv5I4`)  isLive=None  isLiveContent=True   lengthSeconds='32957'
#   plain VOD (`dQw4w9WgXcQ`)  isLive=None  isLiveContent=False  lengthSeconds='213'
#
# Folding `isLiveContent` into `is_live` made every recorded stream a "live"
# preview: `_trim_live_dvr_playlist` then kept the LAST 20 segments of a finished
# recording and dropped its endlist, i.e. the preview opened at the end.

from services.youtube_innertube import _info_from_player_data  # noqa: E402


def _player_data(*, is_live=None, is_live_content=None, length: str = "213") -> dict:
    details = {
        "videoId": "fixture",
        "title": "t",
        "author": "a",
        "lengthSeconds": length,
        "thumbnail": {"thumbnails": [{"url": "https://i/x.jpg"}]},
    }
    if is_live is not None:
        details["isLive"] = is_live
    if is_live_content is not None:
        details["isLiveContent"] = is_live_content
    return {
        "videoDetails": details,
        "microformat": {"playerMicroformatRenderer": {"liveBroadcastDetails": {}}},
        "streamingData": {},
    }


def _status_of(data: dict) -> tuple:
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
        "https://m/360.m3u8\n"
    )
    info = _info_from_player_data(data, "fixture", master, "https://m/x.m3u8")
    assert info is not None, "the fixture must produce an info dict"
    return info["is_live"], info["live_status"]


def test_a_broadcast_right_now_is_live():
    assert _status_of(_player_data(is_live=True, is_live_content=True, length="0")) == (
        True,
        "is_live",
    )


def test_a_finished_broadcast_is_was_live_and_never_live():
    assert _status_of(
        _player_data(is_live_content=True, length="32957")
    ) == (False, "was_live")


def test_an_ordinary_upload_is_neither():
    assert _status_of(_player_data(is_live_content=False)) == (False, None)
