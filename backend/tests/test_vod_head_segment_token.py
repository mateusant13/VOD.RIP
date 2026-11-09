"""A warmed head must answer a segment whose CDN token rotated.

Measured 2026-11-08 (`runs/TC-20261108-warm-instant.md`): a Twitch row warmed
minutes earlier answered `path=prefetch_hit` then `path=upstream` — the head was
on disk and `lookup_segment` missed, because it keyed the index on the WHOLE
upstream URL and Twitch/Kick sign theirs. A miss is invisible: the preview still
plays, just cold, which is exactly the promise the head exists to keep.

`_segment_key` drops the query; `_segment_index_for` indexes the path beside the
exact URL, and `lookup_segment` falls back to it. These two arms fail without
that fallback.
"""
from __future__ import annotations

import json

import pytest

from services.preview import vod_head as V

_PLATFORM = "Twitch"
_VID = "1234567890"
_HEIGHT = 160
_TOK_A = "https://video-edge.example/abc/seg0.ts?sig=AAA&token=old"
_TOK_B = "https://video-edge.example/abc/seg0.ts?sig=BBB&token=new"
_OTHER = "https://video-edge.example/abc/seg1.ts?sig=CCC&token=new"


@pytest.fixture()
def head(tmp_path, monkeypatch):
    payload = b"SEGMENT-BYTES"
    head_bytes = payload + b"\0" * (V._VOD_HEAD_MIN_BYTES - len(payload) + 1)
    bin_path = tmp_path / f"{_PLATFORM.lower()}_{_VID}_{_HEIGHT}.bin"
    bin_path.write_bytes(head_bytes)  # a head under _VOD_HEAD_MIN_BYTES is not a head
    meta_path = bin_path.with_suffix(".json")
    meta_path.write_text(
        json.dumps(
            {
                "bytes": len(head_bytes),
                "height": _HEIGHT,
                "head_seconds": 6.0,
                "segments": [{"url": _TOK_A, "offset": 0, "length": len(payload)}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(V, "_vod_head_dir", lambda: tmp_path)
    monkeypatch.setattr(V, "_SEGMENT_INDEX", {})
    return payload


def _session():
    class _S:
        vod_url = f"https://www.twitch.tv/videos/{_VID}"
        platform = _PLATFORM

    return _S()


def test_a_rotated_token_still_finds_the_warmed_bytes(head):
    got = V.lookup_segment(_session(), _TOK_B)
    assert got == head, "the same segment with a fresh signature must come from disk"


def test_the_exact_url_still_wins_and_a_different_segment_never_matches(head):
    assert V.lookup_segment(_session(), _TOK_A) == head
    assert V.lookup_segment(_session(), _OTHER) is None


# Twitch and Kick sign the RENDITION DIRECTORY, not the query:
#   …/<hash>_<login>_<vid>_<expiry>/160p30/0.ts
# so `_segment_key` keeps the token and a session that resolved FRESH missed the
# head even after the query-stripping fallback. Measured 2026-11-09
# (`verify-warm-instant.mjs --phase`): the warm row served its first segment from
# disk in 16 ms; the row whose session had resolved fresh paid 2 768 ms upstream
# for the same 21 KB fragment. `_segment_tail` (`<rendition>/<file>`, unique
# inside the per-VOD index) is the key that survives the rotation.
_DIR_A = (
    "https://d1m7jfoe9zdc1j.cloudfront.net/"
    "0af36a814f9a3137fbb4_titiltei_319489972596_1793734091/160p30/0.ts"
)
_DIR_B = (
    "https://d1m7jfoe9zdc1j.cloudfront.net/"
    "0af36a814f9a3137fbb4_titiltei_319489972596_1794000000/160p30/0.ts"
)
_DIR_OTHER_RUNG = (
    "https://d1m7jfoe9zdc1j.cloudfront.net/"
    "0af36a814f9a3137fbb4_titiltei_319489972596_1794000000/720p60/0.ts"
)


@pytest.fixture()
def head_signed_in_the_path(tmp_path, monkeypatch):
    payload = b"PATH-SIGNED-BYTES"
    head_bytes = payload + b"\0" * (V._VOD_HEAD_MIN_BYTES - len(payload) + 1)
    bin_path = tmp_path / f"{_PLATFORM.lower()}_{_VID}_{_HEIGHT}.bin"
    bin_path.write_bytes(head_bytes)
    bin_path.with_suffix(".json").write_text(
        json.dumps(
            {
                "bytes": len(head_bytes),
                "height": _HEIGHT,
                "head_seconds": 6.0,
                "segments": [{"url": _DIR_A, "offset": 0, "length": len(payload)}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(V, "_vod_head_dir", lambda: tmp_path)
    monkeypatch.setattr(V, "_SEGMENT_INDEX", {})
    return payload


def test_a_rotated_PATH_token_still_finds_the_warmed_bytes(head_signed_in_the_path):
    got = V.lookup_segment(_session(), _DIR_B)
    assert got == head_signed_in_the_path, (
        "Twitch/Kick sign the rendition directory; the same segment with a fresh "
        "path signature must still come from disk"
    )


def test_a_rotated_path_never_matches_another_rendition(head_signed_in_the_path):
    assert V.lookup_segment(_session(), _DIR_OTHER_RUNG) is None, (
        "720p60/0.ts is a different byte stream from 160p30/0.ts"
    )
