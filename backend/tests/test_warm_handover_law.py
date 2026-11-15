"""Mirror of LAW FAMILY 20: the warm-to-cold handover.

The laws (`bend_core/LAWS.bend`) say the segment decision is
`segment_source(has_head, in_prefix)`, where `in_prefix` is the already-computed
`start < len(head_bytes)` -- exactly what `services.preview.proxy._range_satisfiable`
computes. Three claims:

1. `a_seek_inside_the_prefix_is_served_from_the_head` -- while the player is inside
   the buffered window, the request never reaches the network. This is the warm
   window itself: it is why the click starts instant.
2. `a_seek_past_the_prefix_falls_through_to_cold` -- past the prefix the request
   goes upstream, so playback continues instead of being handed a truncated body.
3. `the_head_leg_never_answers_without_bytes` -- no head means the head leg can
   never answer, whatever the caller believes about the range.

This file binds those laws to the REAL production functions the proxy calls:
`services.preview.proxy._range_satisfiable` (the predicate the laws model) and
`_bytes_response_for_range` (the body it serves). The negative arm proves the
mirror can fail: it replaces the predicate with the tempting mutant ("we have a
head, so serve every range from it") and the same assertions must break.
"""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview import proxy  # noqa: E402

# A prefix the size of a warm head: 512 KiB is the measured order of magnitude
# (`titiltei` rows landed 460 788-562 120 B), so `len(prefix)` is a realistic
# boundary rather than a toy number.
PREFIX = b"x" * (512 * 1024)


def _served_from_head(data, range_header):
    """The production decision, spelled exactly as `hls.py` spells it.

    `hls.py:2355` is `head_bytes is not None and _range_satisfiable(head_bytes,
    range_header)`; this helper is that expression with the head handed in, so the
    mirror tests the real predicate and not a copy of it.
    """
    return data is not None and proxy._range_satisfiable(data, range_header)


def test_a_seek_inside_the_prefix_is_served_from_the_head():
    """Law 1: a range starting inside the buffer is served locally."""
    assert _served_from_head(PREFIX, "bytes=0-") is True
    assert _served_from_head(PREFIX, "bytes=1-") is True
    assert _served_from_head(PREFIX, f"bytes={len(PREFIX) - 1}-") is True
    # The no-Range case (a player's first request) is always servable.
    assert _served_from_head(PREFIX, None) is True


def test_a_seek_past_the_prefix_falls_through_to_cold():
    """Law 2: a range starting past the buffer must NOT be served from it."""
    assert _served_from_head(PREFIX, f"bytes={len(PREFIX)}-") is False
    assert _served_from_head(PREFIX, f"bytes={len(PREFIX) + 1}-") is False
    # A real seek 40 minutes into a VOD is far past any head.
    assert _served_from_head(PREFIX, "bytes=40000000-") is False


def test_the_head_leg_never_answers_without_bytes():
    """Law 3: no head, no local answer -- regardless of the range."""
    for rng in (None, "bytes=0-", "bytes=1-"):
        assert _served_from_head(None, rng) is False


def test_the_body_of_a_served_range_is_the_prefix_slice():
    """The served body is a PREFIX slice, never a fabricated or truncated body."""
    body, hdrs, status = proxy._bytes_response_for_range(PREFIX, "bytes=0-99")
    assert status == 206
    assert body == PREFIX[:100]
    assert hdrs["Content-Range"] == f"bytes 0-99/{len(PREFIX)}"


def test_negative_arm__serving_every_range_from_the_head_breaks_law_2(monkeypatch):
    """THE MIRROR CAN FAIL.

    The mutant is the simplification a warm optimizer writes: "we have a head, so
    answer from it". Under the mutant a seek past the prefix is served locally,
    which in production hands the player bytes from the START of the file for a
    request it made at minute 40 -- a wrong picture instead of playback.
    """
    monkeypatch.setattr(proxy, "_range_satisfiable", lambda data, _rng: data is not None)
    # Law 2 is now FALSE: the seek past the prefix is claimed as locally servable.
    assert _served_from_head(PREFIX, f"bytes={len(PREFIX) + 1}-") is True
    with pytest.raises(AssertionError):
        # The real claim, restated: the mutant must not satisfy it.
        assert _served_from_head(PREFIX, f"bytes={len(PREFIX) + 1}-") is False
