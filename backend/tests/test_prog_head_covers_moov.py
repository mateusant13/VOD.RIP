"""The progressive head cache must contain the bytes that answer `loadedmetadata`.

Measured 2026-10-21 on a live 7.5 h YouTube VOD (k3gYX1c0wKI), read through the
app's own proxy:

    box 'ftyp' at 0      size=24
    box 'moov' at 24     size=8407304   (8.02 MB)
    MOOV ENDS AT 8407328 bytes

The warm used to stop at a fixed 2 MiB, so it cached 6.4 MB less than the index
the browser has to parse before it can show a first frame. The browser then read
the remainder from the network: `loadedmetadata` landed at 7995 ms and `playing`
at 8223 ms on a session whose first byte arrived in 46 ms.

These tests pin the decision rule the warm loop now makes, including the case
that must NOT be chased (index in a trailer, i.e. `mdat` first) because chasing
it would download the entire VOD.
"""
from __future__ import annotations

import struct

import pytest

from services.preview import session as preview_session


def _box(kind: bytes, size: int) -> bytes:
    return struct.pack(">I", size) + kind


def _mp4(*boxes) -> bytes:
    out = b""
    for kind, payload in boxes:
        out += _box(kind, 8 + len(payload)) + payload
    return out


@pytest.fixture()
def constants():
    return preview_session


def test_a_leading_moov_sets_the_target_to_its_end():
    data = _mp4((b"ftyp", b"isom" * 4), (b"moov", b"x" * 8_000))

    end, decided = preview_session._prog_head_target(data)

    assert decided is True
    assert end == len(data)


def test_an_incomplete_moov_asks_for_more_bytes():
    data = _mp4((b"ftyp", b"isom"), (b"moov", b"x" * 8_000))

    end, decided = preview_session._prog_head_target(data[:-100])

    assert (end, decided) == (None, False), (
        "a prefix that ends inside the moov must never be mistaken for a "
        "finished head - that is the exact truncation this rule exists to stop"
    )


def test_a_one_byte_prefix_is_not_a_verdict():
    assert preview_session._prog_head_target(b"\x00\x00") == (None, False)


def test_mdat_first_means_the_index_is_a_trailer_and_must_not_be_chased():
    # What a non-faststart file looks like: ftyp, then the media data.
    data = _mp4((b"ftyp", b"isom"), (b"mdat", b"\x00" * 4096))

    end, decided = preview_session._prog_head_target(data)

    assert (end, decided) == (None, True), (
        "an mdat first means the moov is a trailer; chasing it would download "
        "the whole VOD to reach the index"
    )


def test_free_and_skip_boxes_before_the_moov_are_tolerated():
    data = _mp4(
        (b"ftyp", b"isom"),
        (b"free", b"\x00" * 16),
        (b"wide", b""),
        (b"moov", b"x" * 512),
    )

    end, decided = preview_session._prog_head_target(data)

    assert (end, decided) == (len(data), True)


def test_a_64_bit_box_size_is_read_from_the_extended_field():
    moov_payload = b"y" * 100
    # size32=1 + type + largesize(8) = a 16-byte header, then the payload.
    big = struct.pack(">I", 1) + b"moov" + struct.pack(">Q", 16 + len(moov_payload))
    data = _box(b"ftyp", 24) + b"\x00" * 16 + big + moov_payload

    end, decided = preview_session._prog_head_target(data)

    assert (end, decided) == (len(data), True)


def test_a_size_field_of_zero_settles_it_without_a_target():
    # size==0 means "runs to EOF" - there is no index boundary to trust.
    data = struct.pack(">I", 0) + b"ftyp" + b"\x00" * 32

    assert preview_session._prog_head_target(data) == (None, True)


def test_a_degenerate_size_cannot_loop_forever():
    data = struct.pack(">I", 3) + b"ftyp" + b"\x00" * 32

    assert preview_session._prog_head_target(data) == (None, True)


def test_the_file_cap_is_above_the_playback_head_and_inside_the_cache_budget():
    assert preview_session._PROG_HEAD_MAX_FILE_BYTES > preview_session._PROG_HEAD_BYTES
    assert (
        preview_session._PROG_HEAD_MAX_FILE_BYTES
        <= preview_session._PROG_HEAD_MAX_BYTES
    ), "one file may not exceed the whole cache budget"
    assert (
        preview_session._PROG_HEAD_MAX_FILE_BYTES
        > 8_407_328
    ), "the measured leading moov (8.02 MB) must fit inside the per-file cap"
