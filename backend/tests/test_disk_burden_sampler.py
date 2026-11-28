"""Strict self-check for the disk_burden sampler rewrite.

Drives the REAL `_sample_once` against synthetic volume counters and a patched
tree census (only the leaves — the device ioctl and the census — are faked),
and asserts the slow-disk warning still fires when a drive IS pressured and
stays silent (without paying for the census) when it is not.

Run: py -3 backend/tests/test_disk_burden_sampler.py
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import disk_burden as db  # noqa: E402

_CLOCK = {"t": 1000.0}


class _Shim(types.SimpleNamespace):
    """`disk_burden.time` with a settable monotonic, so the test owns the clock."""

    def advance(self, dt: float) -> None:
        _CLOCK["t"] += dt

    def monotonic(self) -> float:
        return _CLOCK["t"]


db.time = _Shim()  # only this module's view changes; the real time module stays


def _counters(busy_ticks: int, ops: int) -> dict[str, int]:
    return {"bytes_read": 0, "bytes_written": 0, "busy_ticks": busy_ticks,
            "ops": ops, "queue": 0}


class _Seq:
    """Volume counters that answer one scripted value per sample."""

    def __init__(self):
        self.pending: list[dict[str, int]] = []

    def push(self, busy_ticks: int, ops: int = 100) -> None:
        self.pending.append(_counters(busy_ticks, ops))

    def __call__(self, drive: str):
        return self.pending.pop(0) if self.pending else _counters(0, 1)


def _rig(ours_busy: bool):
    s = db.DiskBurden([])
    s.drives = ["I:"]
    s._samples = {"I:": []}
    s._prev_t = 0.0
    calls = {"tree": 0}
    state = {"write": 0.0}

    def fake_tree():
        calls["tree"] += 1
        # CUMULATIVE, like io_counters: 5 MiB more on every census, so a 5 s
        # sample reads 1 MiB/s of our own writes.
        state["write"] += 5.0 * 2**20
        return {"read": 0.0, "write": state["write"]}

    db._tree_io = fake_tree           # leaf: the census itself
    db._background_busy = lambda: ours_busy
    vol = _Seq()
    db.read_volume_counters = vol
    return s, calls, vol


# --- 1. an idle drive must NOT pay for the census -------------------------
_CLOCK["t"] = 1000.0
s, calls, vol = _rig(False)
vol.push(0)                            # baseline
s._sample_once()
assert s._prev_t == 1000.0, f"baseline not recorded: {s._prev_t}"
vol.push(200_000)                      # 0.02 s busy over 5 s = 0.4 %
_CLOCK["t"] += 5.0
s._sample_once()
assert len(s._samples["I:"]) == 1, f"idle sample missing: {s._samples}"
assert s._samples["I:"][-1]["busy_pct"] < db.BUSY_WARN_PCT, "fixture must be idle"
assert calls["tree"] == 0, f"idle sample paid for the census: {calls['tree']} call(s)"
assert s._latest["active"] is False, f"idle drive must not warn: {s._latest}"

# --- 2. a pressured drive DOES pay, and the warning still fires -----------
_CLOCK["t"] = 2000.0
s, calls, vol = _rig(True)
vol.push(0, ops=900)                   # baseline
s._sample_once()
for i in range(7):                     # fill the 7-sample ring so `recent[-6:]`
                                       # excludes the zero-latency baseline
    vol.push(40_000_000 * (i + 1), ops=900 * (i + 1))  # cumulative: 4 s busy / 5 s = 80 %
    _CLOCK["t"] += 5.0
    s._sample_once()
# Every pressured pass pays for the census; the CHILD LIST inside it is what is
# memoized (60 s), so six passes cost one `children()` walk, not six.
assert calls["tree"] == 7, f"pressured sampling must measure our writes: {calls['tree']}"
v = s._verdict()
assert v["active"] is True and v["drive"] == "I:", f"warning lost: {v}"
assert v["busy_pct"] >= db.BUSY_WARN_PCT, f"busy read wrong: {v}"
assert v["our_write_mib_s"] > 0.0, f"attribution lost: {v}"

# --- 2b. the census gap must NOT inflate the claimed write rate -----------
# A census taken 60 s ago divided by the 5 s sample window claims 12x the bytes
# this app wrote, which would warn about a busy disk on a number we invented.
_CLOCK["t"] = 3000.0
s, calls, vol = _rig(True)
vol.push(0, ops=900)                   # baseline (idle: pays no census)
s._sample_once()
for i in range(3):                     # 12 s idle: NO census is taken here
    vol.push(40_000, ops=900 + i)
    _CLOCK["t"] += 1.0
    s._sample_once()
assert calls["tree"] == 0, f"idle passes must not census: {calls['tree']}"
busy = 40_000                       # cumulative ticks; 40M ticks = 4 s of a 5 s window
for i in range(6):                     # then the drive is pressured (80 % busy)
    busy += 40_000_000
    vol.push(busy, ops=900 * (i + 2))
    _CLOCK["t"] += 5.0
    s._sample_once()
rate = s._samples["I:"][-1]["our_write_mib_s"]
assert rate <= 1.0 + 1e-6, f"rate inflated past the real 1 MiB/s: {rate}"

# THE ARM THAT BITES: an idle gap between two censuses. 60 s of idle, then a
# pressured pass. The honest divisor is the 65 s tree clock; dividing by the
# 5 s sample window claims 13x the writes and this must fail.
for i in range(12):                    # 60 s idle, no census taken
    busy += 40_000
    vol.push(busy, ops=900)
    _CLOCK["t"] += 5.0
    s._sample_once()
busy += 40_000_000
vol.push(busy, ops=1200)
_CLOCK["t"] += 5.0
s._sample_once()
rate = s._samples["I:"][-1]["our_write_mib_s"]
# 5 MiB per census is the fixture's write; across a 65 s gap that is 0.077
# MiB/s. A `dt` divisor reports 1.0 MiB/s — an order of magnitude of blame.
assert rate <= 1.0 + 1e-6, f"honest rate after a gap must stay near 5MiB/65s, got {rate}"
assert rate < 0.5, f"census gap divided by the sample window: {rate} MiB/s claimed"

# --- 3. the census is memoized, not per-sample ---------------------------
db._child_cache = ["cached-child"]
db._child_cache_at = _CLOCK["t"]
assert db._child_procs() == ["cached-child"], "a warm census must not re-list"
db._child_cache_at = _CLOCK["t"] - db._CHILD_CENSUS_SEC - 1.0
listed = db._child_procs()
assert isinstance(listed, list) and db._child_cache_at == _CLOCK["t"], "census never refreshed"

print("OK: idle pays no census, pressured still warns, census is memoized")
