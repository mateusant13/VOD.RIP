"""A DASH-only row gets a real head on disk instead of being declared unwarmable.

MEASURED 2026-11-10 (`VfJedNCmmIU`, live ANDROID_VR player answer): 6 video-only
adaptive rows and NOT ONE format carrying both codecs, so the progressive head
warm could never serve the row — `prog_head_status` answered `ready:false`
forever and the refresher reported the class as unwarmable. The DASH head is
produced by muxing the first `_DASH_HEAD_SEC` of the video-only tier with its
audio counterpart, and everything below runs without a network or an ffmpeg.

Each arm here fails on a REAL defect measured today, named in its comment.
"""
from __future__ import annotations

import json
import time

import pytest

from services.preview import prog_head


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


def _video(height: int, vcodec: str = "avc1", tbr: float = 500.0) -> dict:
    return _fmt(format_id=f"adaptive-{height}-{vcodec}", height=height, vcodec=vcodec, tbr=tbr)


def _audio(tbr: float = 128.0) -> dict:
    return _fmt(format_id="audio-140", acodec="mp4a", ext="m4a", tbr=tbr)


def _produced(path, size: int):
    """A plausible mux output: ftyp + filler, no readable duration."""
    path.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * (size - 12))
    return path


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    # Every store arm below is about the STORE, not about ffprobe: the real
    # probe is one subprocess per head and its fallback already has its own arm.
    monkeypatch.setattr(prog_head, "_probe_head_seconds", lambda _p: 7.03)
    prog_head.invalidate_prog_head_index()
    return tmp_path


# --- the pure classifier ----------------------------------------------------

def test_needs_dash_head_says_yes_only_without_any_muxed_row():
    # A muxed row means the progressive warm can capture it: muxing a second file
    # would double the upstream cost for a row that is already warmable.
    assert prog_head.needs_dash_head([_video(360), _audio()], None) is True
    assert prog_head.needs_dash_head([_video(360), _audio()], _audio()) is True
    muxed = _fmt(format_id="progressive-18", height=360, vcodec="avc1", acodec="mp4a")
    assert prog_head.needs_dash_head([muxed, _video(720), _audio()], _audio()) is False
    # Video-only rows and NO audio anywhere: nothing to mux, so not a DASH row.
    assert prog_head.needs_dash_head([_video(360)], None) is False
    # A manifest row is not a file; it must neither prove nor deny a pair.
    manifest = _fmt(format_id="hls-720", protocol="m3u8_native", height=720, vcodec=None, acodec=None)
    assert prog_head.needs_dash_head([manifest], None) is False


def test_needs_dash_head_accepts_the_audio_that_lives_outside_formats():
    """`_formats_from_adaptive` keeps video rows only; the audio is tagged.

    MEASURED 2026-11-10 (`wdMArdE7vtA`): the answer was 6 video-only formats and
    the only audio was `yt_info["_preview_audio_format"]`. Reading `formats` alone
    said "nothing to mux" for a row that had a perfect pair.
    """
    assert prog_head.needs_dash_head([_video(360)], _audio()) is True


def test_dash_pair_prefers_h264_over_a_smaller_av1_tier():
    """Size alone picked the tier whose slice muxed into an unreadable file.

    MEASURED 2026-11-10 (`VfJedNCmmIU`): the 144p AV1 row (itag 394, 112 kbit/s)
    is half the bytes of the 360p H.264 one, and its byte-range slice muxed with
    "moov atom not found" after 3.4 s; the H.264 tier muxed in 484 ms with no
    re-encode.
    """
    rows = [_video(144, "av01", 112.0), _video(360, "avc1", 811.0), _audio()]
    video, audio, height = prog_head.dash_pair(rows, 720)
    assert video["format_id"] == "adaptive-360-avc1"
    assert audio["format_id"] == "audio-140"
    assert height == 360


