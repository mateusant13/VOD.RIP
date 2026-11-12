"""MIRROR of law family 7 of `bend_core/LAWS.bend` -- the stall decisions.

WHY A MIRROR EXISTS. `bend_core/LAWS.bend` proves statements over a MODEL of the
watchdog. A proof over a model says nothing about the production code unless the
model is BOUND to it, and the only binding that counts is one that FAILS when the
production code drifts. This file is that binding: it calls the REAL production
helpers over the same domain the laws quantify and asserts the laws' statements.

THE LAWS (verbatim from `bend_core/LAWS.bend`):

  an_under_floor_pull_is_dead:
      the pull is dead exactly when the window delivered less than the floor
  a_pull_at_the_floor_is_alive:
      the floor boundary belongs to the healthy side
  a_stall_at_the_threshold_parks_the_row:
      a stall at the threshold parks the row out of the claim order
  a_stall_below_the_threshold_backs_off:
      below the threshold the row backs off
  a_stall_never_ends_the_row:
      a stall never yields a terminal verdict

THE WITNESSED RED. These are the real defects the owner paid for (measured
2026-11-09: one twitch row held the only fetch slot for 30 h at 0.16 MB/s write
and 0.00 MB/s read while 1285 rows queued behind it, `attempts` 0):

  * mutate `_stall_is_dead` to `return False`      -> an_under_floor_pull_is_dead
  * mutate `<` to `<=` in `_stall_is_dead`         -> a_pull_at_the_floor_is_alive
  * mutate `>=` to `>` in `_stall_outcome`         -> a_stall_at_the_threshold_parks_the_row
  * mutate the else branch to `"park"`             -> a_stall_below_the_threshold_backs_off
  * set `_FETCH_STALL_FLOOR_BPS` back to `_FETCH_BYTES_PER_MEDIA_SEC`
                                                    -> test_the_floor_is_priced_at_a_density_the_puller_reaches
                                                       (the calibration defect, measured live 2026-11-09)

Each was applied to `backend/services/archive_transcribe.py` and this file was
watched FAILING before it was accepted.
"""
from __future__ import annotations

from services import archive_transcribe as at


def test_an_under_floor_pull_is_dead():
    """A window under the floor is dead; a window over it is alive."""
    floor = at._FETCH_STALL_FLOOR_BPS
    # 10 s of window, 1 byte/s delivered against a floor far above it.
    assert at._stall_is_dead(delta_bytes=10.0, elapsed_s=10.0, floor_bps=floor) is True
    assert at._stall_is_dead(
        delta_bytes=(floor + 1.0) * 10.0, elapsed_s=10.0, floor_bps=floor,
    ) is False


def test_a_pull_at_the_floor_is_alive():
    """The boundary belongs to the healthy side: exactly the floor is NOT dead."""
    floor = at._FETCH_STALL_FLOOR_BPS
    for elapsed in (0.5, 1.0, 10.0, 600.0):
        assert at._stall_is_dead(
            delta_bytes=floor * elapsed, elapsed_s=elapsed, floor_bps=floor,
        ) is False, f"the floor itself was judged dead at elapsed={elapsed}"


def test_the_floor_is_priced_at_a_density_the_puller_reaches():
    """A pull delivering REALTIME must be alive, at the density this box writes.

    The floor is one media-second of audio per wall second, so the byte rate it
    compares against is a DENSITY — and a density priced at the wrong end of the
    distribution turns "slower than realtime" into "slower than 1.12x realtime".

    MEASURED (live archive, 2026-11-09, the two parts the stalled rows left):
    151 257 088 B / 8 935.3 s = 16 928.0, and 82 051 072 B / 4 670.064 s =
    17 569.5 B per media second. The floor used to be `_FETCH_BYTES_PER_MEDIA_SEC`
    (19 600, the DENSEST sample, right for the progress estimate and wrong here),
    so a pull at exactly realtime wrote 17 570 B/s = 0.90 of the floor and was
    aborted as a stall (the 21:12Z verdict: "no new audio for 122s").

    RED with the old floor: the `_stall_is_dead` assertion below flips to True.
    """
    realtime_bytes_per_s = 17_569.6      # the densest live part, at 1.00x
    dead_bytes_per_s = 3_300.0           # the live stalled window, ~0.19x

    assert at._FETCH_STALL_FLOOR_BPS <= realtime_bytes_per_s, (
        "the floor demands more than realtime at the density this box writes "
        "(floor %.0f > measured %.0f B/media-second) — a delivering pull is "
        "aborted as a stall" % (at._FETCH_STALL_FLOOR_BPS, realtime_bytes_per_s))
    assert at._FETCH_BYTES_PER_MEDIA_SEC > realtime_bytes_per_s, (
        "the progress ESTIMATE ceiling is no longer the densest sample; "
        "re-derive both numbers from the archive before trusting either")
    assert at._stall_is_dead(
        delta_bytes=realtime_bytes_per_s * 600.0, elapsed_s=600.0) is False, (
        "a pull delivering a media-second per wall second was judged dead")
    assert at._stall_is_dead(
        delta_bytes=dead_bytes_per_s * 120.0, elapsed_s=120.0) is True, (
        "the measured dead trickle (0.19x realtime) must still be killed")


def test_a_stall_at_the_threshold_parks_the_row():
    """Park exactly at, and above, the configured threshold."""
    limit = at._STALL_PARK_AFTER
    assert at._stall_outcome(limit) == "park"
    assert at._stall_outcome(limit + 1) == "park"


def test_a_stall_below_the_threshold_backs_off():
    """Every stall below the threshold earns the backoff, never the park."""
    limit = at._STALL_PARK_AFTER
    for stalls in range(1, limit):
        assert at._stall_outcome(stalls) == "backoff", stalls


def test_a_stall_never_ends_the_row():
    """No stall count produces a terminal verdict -- only park or backoff."""
    for stalls in range(0, at._STALL_PARK_AFTER * 3):
        assert at._stall_outcome(stalls) in ("park", "backoff"), stalls
