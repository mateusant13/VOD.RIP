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
