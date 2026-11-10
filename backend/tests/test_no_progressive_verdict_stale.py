"""A `no_progressive` verdict must die when the resolve that wrote it is repaired.

MEASURED 2026-11-10 on this box's 13 live verdicts (`H:/VOD.RIP-data/kd_preview/
prog_head/*.noprog.json`), re-classified through the app's own resolve with the
raw-list fallback in place:

    9Lf_n7Lc5O8  -> progressive h=360 fmt=18               18.3s
    FN8OKT8yglY  -> progressive h=360 fmt=progressive-18    0.8s
    FiSLExYsHpo  -> progressive h=360 fmt=progressive-18    1.8s
    Og2pUxYZAA4  -> progressive h=360 fmt=18                7.2s
    T1F1QZxXh3c  -> progressive h=144 fmt=progressive-18    2.4s
    b54wR97srB0  -> progressive h=640 fmt=progressive-18    0.9s
    nltIgsramMI  -> progressive h=360 fmt=18                7.7s
    qIbR9JBFwU4  -> progressive h=144 fmt=progressive-18    0.6s
    yKn-iHEpw6Q  -> progressive h=360 fmt=progressive-18    0.5s
    YqdjrrYR_VQ / b4X7Szb8fH0 / wdMArdE7vtA / y6ofjcTl5x0  -> still NONE
    TOTAL muxed=9 dash=0 still-none=4 of 13

Nine rows carried a class their own muxed file disproves, and the refresher's plan
SKIPPED every one of them (`counts["no_progressive"]`), so nothing re-warmed them
and nothing ever cleared the file: the 6 h TTL was the only thing that could, and
each pass spent a resolve per pass before the classifier was repaired.

The two arms below are the two halves of the fix, and each fails on the pre-fix
code (the first on the missing clear, the second on the raw-verdict veto).
"""
from __future__ import annotations

import json
import time

import pytest

from services.preview import prog_head, warm_refresher


def _fmt(**kw) -> dict:
    row = {
        "format_id": "x",
        "url": "https://rr1---sn-x.googlevideo.com/videoplayback?x=1",
        "protocol": "https",
        "ext": "mp4",
        "height": 0,
        "vcodec": "none",
        "acodec": "none",
        "tbr": 500.0,
    }
    row.update(kw)
    return row


class _Deps:
    """The three calls `_head_tier` makes, answered from the raw format list."""

    def __init__(self, formats, *, info_extra=None):
        self._formats = formats
        self._info = {"formats": formats, "duration": 120.0}
        self._info.update(info_extra or {})

    def resolve_stream_info(self, url, prefer_height=0, force_fresh=False):
        return ("", {}, "youtube", [], "progressive", dict(self._info))

    def progressive_variants(self, info):
        # The production predicate is `_deduped_progressive_variants`: it answers
        # one MUXED row per height and it never counts a manifest (`hls-*`) row as
        # a file, which is the whole point of the live arm below.
        return [
            f
            for f in info.get("formats") or []
            if (f.get("protocol") or "") in ("https", "http")
            and (f.get("vcodec") or "none") != "none"
            and (f.get("acodec") or "none") != "none"
        ]

    def pick_variant_by_height(self, pairs, prefer_height):
        for height, url in pairs:
            if height and url:
                return url
        return ""


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    prog_head.invalidate_prog_head_index()
    return tmp_path


def _muxed(height: int = 360) -> dict:
    return _fmt(
        format_id=f"progressive-{height}",
        height=height,
        vcodec="avc1",
        acodec="mp4a",
        protocol="https",
    )


def test_a_proven_muxed_tier_deletes_the_stale_verdict(store):
    vid = "9Lf_n7Lc5O8"
    url = f"https://www.youtube.com/watch?v={vid}"
    verdict = prog_head._no_prog_path(vid, 360)
    verdict.parent.mkdir(parents=True, exist_ok=True)
    verdict.write_text(
        json.dumps({"ts": time.time(), "reason": "no_muxed_progressive"}),
        encoding="utf-8",
    )
    assert verdict.is_file()

    tier = prog_head._head_tier(url, 360, _Deps([_muxed(360)]), force_fresh=True)

    assert tier is not None and tier.kind == "progressive"
    # The class is disproved by a resolve in the SAME call that proved the tier.
    assert not verdict.is_file()
    assert prog_head.head_mode(url, 360) != "no_progressive"


def test_the_plan_is_not_vetoed_by_a_verdict_a_head_disproves(store):
    vid = "FN8OKT8yglY"
    url = f"https://www.youtube.com/watch?v={vid}"
    verdict = prog_head._no_prog_path(vid, 360)
    verdict.parent.mkdir(parents=True, exist_ok=True)
    verdict.write_text(
        json.dumps({"ts": time.time(), "reason": "no_muxed_progressive"}),
        encoding="utf-8",
    )

    # A verdict with nothing on disk is still a class: the row is skipped.
    assert warm_refresher._youtube_head_unwarmable(url) is True

    # A head on disk outranks it, and reading it clears the contradiction. The
    # head is placed by the PRODUCTION writer, so the arm proves the real shape
    # (`dash_mux` meta, `total`, its own byte floor) and not a hand-made file.
    produced = store / "head.part.mp4"
    produced.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * 127_445)
    assert prog_head._register_dash_head(
        vid, 360, produced, muxed_height=360, planned_seconds=7.0
    ) is True
    # The writer itself clears the verdict; write one back to prove the STATUS
    # route clears it too, which is the path a leg that never re-warmed the row
    # actually walks.
    verdict.write_text(
        json.dumps({"ts": time.time(), "reason": "no_muxed_progressive"}),
        encoding="utf-8",
    )

    assert warm_refresher._youtube_head_unwarmable(url) is False
    assert not verdict.is_file()


def test_a_live_row_gets_no_verdict_at_all(store):
    """A stream has no file to prefix, so "no progressive tier" is a category error.

    MEASURED 2026-11-10: `wdMArdE7vtA` and `y6ofjcTl5x0` resolve `is_live:True`,
    `duration:0`, 7 muxed HLS rows and no HTTPS pair. The warm wrote a 6 h
    `no_progressive` verdict for both, so the leg skipped them as a class while the
    LIVE path was the one that warms them, and the gate could not tell the two
    apart.
    """
    vid = "wdMArdE7vtA"
    url = f"https://www.youtube.com/watch?v={vid}"
    hls = [
        _fmt(format_id=f"hls-{h}", protocol="m3u8_native", height=h, vcodec="avc1", acodec="mp4a")
        for h in (144, 240, 360, 480, 720, 1080)
    ]
    deps = _Deps(hls, info_extra={"is_live": True, "duration": 0})

    assert prog_head._head_tier(url, 360, deps, force_fresh=True) is None
    assert prog_head._no_prog_path(vid, 360).is_file() is False

    # AND THE SAME ROW WITH A MUXED ROW IN THE ANSWER IS STILL NOT A HEAD: a DVR
    # window can carry one, and the check sits before the classification for
    # exactly this case (w12:pB, 2026-11-10: "the predicate belongs at the door").
    deps_muxed = _Deps([_muxed(360)] + hls, info_extra={"is_live": True, "duration": 0})
    assert prog_head._head_tier(url, 360, deps_muxed, force_fresh=True) is None
    assert prog_head._no_prog_path(vid, 360).is_file() is False
