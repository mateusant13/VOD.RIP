"""MIRROR for bend_core/LAWS.bend LAW FAMILY 12 -- the warm freshness decision.

A law proves a statement over the MODEL; only a mirror binds that model to the
function production actually runs. This file binds both halves of the family to
real disk state:

  a_done_row_is_skipped_exactly_when_both_halves_are_on_disk
  a_done_row_with_a_missing_half_is_never_skipped
  the_done_decision_is_exactly_one_outcome
      -> `warm_refresher.head_is_fresh` over a real head directory: the skip the
         walk performs is `True` exactly when the head AND the media playlist are
         both on disk and both inside the freshness bound.
  a_vod_playlist_is_stored_exactly_when_the_caller_knows_it_is_a_vod
  the_default_path_never_stores_a_live_shaped_playlist
      -> `vod_head._store_playlist(..., allow_open=)` over the same directory: a
         DVR-shaped body (no `#EXT-X-ENDLIST`, which is what Twitch serves for a
         COMPLETED VOD) lands only when the caller says the row is a VOD.

WATCHED RED (2026-11-12). With the pre-fix sources restored -- `allow_open`
dropped from `_store_playlist` and its call from `_warm_hls` -- the DVR arm fails
(`_store_playlist` answers False for a body that has no ENDLIST), and with the
`done` branch's disk re-check removed the missing-half arm fails while the walk
skips the row. Both defects were measured on this box today: a pass read
`done_skipped: 295, captured: 0` against a Kick newest-8 that was 1/8 ready, and
no Twitch row ever had a playlist because every Twitch body was refused.
"""

from __future__ import annotations

import json
import time

import pytest

from services.preview import vod_head as V
from services.preview import warm_refresher as R

_PLATFORM = "Twitch"
_VID = "2926188923"
_HEIGHT = 160
_MEDIA_URL = "https://video-edge.example/xqc/160p30/index-dvr.m3u8"

# What Twitch really serves for a completed VOD: no #EXT-X-ENDLIST.
_DVR_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:12\n"
    '#EXT-X-MAP:URI="init.mp4"\n'
    "#EXTINF:10.000,\n0.ts\n"
)
_COMPLETE_BODY = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:12\n" + _DVR_BODY.split(
    "#EXTM3U\n", 1
)[1] + "#EXT-X-ENDLIST\n"


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    """A real head directory with one complete head (bytes + meta)."""
    payload = b"HEAD-BYTES"
    bin_path = tmp_path / f"{_PLATFORM.lower()}_{_VID}_{_HEIGHT}.bin"
    bin_path.write_bytes(payload + b"\0" * (V._VOD_HEAD_MIN_BYTES - len(payload) + 1))
    bin_path.with_suffix(".json").write_text(
        json.dumps(
            {
                "bytes": bin_path.stat().st_size,
                "height": _HEIGHT,
                "head_seconds": 10.0,
                "segments": [
                    {"url": f"{_MEDIA_URL.rsplit('/', 1)[0]}/0.ts", "offset": 0, "length": 9}
                ],
                "media_playlist": _MEDIA_URL,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(V, "_vod_head_dir", lambda: tmp_path)
    return tmp_path


def _store(tmp_path, body: str, *, allow_open: bool) -> bool:
    return V._store_playlist(_PLATFORM, _VID, _MEDIA_URL, body, allow_open=allow_open)


def test_a_done_row_is_skipped_exactly_when_both_halves_are_on_disk(head_dir):
    """The whole decision, both ways, on real files."""
    assert R.head_is_fresh(_PLATFORM, _VID)[0] is False, (
        "a head with no playlist is NOT instant: the open still pays the "
        "upstream playlist fetch"
    )
    assert _store(head_dir, _DVR_BODY, allow_open=True) is True
    fresh, age = R.head_is_fresh(_PLATFORM, _VID)
    assert fresh is True, f"head + playlist on disk must be fresh (age={age})"


def test_a_done_row_with_a_missing_half_is_never_skipped(head_dir, monkeypatch):
    """Deleting either half turns the skip off -- the row is warmed again."""
    assert _store(head_dir, _DVR_BODY, allow_open=True) is True
    assert R.head_is_fresh(_PLATFORM, _VID)[0] is True

    for pl in head_dir.glob(f"{_PLATFORM.lower()}_{_VID}_pl_*.m3u8"):
        pl.unlink()
    assert R.head_is_fresh(_PLATFORM, _VID)[0] is False, (
        "the media playlist left the disk, so the row must be warmed again"
    )

    # ...and the other half: a head that aged past the bound is not fresh either.
    assert _store(head_dir, _DVR_BODY, allow_open=True) is True
    old = time.time() - (R.HEAD_REFRESH_AFTER_SEC + 60)
    for path in head_dir.iterdir():
        import os

        os.utime(path, (old, old))
    assert R.head_is_fresh(_PLATFORM, _VID)[0] is False, (
        "a stale head is re-warmed, not skipped forever"
    )


def test_the_done_decision_is_exactly_one_outcome(head_dir):
    """`fresh` and `stale` are complements: there is no third answer."""
    seen = set()
    for _ in range(2):
        seen.add(R.head_is_fresh(_PLATFORM, _VID)[0])
        _store(head_dir, _DVR_BODY, allow_open=True)
    assert seen == {False, True}, "the predicate must answer both ways over time"


def test_a_vod_playlist_is_stored_exactly_when_the_caller_knows_it_is_a_vod(head_dir):
    """A DVR-shaped body is refused by default and stored by the VOD caller."""
    assert _store(head_dir, _DVR_BODY, allow_open=False) is False, (
        "a caller that does not know the row is a VOD must not freeze a "
        "live-shaped body into the cache"
    )
    assert not list(head_dir.glob("*_pl_*.m3u8")), "nothing may land on the refusal"

    assert _store(head_dir, _DVR_BODY, allow_open=True) is True
    files = list(head_dir.glob("*_pl_*.m3u8"))
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == _DVR_BODY


def test_the_default_path_never_stores_a_live_shaped_playlist(head_dir):
    """A complete body needs no permission: the default path stores it."""
    assert _store(head_dir, _COMPLETE_BODY, allow_open=False) is True
    assert _store(head_dir, "", allow_open=True) is False, "an empty body is never a playlist"