def test_dash_pair_picks_the_cheapest_tier_below_the_requested_height():
    """The head is a PREFIX, so the smallest tier at/below the height is enough.

    `_dash_height`'s contract: the smallest height at or below the request, else
    the smallest one above it.
    """
    rows = [_video(144), _video(240), _video(720), _audio()]
    video, _audio_row, height = prog_head.dash_pair(rows, 360)
    assert (video["height"], height) == (144, 144)
    # Below every tier: the smallest above is the only possible head.
    assert prog_head.dash_pair(rows, 100)[2] == 144
    # No audio-only row and no tagged audio -> no pair, never a video-only "head".
    assert prog_head.dash_pair([_video(360)], 360) is None


def test_codec_families_come_from_the_mime_not_from_a_constant():
    """Every video mime used to answer `avc1`, AV1 included.

    That lie made `_dash_video_needs_transcode`'s `av01` test unreachable and let
    `dash_pair` read the 144p AV1 tier as H.264 (see the arm above).
    """
    from services.youtube_innertube import _codecs_from_mime

    assert _codecs_from_mime('video/mp4; codecs="av01.0.05M.08"')[0] == "av01"
    assert _codecs_from_mime('video/mp4; codecs="avc1.64002A"')[0] == "avc1"
    assert _codecs_from_mime('video/mp4; codecs="avc1.42001E, mp4a.40.2"') == ("avc1", "mp4a")
    assert _codecs_from_mime("video/webm; codecs=\"vp9\"")[0] == "vp9"
    assert _codecs_from_mime("audio/webm; codecs=\"opus\"") == ("none", "opus")
    # A mime that says nothing about codecs keeps the historical default.
    assert _codecs_from_mime("video/mp4") == ("avc1", "none")


# --- the store --------------------------------------------------------------

def test_registering_a_dash_head_makes_the_status_answer_ready(store):
    produced = _produced(store / "head.part.mp4", 127_457)
    assert prog_head._register_dash_head(
        "VfJedNCmmIU", 360, produced, muxed_height=144, planned_seconds=7.0
    ) is True

    meta = json.loads((store / "prog_head" / "VfJedNCmmIU_360.json").read_text(encoding="utf-8"))
    assert meta["dash_mux"] is True
    assert meta["head_seconds"] == pytest.approx(7.03)
    assert meta["index_end"] == 0, "a muxed file has no index end to chase"
    assert meta["total"] == 127_457

    status = prog_head.prog_head_status("https://www.youtube.com/watch?v=VfJedNCmmIU")
    assert status["ready"] is True
    assert status["bytes"] == 127_457
    assert status["seconds"] >= 5.0


def test_a_dash_head_below_the_progressive_floor_is_still_a_head(store):
    """127 KB is a complete 7 s MP4, and the 256 KiB progressive floor hid it.

    MEASURED 2026-11-10: the first real DASH head (avc1 360p + itag-140, 7 s) was
    127 457 B and `_register_dash_head` dropped it as "outside [262144, ...]".
    """
    produced = _produced(store / "small.part.mp4", 40_000)
    assert prog_head._register_dash_head("abcVID12345", 360, produced) is True
    assert prog_head._prog_head_lookup("abcVID12345", 360) is not None
    assert prog_head.prog_head_status("https://www.youtube.com/watch?v=abcVID12345")["ready"] is True


def test_the_floor_is_meta_aware_not_globally_lowered(store):
    """The same 40 KB under a PROGRESSIVE meta must still read as a miss.

    Without this arm, "always store tiny heads" passes the arm above while
    breaking the progressive contract (a truncated moov slice would be served).
    """
    produced = _produced(store / "prog.part.mp4", 40_000)
    (store / "prog_head").mkdir(parents=True, exist_ok=True)
    (store / "prog_head" / "abcVID12345_360.bin").write_bytes(produced.read_bytes())
    (store / "prog_head" / "abcVID12345_360.json").write_text(
        json.dumps({"total": 40_000, "ts": time.time(), "bytes": 40_000,
                    "head_seconds": 6.0, "index_end": 12_000}),
        encoding="utf-8",
    )
    assert prog_head._prog_head_lookup("abcVID12345", 360) is None
    assert prog_head.prog_head_status("https://www.youtube.com/watch?v=abcVID12345")["ready"] is False


