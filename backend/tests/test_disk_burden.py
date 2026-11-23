"""The slow-disk warning: thresholds that must be able to fire AND to stay quiet.

Owner order 2026-11-23: his `I:` is an HDD; if VOD.RIP keeps it busy he feels
the whole volume crawl and "would never guess" why. The judging rule also comes
from him: the slowness he notices is the volume's TOTAL, so the busy%/latency
arms read the volume and only the attribution arm reads this app.

These arms drive `DiskBurden._verdict()` on synthetic rings — the sampler's I/O
is exercised separately against the real device (`read_volume_counters`).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import disk_burden  # noqa: E402
from services.disk_burden import DiskBurden  # noqa: E402


def _ring(busy: float, latency: float, ours: float, n: int = 6):
    return [
        {"busy_pct": busy, "latency_ms": latency, "ops": 100.0, "our_write_mib_s": ours, "queue": 1.0}
        for _ in range(n)
    ]


@pytest.fixture()
def sampler(monkeypatch):
    monkeypatch.setattr(disk_burden, "_background_busy", lambda: False)
    s = DiskBurden([])
    s.drives = ["I:"]
    s._samples = {"I:": []}
    return s


def test_real_device_counters_answer_on_this_box():
    """The instrument itself: one ioctl against a real volume."""
    counters = disk_burden.read_volume_counters("I:")
    assert counters is not None, "I: did not answer IOCTL_DISK_PERFORMANCE"
    for key in ("bytes_written", "busy_ticks", "ops", "queue"):
        assert isinstance(counters[key], int)
        assert counters[key] >= 0


def test_busy_hdd_with_our_writes_warns(sampler):
    sampler._samples["I:"] = _ring(busy=78.0, latency=12.0, ours=6.0)
    v = sampler._verdict()
    assert v["active"] is True
    assert v["drive"] == "I:"
    assert v["busy_pct"] == 78.0
    assert v["our_write_mib_s"] == 6.0


def test_busy_fast_ssd_does_not_warn(sampler):
    """Same busy%, but the measured latency says the device keeps up."""
    sampler._samples["I:"] = _ring(busy=78.0, latency=0.4, ours=30.0)
    assert sampler._verdict()["active"] is False


def test_busy_hdd_without_our_contribution_does_not_warn(sampler):
    sampler._samples["I:"] = _ring(busy=90.0, latency=20.0, ours=0.0)
    assert sampler._verdict()["active"] is False


def test_background_work_in_flight_counts_as_our_contribution(sampler, monkeypatch):
    monkeypatch.setattr(disk_burden, "_background_busy", lambda: True)
    sampler._samples["I:"] = _ring(busy=60.0, latency=8.0, ours=0.0)
    assert sampler._verdict()["active"] is True


def test_short_spike_never_nags(sampler):
    sampler._samples["I:"] = _ring(busy=99.0, latency=30.0, ours=20.0, n=3)
    assert sampler._verdict()["active"] is False


def test_worst_volume_wins(sampler):
    sampler.drives = ["H:", "I:"]
    sampler._samples = {
        "H:": _ring(busy=55.0, latency=5.0, ours=3.0),
        "I:": _ring(busy=88.0, latency=22.0, ours=3.0),
    }
    assert sampler._verdict()["drive"] == "I:"
