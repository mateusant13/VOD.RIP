"""Resolving a playlist line must not cost more than the click that serves it.

A Twitch DVR playlist for a 29-hour VOD carries ~32k segment lines. The create
path probes that playlist to learn the VOD duration and seeds the rewrite cache,
and every line went through ``urljoin`` + ``urlparse``: **4.0 s of pure CPU**
inside the click (profiled 2026-10-20: 32,324 ``_rewrite_playlist_line`` calls,
2.2 s in ``urlparse``). The server answered that click in 15 s instead of ~1 s.

The fast path resolves the shapes playlists actually use with string operations
and keeps ``urljoin`` for the rest, so these tests pin two things: the fast path
agrees with ``urljoin`` on every shape, and a 32k-line rewrite is fast.
"""
from __future__ import annotations

import time
from urllib.parse import urljoin

import pytest

_BASE_URL = "https://video-weaver.example/vod/1234/480p30/index-dvr.m3u8"

_SHAPES = [
    "0.ts",
    "segment-00042.ts",
    "a/b/c.ts",
    "/absolute/path/1.ts",
    "//other.example/x/2.ts",
    "https://cdn.example/abs/3.ts",
    "http://cdn.example/abs/4.ts",
    "?token=abc",
    "./relative/5.ts",
    "../up/6.ts",
]


@pytest.mark.parametrize("uri", _SHAPES)
def test_fast_path_matches_urljoin(uri):
    from services.preview.playlist import _resolve_playlist_uri

    base = _BASE_URL.rsplit("/", 1)[0] + "/"
    assert _resolve_playlist_uri(uri, base, _BASE_URL) == urljoin(_BASE_URL, uri)


def _playlist(lines: int) -> str:
    head = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:4",
        "#EXT-X-MEDIA-SEQUENCE:0",
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
    ]
    body = []
    for i in range(lines):
        body.append("#EXTINF:4.000,")
        body.append(f"{i}.ts")
    head.append("#EXT-X-ENDLIST")
    return "\n".join(head + body) + "\n"


def test_rewriting_a_32k_segment_playlist_is_fast():
    from services.preview.session import _rewrite_playlist

    class _Session:
        session_id = "abc12345"
        resource_map: dict = {}
        allowed_hosts: set = set()

    text = _playlist(32_000)
    session = _Session()

    started = time.perf_counter()
    out = _rewrite_playlist(text, session, _BASE_URL)
    elapsed = time.perf_counter() - started

    assert out.count("/resource?id=") == 32_001  # 32k segments + the key URI
    assert "video-weaver.example" in session.allowed_hosts
    assert elapsed < 1.5, (
        f"rewriting a 32k-line playlist took {elapsed:.2f}s; it used to take 4.0s "
        "and the whole preview click is supposed to finish in ~1s"
    )


def test_the_warm_reads_one_parse_and_gets_the_same_answers(monkeypatch):
    """One walk feeds all three readers — and it answers exactly as three did.

    The warm used to walk the same body three times (`_rewrite_playlist`,
    `_parse_playlist_assets`, `_segment_index_for_time`): measured 2026-11-05 at
    56.1 + 144.3 + 1.1 ms on a 29 h Twitch DVR (1 006 379 B, 32 000 segments),
    because every line was resolved twice — once with `urljoin` for the assets,
    once in the fast path for the rewrite. `parse_playlist` walks it once and the
    three readers take the result, so a second walk is a defect: the patch below
    makes one raise.
    """
    from services.preview import playlist as PL

    text = _playlist(200)
    parsed = PL.parse_playlist(text, _BASE_URL)

    def _no_second_walk(*_args, **_kwargs):
        raise AssertionError("the playlist body was walked a second time")

    monkeypatch.setattr(PL, "parse_playlist", _no_second_walk)

    inits, segments = PL._parse_playlist_assets(text, _BASE_URL, parsed=parsed)
    base = _BASE_URL.rsplit("/", 1)[0] + "/"
    assert inits == [urljoin(_BASE_URL, "key.bin")]
    assert segments[:2] == [base + "0.ts", base + "1.ts"]
    assert len(segments) == 200
    # Parity with the un-parsed path, not a magic number: `_segment_index_for_time`
    # carries a pre-existing quirk (`... or index == 0` returns the first segment
    # for EVERY target) that this ticket must not change, only stop re-walking.
    for target in (0.0, 3.0, 8.5, 100.0, 799.0):
        assert PL._segment_index_for_time(text, target, parsed=parsed) == (
            PL._segment_index_for_time(text, target)
        )
    assert PL._playlist_total_duration(text, parsed=parsed) == 800.0

    class _Session:
        session_id = "abc12345"
        resource_map: dict = {}
        allowed_hosts: set = set()

    # The shared parse must not change a byte of the body the player receives.
    assert PL._rewrite_playlist(text, _Session(), _BASE_URL) == PL._rewrite_playlist(
        text, _Session(), _BASE_URL, parsed=parsed
    )