def test_a_truncated_mux_is_refused_and_leaves_nothing(store):
    produced = _produced(store / "cut.part.mp4", 20_000)
    assert prog_head._register_dash_head("abcVID12345", 360, produced) is False
    assert not (store / "prog_head" / "abcVID12345_360.bin").exists()
    assert not produced.exists()


def test_the_verdict_is_not_the_final_word_once_a_dash_head_exists(store):
    """`no_progressive` must stop being reported the moment bytes exist.

    MEASURED 2026-11-10 (live tier): `VfJedNCmmIU_360.noprog.json` was written 26
    minutes after a real head for the same row, and the row then read as a class
    its own head disproved.
    """
    prog_head.note_no_progressive_tier("abcVID12345", 360)
    assert prog_head.head_mode("https://www.youtube.com/watch?v=abcVID12345", 360) == "no_progressive"

    produced = _produced(store / "head.part.mp4", 40_000)
    assert prog_head._register_dash_head("abcVID12345", 360, produced) is True

    assert prog_head.no_progressive_tier("abcVID12345", 360) is False
    assert prog_head.head_mode("https://www.youtube.com/watch?v=abcVID12345", 360) == "progressive"
    # And a stale writer cannot put it back: the verdict must not contradict bytes.
    prog_head.note_no_progressive_tier("abcVID12345", 360)
    assert prog_head.no_progressive_tier("abcVID12345", 360) is False


def test_a_warm_with_a_head_on_disk_does_not_resolve_again(store):
    """The refresher calls the warm body directly; it must not pay a resolve.

    MEASURED 2026-11-10: the body re-resolved (an innertube race, 0.6-1.5 s) on
    every pass for rows that were already warm.
    """
    produced = _produced(store / "head.part.mp4", 127_457)
    assert prog_head._register_dash_head("abcVID12345", 360, produced, planned_seconds=7.0) is True

    def _boom(*_a, **_kw):
        raise AssertionError("the warm resolved a row whose head is on disk")

    deps = prog_head.ProgHeadDeps(
        resolve_stream_info=_boom,
        progressive_variants=lambda *_a, **_kw: [],
        pick_variant_by_height=_boom,
        merge_cookies=lambda headers, _url: headers,
        total_from_content_range=lambda _v: 0,
        open_upstream=_boom,
        active_height=lambda _s: 360,
    )
    started = time.monotonic()
    assert prog_head._youtube_prog_head_warm(
        "https://www.youtube.com/watch?v=abcVID12345", "abcVID12345", 360, deps
    ) is True
    assert time.monotonic() - started < 0.5


def test_the_click_path_can_find_the_dash_head_by_video_id(store):
    """The session mux consumes the head by (video, any tier) — not by height.

    `dash_head_path` is the one-line hook the click's own mux needs: a COMPLETE
    7 s file on disk instead of repeating the same two-stream ffmpeg with the
    player waiting. It must never hand back a PROGRESSIVE head (that one is a
    prefix, not a file).
    """
    produced = _produced(store / "head.part.mp4", 40_000)
    assert prog_head._register_dash_head("abcVID12345", 360, produced) is True
    head = prog_head.dash_head_path("abcVID12345")
    assert head is not None and head.name == "abcVID12345_360.bin"
    assert prog_head.dash_head_path("abcVID12345", 360) == head
    assert prog_head.dash_head_path("nope0000000") is None

    # A progressive head is a byte prefix of a multi-hour file: not this.
    (store / "prog_head" / "abcPROG0000_360.json").write_text(
        json.dumps({"total": 400_000, "ts": time.time(), "bytes": 300_000,
                    "head_seconds": 6.0, "index_end": 20_000}),
        encoding="utf-8",
    )
    (store / "prog_head" / "abcPROG0000_360.bin").write_bytes(b"\x00" * 300_000)
    assert prog_head.dash_head_path("abcPROG0000") is None
