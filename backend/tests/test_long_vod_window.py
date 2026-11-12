"""Long-VOD window: text rules, threshold and position state (no network)."""
from types import SimpleNamespace

import pytest

from services.preview import long_vod_window as lw


def _playlist(segments: int, duration: str = "12.500") -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:15",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for i in range(segments):
        lines.append("#EXTINF:" + duration + ",")
        lines.append(f"seg{i}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _session(**kw):
    base = {
        "is_live": False,
        "dash_window_hls": False,
        "platform": "Kick",
        "crop_start": 0.0,
        "archive_entry_url": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_a_short_playlist_is_left_byte_identical():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS)
    assert lw.window_playlist(text, 0.0) is None
    assert lw.is_long_vod_playlist(text) is False


def test_a_growing_vod_is_never_windowed():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1).replace("#EXT-X-ENDLIST\n", "")
    assert lw.is_long_vod_playlist(text) is False
    assert lw.window_playlist(text, 0.0) is None


def test_the_window_follows_the_position_and_keeps_the_vod_tail():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1)
    window, start = lw.window_playlist(text, 3600.0)
    assert window is not None
    lines = window.splitlines()
    # 3600 / 12.5 = segment 288, the one containing the position.
    assert lines[lines.index("#EXT-X-MEDIA-SEQUENCE:288") - 0] == "#EXT-X-MEDIA-SEQUENCE:288"
    assert "seg288.ts" in lines
    assert "seg0.ts" not in lines
    # The one exact anchor: 288 segments x 12.5 s.
    assert start == 3600.0, start
    assert window.count("#EXTINF:") == 5  # 60 s of 12.5 s segments
    assert lines[-1] == "#EXT-X-ENDLIST"
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in lines


def test_media_sequence_rhymes_with_the_dropped_prefix():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1).replace(
        "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-MEDIA-SEQUENCE:1000"
    )
    window, start = lw.window_playlist(text, 0.0)
    assert "#EXT-X-MEDIA-SEQUENCE:1000" in window


def test_an_absolute_byterange_is_preserved_verbatim():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1).replace(
        "#EXTINF:12.500,\nseg0.ts", "#EXT-X-BYTERANGE:812@0\n#EXTINF:12.500,\nseg0.ts"
    )
    window, start = lw.window_playlist(text, 0.0)
    assert "#EXT-X-BYTERANGE:812@0" in window


def test_an_offsetless_byterange_refuses_the_window():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1).replace(
        "#EXTINF:12.500,\nseg0.ts", "#EXT-X-BYTERANGE:812\n#EXTINF:12.500,\nseg0.ts"
    )
    assert lw.window_playlist(text, 0.0) is None


def test_a_key_rotation_before_the_window_is_carried_into_it():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1).replace(
        "#EXTINF:12.500,\nseg5.ts",
        '#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXTINF:12.500,\nseg5.ts',
    )
    window, start = lw.window_playlist(text, 3600.0)
    assert window.count('#EXT-X-KEY:METHOD=AES-128,URI="k.key"') == 1
    # …and the carried tag precedes the first kept fragment.
    assert window.index('#EXT-X-KEY:') < window.index("seg288.ts")


def test_segment_count_cap_holds_for_tiny_segments():
    text = _playlist(lw.LONG_VOD_WINDOW_SEGMENTS + 1, duration="0.100")
    window, start = lw.window_playlist(text, 0.0)
    assert window.count("#EXTINF:") == lw.LONG_VOD_WINDOW_MAX_SEGMENTS


@pytest.mark.parametrize(
    "session,expected",
    [
        (_session(), True),
        (_session(is_live=True), False),
        (_session(dash_window_hls=True), False),
        (_session(platform="YouTube"), False),
    ],
)
def test_windowable_gate(session, expected):
    assert lw.windowable(session, "https://cdn/media.m3u8") is expected


def test_the_position_defaults_to_the_crop_start_and_then_sticks():
    session = _session(crop_start=120.0)
    assert lw.window_position(session) == 120.0
    assert lw.set_window_position(session, 3600.0) == 3600.0
    assert lw.window_position(session) == 3600.0
    assert lw.was_served(session) is False
    lw.mark_served(session)
    assert lw.was_served(session) is True

def test_the_position_rides_the_resource_id_so_a_seek_costs_one_request():
    """`<rid>@<sec>` is how the client asks for a new window (proxy.resolve_upstream).

    The position must arrive on the SAME request that fetches the playlist: a
    separate round trip before the reload would put a network hop between the
    user's drag and the byte that starts the new window.
    """
    from services.preview.proxy import _split_window_position

    assert _split_window_position("deadbeef") == ("deadbeef", None)
    assert _split_window_position("deadbeef@3600") == ("deadbeef", 3600.0)
    assert _split_window_position("deadbeef@3600.500") == ("deadbeef", 3600.5)
    # Segment ids and any id whose tail is not a number resolve unchanged.
    assert _split_window_position("deadbeef@junk") == ("deadbeef@junk", None)
    assert _split_window_position("@3600") == ("@3600", None)
    assert _split_window_position("deadbeef@-5") == ("deadbeef", 0.0)