# --- EXT-X-BYTERANGE is a segment's identity, not decoration -----------------
#
# MEASURED 2026-11-15: a Kick clip's media playlist references ONE `1706.ts`
# three times, at byte ranges of ~1 451 360 each. `parse_playlist` dropped the
# tag, so the vod head downloader fetched the WHOLE file once per entry and
# cached 21 830 184 bytes for six seconds of media where 4 396 004 is the same
# six seconds. The player honours the tag; a reader that ignores it re-downloads
# the file per range.

_KICK_RANGE_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXT-X-BYTERANGE:1451360@0
#EXTINF:2.000,
1706.ts
#EXT-X-BYTERANGE:1456436@1451360
#EXTINF:2.000,
1706.ts
#EXT-X-BYTERANGE:1451548@2907796
#EXTINF:2.000,
1706.ts
"""


def test_a_byterange_is_read_so_the_head_downloads_the_range_and_not_the_file():
    """Both halves: the offset is what the tag says, and the total is the ranges."""
    from services.preview import playlist as PL

    parsed = PL.parse_playlist(_KICK_RANGE_PLAYLIST, "https://cdn/clips/a7/x/playlist.m3u8")

    assert len(parsed.segments) == 3
    assert parsed.byteranges == [
        (1451360, 0),
        (1456436, 1451360),
        (1451548, 2907796),
    ]
    # The number that matters: the file is 21.8 MB, these ranges are 4.36 MB.
    assert sum(b[0] for b in parsed.byteranges) == 4359344
    # NEGATIVE ARM: three segments, ONE file. Dropping the tag is what made the
    # downloader fetch it three times; the count of distinct urls is unchanged,
    # so a fix that "deduped the urls" would silently cache the wrong bytes.
    assert len(set(parsed.segments)) == 1


def test_an_offset_less_byterange_continues_the_previous_range_of_its_uri():
    """`#EXT-X-BYTERANGE:<n>` with no `@` starts where the last range ended."""
    from services.preview import playlist as PL

    text = """#EXTM3U
#EXT-X-BYTERANGE:1000@500
#EXTINF:2.000,
a.ts
#EXT-X-BYTERANGE:2000
#EXTINF:2.000,
a.ts
#EXT-X-BYTERANGE:10@0
#EXTINF:2.000,
b.ts
#EXT-X-BYTERANGE:20
#EXTINF:2.000,
b.ts
"""

    parsed = PL.parse_playlist(text, "https://cdn/x/p.m3u8")

    assert parsed.byteranges == [
        (1000, 500),
        (2000, 1500),
        (10, 0),
        (20, 10),
    ]


def test_a_playlist_without_ranges_answers_none_for_every_segment():
    """The negative arm of the whole feature: a plain playlist is untouched."""
    from services.preview import playlist as PL

    text = """#EXTM3U
#EXTINF:2.000,
a.ts
#EXTINF:2.000,
b.ts
"""

    parsed = PL.parse_playlist(text, "https://cdn/x/p.m3u8")

    assert parsed.byteranges == [None, None]
    assert parsed.segments == ["https://cdn/x/a.ts", "https://cdn/x/b.ts"]
