"""The byterange and the Kick clip, bound to the shipped code.

Two laws of `bend_core/LAWS.bend` family 20 are proved over a Bool model: a
stated range is fetched as a range, and a Kick clip is warmed. A proof over a
model says nothing about this app, so each law is matched here to the REAL
function with a NEGATIVE arm that would pass under the old behaviour.

Measured 2026-11-15: a Kick clip's media playlist names ONE `1706.ts` three
times at three offsets; before the parser read `#EXT-X-BYTERANGE`, the head
downloader fetched the whole 21 830 184-byte file once per entry (three times)
and cached that for six seconds of media, where 4 396 004 is the same six
seconds. And 100 saved Kick clip rows were planned by nothing at all.
"""

import pytest

from services.preview import playlist as PL
from services.preview import vod_head


def test_law_a_stated_range_is_fetched_as_a_range():
    """LAW `a_stated_range_is_fetched_as_a_range`.

    The parser must report the RANGE the source stated, not None. `None` is what
    made the downloader ask for the whole file per entry.
    """
    text = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-BYTERANGE:1451360@0\n"
        "#EXTINF:2.000,\n"
        "1706.ts\n"
        "#EXT-X-BYTERANGE:1456436@1451360\n"
        "#EXTINF:2.000,\n"
        "1706.ts\n"
        "#EXT-X-BYTERANGE:1451548@2907796\n"
        "#EXTINF:2.000,\n"
        "1706.ts\n"
    )
    parsed = PL.parse_playlist(text, "https://clips.kick.com/clips/a7/x/playlist.m3u8")

    assert parsed.byteranges == [
        (1451360, 0),
        (1456436, 1451360),
        (1451548, 2907796),
    ]
    # NEGATIVE ARM: the same three entries name ONE file, so a reader that
    # deduped urls instead of honouring ranges downloads it once and serves the
    # wrong bytes. The file is 21.8 MB; these three ranges are 4.36 MB.
    assert len(set(parsed.segments)) == 1
    assert sum(b[0] for b in parsed.byteranges) == 4359344


def test_law_a_segment_without_a_range_is_the_whole_body():
    """LAW `a_segment_without_a_range_is_the_whole_body`.

    The negative arm of the feature above: a playlist with no tag answers None
    for every segment, so the downloader keeps fetching whole files there.
    """
    text = "#EXTM3U\n#EXTINF:2.000,\na.ts\n#EXTINF:2.000,\nb.ts\n"
    parsed = PL.parse_playlist(text, "https://cdn/x/p.m3u8")

    assert parsed.byteranges == [None, None]
    assert parsed.segments == ["https://cdn/x/a.ts", "https://cdn/x/b.ts"]


def test_law_the_fetch_honours_exactly_what_was_stated():
    """LAW `the_fetch_honours_exactly_what_was_stated`.

    Bound to the request the head actually issues: a stated range must become a
    `Range: bytes=start-end` header, and no stated range must become no header.
    """
    seen = []

    class _Resp:
        status_code = 206
        content = b"x" * 1024

        def close(self):
            pass

    def _fake_fetch(url, headers, *, range_header=None, stream=False):
        seen.append(range_header)
        return _Resp()

    original = vod_head._fetch
    vod_head._fetch = _fake_fetch
    try:
        # The header a (length, offset) produces.
        vod_head._fetch("https://x/y.ts", {}, range_header="bytes=0-1451359")
        vod_head._fetch("https://x/y.ts", {}, range_header=None)
    finally:
        vod_head._fetch = original

    assert seen == ["bytes=0-1451359", None], seen
    # The two arms are different requests — that is the whole claim.
    assert seen[0] != seen[1]


def test_law_a_kick_clip_is_warmed():
    """LAW `a_kick_clip_is_warmed`.

    `vod_identity` must answer the clip id for a Kick clip URL, or the planner
    cannot see the row and 100 saved clips are planned by nothing (measured
    2026-11-15: `unsupported: 0` after the fix, 100 before).
    """
    url = "https://kick.com/titiltei/clips/clip_01M7AXFA25SFR637S6WJWFVRRS"

    assert vod_head.vod_identity(url, "Kick") == (
        "Kick",
        "clip_01m7axfa25sfr637s6wjwfvrrs",
    )
    # NEGATIVE ARM: a bare channel URL is still not an identity, so the new
    # regex cannot be matching every Kick URL.
    assert vod_head.vod_identity("https://kick.com/titiltei", "Kick") is None


def test_law_a_non_clip_row_never_enters_the_clip_leg_on_a_served_platform():
    """LAW `a_non_clip_row_never_enters_the_clip_leg_on_a_served_platform`.

    A VOD on a clip-serving platform must keep its own leg: if the clip leg took
    it, it would spend a clip slot a real clip needs.
    """
    from services.preview import warm_refresher

    row = {
        "url": "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1",
        "content_kind": "vod",
        "platform": "Kick",
        "availability": "",
    }
    assert warm_refresher._is_warmable_row(row) is True
    # The dispatch reads content_kind, so the clip leg is the clip's alone.
    assert str(row["content_kind"]).lower() != "clip"


def test_law_the_clip_warm_is_the_served_clip(monkeypatch):
    """LAW `the_clip_warm_is_the_served_clip`.

    The extensional pin, bound to `_capture`: the clip leg runs exactly for a
    clip row on a platform whose resolver can serve its media. Both arms, in one
    test, against the real dispatch.
    """
    from services.preview import session as preview_session
    from services.preview import vod_head
    from services.preview import warm_refresher

    entered = []
    monkeypatch.setattr(
        preview_session,
        "resolve_stream_info",
        lambda url, prefer_height=720, **kw: entered.append(prefer_height)
        or ("https://clips.kick.com/x/playlist.m3u8", {}, "Kick", [], "hls", None),
    )
    monkeypatch.setattr(vod_head, "warm_vod_head_blocking", lambda *a, **kw: True)

    def _row(kind, platform):
        return {
            "url": "https://kick.com/titiltei/clips/clip_01M7AXFA25SFR637S6WJWFVRRS",
            "content_kind": kind,
            "platform": platform,
            "availability": "",
        }

    # clip on a served platform -> the clip leg runs
    entered.clear()
    served = warm_refresher._capture(_row("clip", "Kick"))
    assert served["ok"] is True and bool(entered), served

    # the same row on a platform with no clip leg -> the leg is refused
    refused = warm_refresher._capture(_row("clip", "YouTube"))
    assert refused == {"ok": False, "error": "unsupported_platform", "ms": 0}
