"""The head hands over to upstream EXACTLY at its own byte boundary.

The warm tier's whole contract is "the first N bytes come from disk, everything
past them comes from the network" — and the byte where that flips is the ONLY
thing that decides whether a click is instant or cold. `_prog_head_range` carried
seven inline `assert`s and no formal test, so nothing watched it fail.

Measured 2026-11-15 (`runs/TC-20261027-preview-3s.md` §82): a warm click answered
26 ms (twitch) / 22 ms (kick) while a cold one was 590/344 ms, so this boundary is
the whole difference the user feels.
"""
from __future__ import annotations

import pytest

from services.preview.prog_head import _prog_head_range


HEAD = 100  # the cached head covers bytes [0, 100)
TOTAL = 1000


def test_a_request_inside_the_head_is_served_from_disk():
    assert _prog_head_range(None, HEAD, TOTAL) == (0, TOTAL - 1)
    assert _prog_head_range("bytes=0-", HEAD, TOTAL) == (0, TOTAL - 1)
    assert _prog_head_range("bytes=50-149", HEAD, TOTAL) == (50, 149)


def test_a_request_straddling_the_boundary_is_still_spliced():
    """The head serves its part; the proxy asks upstream for the rest.

    Clamping to HEAD rather than refusing the whole request is what makes the
    handover invisible: the player never sees a gap.
    """
    assert _prog_head_range("bytes=50-5000", HEAD, TOTAL) == (50, TOTAL - 1)


def test_NEGATIVE_a_request_PAST_the_head_is_upstream():
    """The arm that matters: warming must never claim bytes it does not hold.

    A player seeking past the warm window has to reach the network, and answering
    with head bytes here would serve the WRONG media — silent corruption, not a
    slow load.
    """
    assert _prog_head_range("bytes=100-", HEAD, TOTAL) is None
    assert _prog_head_range("bytes=100-200", HEAD, TOTAL) is None
    assert _prog_head_range("bytes=999-", HEAD, TOTAL) is None


@pytest.mark.parametrize("bad", ["bytes=500-100", "nonsense", "bytes=abc-"])
def test_NEGATIVE_a_malformed_range_falls_through_to_upstream(bad):
    assert _prog_head_range(bad, HEAD, TOTAL) is None


def test_an_EMPTY_header_means_the_whole_file_not_a_miss():
    """`""` is falsy, so it takes the no-Range path and asks for everything.

    That is correct HTTP (no Range header = 200 with the whole body) and this arm
    exists because the first version of this test asserted `None` here and FAILED:
    the behaviour was right and the expectation was wrong. Keeping the arm pins
    the distinction between "no Range" (`""`) and "unparseable Range" (`nonsense`).
    """
    assert _prog_head_range("", HEAD, TOTAL) == (0, TOTAL - 1)


def test_the_boundary_is_exactly_head_len_not_one_less():
    """Off-by-one on this boundary is a one-byte truncation nobody would notice
    until a decoder failed, so pin both sides of it by name."""
    assert _prog_head_range("bytes=99-", HEAD, TOTAL) == (99, TOTAL - 1)
    assert _prog_head_range("bytes=100-", HEAD, TOTAL) is None
