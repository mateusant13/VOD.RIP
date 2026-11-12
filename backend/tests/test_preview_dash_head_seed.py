"""The click's YouTube mux is seeded from a DASH head the warm pass already built.

SS178/SS179. `_ensure_youtube_preview_mux` runs a two-stream ffmpeg on the click
for a DASH-only row (no progressive tier exists: every video format is
`video only`). The warm leg already ran that same ffmpeg and stored a COMPLETE
`_DASH_HEAD_SEC` file, so the click can copy it — no upstream fetch, no mux.

The arms that matter are the refusals: a window that starts inside the media
must NOT be served by a 7 s head (short preview, silently), and a head that is
not a complete file must not be copied.

No network, no ffmpeg: `prog_head.dash_head_path` is monkeypatched to a temp
file, which is exactly the seam the production caller reads.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from services.preview import prog_head, session as preview_session


class _Session:
    """The surface `_seed_from_youtube_dash_head` reads."""

    def __init__(self, vod_url: str, crop_start: float = 0.0):
        self.vod_url = vod_url
        self.crop_start = crop_start
        self.crop_end = crop_start + 6.0


@pytest.fixture
def head(tmp_path, monkeypatch):
    path = tmp_path / "abc123_h360_head.mp4"
    path.write_bytes(b"\0" * (prog_head._DASH_HEAD_MIN_BYTES + 4096))
    monkeypatch.setattr(prog_head, "dash_head_path", lambda vid, height=0: path)
    return path


def test_a_dash_head_is_copied_for_a_window_that_starts_at_zero(tmp_path, head):
    out = tmp_path / "mux.mp4"
    got = preview_session._seed_from_youtube_dash_head(
        _Session("https://www.youtube.com/watch?v=VfJedNCmmIU"), out, 0.0)
    assert got == out
    assert out.read_bytes() == head.read_bytes(), "the head must be copied byte for byte"


def test_a_short_head_never_stands_in_for_a_window_that_starts_later(tmp_path, head):
    """The head covers [0, 7 s]; a 60 s offset window would be silently short."""
    out = tmp_path / "mux.mp4"
    got = preview_session._seed_from_youtube_dash_head(
        _Session("https://www.youtube.com/watch?v=VfJedNCmmIU", crop_start=60.0), out, 60.0)
    assert got is None
    assert not out.exists()


def test_an_incomplete_head_is_refused(tmp_path, monkeypatch):
    """A truncated head is not a playable file: the floor is 32 KiB for DASH."""
    small = tmp_path / "small_head.mp4"
    small.write_bytes(b"\0" * 1024)
    monkeypatch.setattr(prog_head, "dash_head_path", lambda vid, height=0: small)
    out = tmp_path / "mux.mp4"
    assert preview_session._seed_from_youtube_dash_head(
        _Session("https://www.youtube.com/watch?v=VfJedNCmmIU"), out, 0.0) is None
    assert not out.exists()


def test_no_head_means_no_copy_and_no_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "dash_head_path", lambda vid, height=0: None)
    out = tmp_path / "mux.mp4"
    assert preview_session._seed_from_youtube_dash_head(
        _Session("https://www.youtube.com/watch?v=VfJedNCmmIU"), out, 0.0) is None
    assert not out.exists()
