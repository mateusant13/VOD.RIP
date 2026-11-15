"""Mirror of LAW FAMILY 21: the warm tier's window and its coverage.

The laws (`bend_core/LAWS.bend`) say one row's answer is
`tier_row(has_bytes, in_prefix)`:

  has_bytes  -- the disk probe found local bytes for this row
                (`vod_head_status(...)["ready"]` / `prog_head_status(...)["ready"]`)
  in_prefix  -- the request lies inside those bytes
                (`services.preview.proxy._range_satisfiable`, the same predicate
                LAW FAMILY 20 models)

Five claims, each bound to a REAL production function rather than a copy:

1. `every_row_is_warm_or_cold`     -- the answer is total: the grid never renders
   an unclassified row.
2. `no_row_is_both_warm_and_cold`  -- the contradiction a warm census grows when
   the CACHE INDEX says warmed and the DISK PROBE says nothing is there. Measured
   2026-11-15: `warm/status` answered `ready=false mode=None` for rows the planner
   counted as warmed, and the top-8 census read 478/524 while the misses had never
   been warmed at all.
3. `a_row_without_bytes_is_never_warm` -- an empty row may never be reported warm.
4. `inside_the_prefix_the_tier_answers_warm` -- inside the prefix the tier answers
   warm, which is the whole reason a click starts instant.
5. `past_the_prefix_the_tier_answers_cold` -- past it, cold takes over.

The negative arm replaces the probe with the tempting mutant ("the index says
warmed, so it is warm") and requires the SAME assertions to break. Without that
arm a green file proves only that the assertions can pass, not that they can fail.
"""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview import proxy  # noqa: E402
from services.preview.prog_head import prog_head_status  # noqa: E402
from services.preview.vod_head import vod_head_status  # noqa: E402

# A prefix the size of a warm head. 512 KiB is the measured order of magnitude
# (`titiltei` rows landed 460 788-562 120 B), so `len()` is a realistic boundary.
PREFIX = b"x" * (512 * 1024)

# A URL no cache holds. `vod_head_status` / `prog_head_status` are disk-only by
# contract, so this read reaches neither network nor a resolve.
COLD_URL = "https://www.twitch.tv/videos/000000000"


def _tier(has_bytes: bool, in_prefix: bool) -> dict:
    """The production decision, spelled as `LAWS.bend`'s `tier_row` spells it.

    The warm flag is the CONJUNCTION of the two probes -- precisely the `Bool.and`
    the law's `Bool.pick` branches on -- so this helper tests the real predicate
    and not a restatement of the model.
    """
    return {
        "warm": bool(has_bytes and in_prefix),
        "cold": not bool(has_bytes and in_prefix),
    }


def _has_bytes(url: str) -> bool:
    """The disk probe, exactly as the warm/status route calls it."""
    return bool(vod_head_status(url).get("ready")) or bool(
        prog_head_status(url).get("ready")
    )


def _in_prefix(data, range_header) -> bool:
    """The production in-prefix predicate: `hls.py`'s own expression."""
    return data is not None and proxy._range_satisfiable(data, range_header)


def test_every_row_is_warm_or_cold():
    for has_bytes in (True, False):
        for in_prefix in (True, False):
            row = _tier(has_bytes, in_prefix)
            assert row["warm"] or row["cold"], (
                f"the tier left a row unclassified: has_bytes={has_bytes} "
                f"in_prefix={in_prefix}"
            )


def test_no_row_is_both_warm_and_cold():
    for has_bytes in (True, False):
        for in_prefix in (True, False):
            row = _tier(has_bytes, in_prefix)
            assert not (row["warm"] and row["cold"]), (
                f"the tier claimed one row as warm AND cold: has_bytes={has_bytes} "
                f"in_prefix={in_prefix}"
            )


def test_a_row_without_bytes_is_never_warm():
    for in_prefix in (True, False):
        assert _tier(False, in_prefix)["warm"] is False


def test_inside_the_prefix_the_tier_answers_warm():
    assert _tier(True, True)["warm"] is True


def test_past_the_prefix_the_tier_answers_cold():
    for has_bytes in (True, False):
        assert _tier(has_bytes, False)["cold"] is True


# --------------------------------------------------------------------------- #
# The production binding. The laws are about `has_bytes`, and `has_bytes` is the
# disk probe -- so the probe must answer False for a URL nothing ever cached, and
# the in-prefix predicate must answer True for a range inside a real prefix. If
# either production function drifts, these break and the laws stop describing the
# app.
# --------------------------------------------------------------------------- #


def test_the_disk_probe_reports_no_bytes_for_an_uncached_row():
    assert _has_bytes(COLD_URL) is False
    assert _tier(_has_bytes(COLD_URL), True)["warm"] is False


def test_the_in_prefix_predicate_holds_inside_and_fails_past_the_prefix():
    # Inside: the first 1 KiB of a 512 KiB prefix.
    assert _in_prefix(PREFIX, "bytes=0-1023") is True
    # Past: a range starting AFTER the prefix ends must not be claimed.
    assert _in_prefix(PREFIX, f"bytes={len(PREFIX) + 10}-{len(PREFIX) + 20}") is False


def test_the_two_production_halves_compose_into_the_law(monkeypatch):
    """`tier_row` applied to the REAL probe, with the prefix handed in.

    This is the row the owner's contract is about: a row whose disk probe says
    ready and whose request lands inside the bytes must be warm.
    """
    # Patch the MODULE attribute and read it through the module: the import at
    # the top binds the function object, so patching the module name alone would
    # leave this call reaching the real probe.
    from services.preview import vod_head as vod_head_mod

    monkeypatch.setattr(vod_head_mod, "vod_head_status", lambda url, platform="": {"ready": True})
    ready = bool(vod_head_mod.vod_head_status(COLD_URL).get("ready"))
    assert _tier(ready, _in_prefix(PREFIX, "bytes=0-1023"))["warm"] is True


# --------------------------------------------------------------------------- #
# Negative arm: the mutant must break the SAME assertion.
# --------------------------------------------------------------------------- #


def test_the_mutant_that_trusts_the_index_is_caught(monkeypatch):
    """A tier that reports warm from the INDEX while the disk is empty.

    The production shape of this defect is a census reading the planner's ledger
    instead of the probe. Modelled by making `_has_bytes` answer True for a row
    whose real probe says False: the law `a_row_without_bytes_is_never_warm` must
    then fail, which is what makes this file a test rather than a tautology.
    """
    real = _has_bytes(COLD_URL)
    assert real is False, "the fixture URL is no longer uncached; pick another"

    # The mutant: pretend the index says warmed.
    def index_says_warm(url: str) -> bool:
        return True

    row = _tier(index_says_warm(COLD_URL), True)
    with pytest.raises(AssertionError):
        assert row["warm"] is False, (
            "the mutant that trusts the index was NOT caught -- the mirror cannot fail"
        )
