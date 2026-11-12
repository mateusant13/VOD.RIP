"""MIRROR for bend_core/LAWS.bend LAW FAMILY 13 -- the long-VOD window decision.

A law proves a statement over the MODEL; only a mirror binds that model to the
function production actually runs. This file binds the family to
`services.preview.long_vod_window.window_playlist`, which is what a preview GET
for a long VOD calls:

  a_relative_byterange_playlist_is_never_windowed
  the_window_decision_is_the_length_without_a_relative_range
      -> `window_playlist` answers None for a LONG body whose `#EXT-X-BYTERANGE`
         carries no offset (dropping that fragment would serve bytes the manifest
         never meant), and answers a window for the same body once the ranges are
         offset-carrying.
  a_window_never_serves_a_position_it_starts_after
  the_serving_decision_is_the_start_at_or_before_and_the_cover
      -> the returned `start_sec` is <= the requested position AND the kept
         entries span it: `start <= position < start + covered`.

WATCHED RED (2026-11-12). With `if relative_range or len(entries) <= ...` reduced
to the length test alone, the byterange arm fails (a body is windowed that must
not be). With the start loop advanced one entry further (`pos + durations[start] <
target`), the covering arm fails: the window starts after the second the slider
asked for and the player lands in a hole.
"""

from __future__ import annotations

import pytest

from services.preview import long_vod_window as W


def _long_body(segment_sec: float = 10.0, count: int = 2_100, byterange: str = "") -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-TARGETDURATION:12",
        '#EXT-X-MAP:URI="init.mp4"',
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for i in range(count):
        if byterange:
            lines.append("#EXT-X-BYTERANGE:" + (byterange % i if "%" in byterange else byterange))
        lines.append(f"#EXTINF:{segment_sec:.3f},")
        lines.append(f"{i}.m4s")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _covered(body: str) -> float:
    total = 0.0
    for line in body.splitlines():
        if line.startswith("#EXTINF:"):
            total += float(line.split(":", 1)[1].split(",", 1)[0])
    return total


def test_a_long_body_is_windowed_and_an_offset_carrying_range_still_is():
    """the_window_decision_is_the_length_without_a_relative_range (positive half)."""
    body, start = W.window_playlist(_long_body(byterange="4000@%d000"), position_sec=900.0)
    assert start >= 0.0
    assert "#EXT-X-VODRIP-WINDOW-START:" in body
    assert body.rstrip().endswith("#EXT-X-ENDLIST")


def test_a_relative_byterange_playlist_is_never_windowed():
    """a_relative_byterange_playlist_is_never_windowed + the extensional pin."""
    relative = _long_body(byterange="4000")  # no `@offset`: relative to the previous range
    assert W.window_playlist(relative, position_sec=900.0) is None
    # The same body with offsets is windowable: the refusal is the RANGE SHAPE, not length.
    assert W.window_playlist(_long_body(byterange="4000@%d000"), position_sec=900.0) is not None
    # And a short body is never windowed whatever its ranges look like.
    assert W.window_playlist(_long_body(count=3), position_sec=10.0) is None


@pytest.mark.parametrize("position", [0.0, 5.0, 61.0, 999.0, 20_990.0])
def test_a_window_never_serves_a_position_it_starts_after(position: float):
    """a_window_never_serves_a_position_it_starts_after + the cover (extensional)."""
    body, start = W.window_playlist(_long_body(), position_sec=position)
    assert start <= position, f"window starts at {start} for position {position}: a hole"
    covered = _covered(body)
    assert covered > 0.0
    assert start + covered >= position, (
        f"kept entries cover {start}..{start + covered}, position {position} is outside"
    )
