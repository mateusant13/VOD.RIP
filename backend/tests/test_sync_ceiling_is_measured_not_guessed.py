"""The sync ceiling is a MEASURED number, and the measurement that rules is the CLICK.

Two paired A/Bs exist and they disagree, so the file says which one wins:

  2026-10-15 (sync completion, poll lane at 2 booth arms):
      sync3 n=5 median  6 120 ms     sync2 n=5 median 15 606 ms
  2026-11-07 (a card press while the wave runs, probe-card-vs-wave.mjs):
      at 3 -> 3 755 ms before this file's yield existed, 3 113-3 307 ms after,
              and one arm never reached a frame;
      at 2 -> 1 286-1 372 ms.

The incremental sync is background work with no deadline; a click has one. So
the ceiling is 2 and the accepted cost is the slower sweep (15.6 s instead of
6.1 s, invisible: the grid is served from the persisted snapshot meanwhile).

This test pins the measured value AND the seam the A/B needs, so a future
experiment can move the ceiling without touching a call site.

RED ARM: set SYNC_MAX_IN_FLIGHT to 3 and test_sync_ceiling_is_the_measured_value
fails; hardcode `Math.min(3, ...)` again and the seam test fails.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "src" / "App.tsx"

_SEAM = "function syncMaxInFlight(fallback: number = SYNC_MAX_IN_FLIGHT): number {"


def _ceiling() -> int:
    text = APP.read_text(encoding="utf-8")
    m = re.search(r"^const SYNC_MAX_IN_FLIGHT = (\d+);", text, re.M)
    assert m, "SYNC_MAX_IN_FLIGHT is not defined in App.tsx"
    return int(m.group(1))


def test_sync_ceiling_is_the_measured_value():
    """RED: set SYNC_MAX_IN_FLIGHT = 3 and this fails - the click A/B measured it worse."""
    assert _ceiling() == 2, (
        "SYNC_MAX_IN_FLIGHT is %d; the click A/B measured 2 (1 286-1 372 ms to a "
        "card press) vs 3 (3 113-3 755 ms, one arm with no frame at all). The sync "
        "slower by 15.6 s vs 6.1 s is the price, and a background sweep has no deadline."
        % _ceiling()
    )


def test_the_sync_wave_goes_through_the_seam():
    """RED: hardcode Math.min(3, ...) again and the A/B can no longer move it."""
    text = APP.read_text(encoding="utf-8")
    # The wave takes the ceiling as its parameter and DEFAULTS it to the seam:
    # `runIncrementalChannelSync(maxInFlight: number = syncMaxInFlight())` then
    # `Math.min(maxInFlight, tasks.length)`. Pinning the old one-line call shape
    # reddened on a refactor that kept the invariant, so the halves are pinned
    # separately.
    assert "maxInFlight: number = syncMaxInFlight()" in text
    assert "Math.min(maxInFlight, tasks.length)" in text
    assert _SEAM in text


def test_the_seam_reads_the_measurement_hook():
    """RED: drop the __VODRIP_BG_LIMITS__ read and only a rebuild changes it."""
    text = APP.read_text(encoding="utf-8")
    i = text.find(_SEAM)
    assert i > 0, _SEAM
    body = text[i : i + 500]
    assert "__VODRIP_BG_LIMITS__" in body
    assert ".sync" in body


def test_the_startup_wave_passes_its_own_ceiling_to_the_seam():
    """The startup wave shares the pool with a first attach, so it passes its own
    fallback instead of inheriting the tab path's ceiling (measured 2026-11-07:
    the seam must reach BOTH paths, or a probe forces a wave the app never runs)."""
    text = APP.read_text(encoding="utf-8")
    assert "syncMaxInFlight(CHANNEL_STARTUP_SYNC_IN_FLIGHT)" in text
    assert re.search(r"^const CHANNEL_STARTUP_SYNC_IN_FLIGHT = \d+;", text, re.M)
