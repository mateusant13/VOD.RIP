"""`_segment_index_for_time` must map a VOD timestamp to the segment holding it.

Regression: the walk short-circuited with ``or index == 0`` on the FIRST segment,
so every target returned 0. `_prewarm_session` (session.py:5826) warms
``_segment_index_for_time(text, crop_start)`` - a trimmed preview warmed segment 0
instead of the crop_start region, which is the one the player asks for first.
"""

import pytest

from services.preview.session import _segment_index_for_time


def make_playlist(segments: int, duration: float = 2.0) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
    for i in range(segments):
        lines.append(f"#EXTINF:{duration},")
        lines.append(f"seg{i}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines)


@pytest.mark.parametrize(
    "target,expected",
    [
        (0.0, 0),      # first segment
        (1.9, 0),      # inside the first
        (2.0, 1),      # exactly on the boundary belongs to the NEXT segment
        (3.0, 1),
        (4.0, 2),
        (9.0, 4),
        (999.0, 9),    # past the end -> last segment
        (-5.0, 0),     # clamped below zero
    ],
)
def test_index_tracks_the_target(target, expected):
    text = make_playlist(10)
    assert _segment_index_for_time(text, target) == expected


def test_parsed_path_agrees_with_the_text_path():
    text = make_playlist(10)
    parsed = __import__("services.preview.playlist", fromlist=["x"]).parse_playlist(
        text, "https://example.test/master.m3u8"
    )
    for target in (0.0, 1.9, 2.0, 3.0, 4.5, 19.0, 999.0):
        assert _segment_index_for_time(text, target, parsed=parsed) == _segment_index_for_time(
            text, target
        ), target
