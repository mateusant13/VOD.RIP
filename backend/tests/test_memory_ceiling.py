"""The API's declared memory ceiling is a measurement, and a stale one is visible.

Arms:
  1  a sample under the ceiling reports over=False and carries its age;
  2  a sample over the ceiling reports over=True and logs a WARNING (the refused
     case: the status cannot say "fine" once the measurement is above the line);
  3  `status()` with no sample returns None fields - never a green default;
  4  `status()` reports the age of the last sample, so a two-hour-old number is
     not evidence.

The callback under test is `services.memory_ceiling.sample()` / `.status()`,
which is exactly what `/api/health` publishes.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import memory_ceiling  # noqa: E402


def _reset():
    memory_ceiling._last = {}


def test_under_the_ceiling_is_green_and_carries_age():
    _reset()
    out = memory_ceiling.sample(ceiling_mb=10**9)
    assert out["private_mb"] is None or out["private_mb"] > 0
    assert out["over"] is False
    st = memory_ceiling.status()
    assert st["over"] is False
    assert st["age_s"] is not None and st["age_s"] >= 0


def test_over_the_ceiling_is_refused_and_logged(caplog):
    _reset()
    with caplog.at_level(logging.WARNING, logger="services.memory_ceiling"):
        out = memory_ceiling.sample(ceiling_mb=1)
    assert out["over"] is True, "a 1 MB ceiling must be exceeded by any Python process"
    assert any("over the declared" in r.getMessage() for r in caplog.records), (
        "the over-ceiling sample must log, not stay silent"
    )
    assert memory_ceiling.status()["over"] is True


def test_no_sample_is_none_not_green():
    _reset()
    st = memory_ceiling.status()
    assert st["private_mb"] is None
    assert st["over"] is None, "missing evidence must never read as False (green)"
    assert st["age_s"] is None


def test_age_grows_so_a_stale_sample_is_visible():
    _reset()
    memory_ceiling.sample(ceiling_mb=10**9)
    memory_ceiling._last["at"] -= 7200
    st = memory_ceiling.status()
    assert st["age_s"] >= 7000, "a two-hour-old sample must report as two hours old"


def test_declared_ceiling_covers_the_measured_items():
    items = memory_ceiling.BUDGET_ITEMS_MB
    assert len(items) == 3, "app population, torch arena and pool stacks are all declared"
    assert all(name and mb > 0 for name, mb in items)
    assert memory_ceiling.DEFAULT_CEILING_MB >= sum(mb for _, mb in items), (
        "a declaration below the measured worst case is a rubber stamp, not a ceiling"
    )
