"""Is VOD.RIP making the owner's slow disk feel slow?

Owner order 2026-11-23, verbatim intent: his `I:` is an HDD; if VOD.RIP keeps
doing "a lot of stuff" there he feels the whole volume crawl, and a normal user
"would never guess that this is the case" — so the app must notice and SAY SO,
with a "don't show again" checkbox (revertible in Settings). He also ruled the
scope of the judgement: *"user notice slowliness not only by what vodrip would
do, but the TOTAL"* — the warning is about the volume's TOTAL pressure, while
VOD.RIP is only blamed when it is a contributor or has background work in
flight.

Mechanism (all O(1) per sample, no WMI, no scanning):

* `IOCTL_DISK_PERFORMANCE` on the volume device (``\\\\.\\I:``): the driver's own
  BusyTime/QueueDepth/BytesWritten counters. Measured 2026-11-23 on the owner's
  box: `I:` answered 0.23 % busy / 0.26 MiB/s in 1 s with NO elevation, while
  the watcher's own instrument reported the same volume at 7.76 ms latency
  against 0.46 ms for the SSD `H:` — i.e. one ioctl already separates the slow
  disk from the fast one.
* `psutil` io counters for THIS process tree only, to answer "is it us?".

Thresholds are deliberately blunt and sustained: a single VOD download spiking
busy% for two seconds must not nag. A warning needs ~30 s of ≥ 50 % busy on a
volume whose measured latency is ≥ 4 ms (the HDD signature measured above), and
VOD.RIP must either be writing ≥ 1 MiB/s or have background work in flight.

Never raises into a request: `status()` answers from the last sample and an
unsampled volume answers `active: False`.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

SAMPLE_SEC = 5.0
# ~30 s of sustained pressure; 7 samples because the first one has no delta.
_WINDOW = 7
BUSY_WARN_PCT = 50.0
HDD_LATENCY_MS = 4.0
OUR_WRITE_WARN_MIB_S = 1.0
# "Latency" above is measured, not assumed: a volume that has never answered
# an op falls back to the busy% arm alone.

_IOCTL_DISK_PERFORMANCE = 0x00070020
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3


class _DISK_PERFORMANCE(ctypes.Structure):
    _fields_ = [
        ("BytesRead", ctypes.c_int64),
        ("BytesWritten", ctypes.c_int64),
        ("ReadTime", ctypes.c_int64),
        ("WriteTime", ctypes.c_int64),
        ("IdleTime", ctypes.c_int64),
        ("ReadCount", wintypes.DWORD),
        ("WriteCount", wintypes.DWORD),
        ("QueueDepth", wintypes.DWORD),
        ("SplitCount", wintypes.DWORD),
        ("QueryTime", ctypes.c_int64),
        ("StorageDeviceNumber", wintypes.DWORD),
        ("StorageManagerName", wintypes.WCHAR * 8),
    ]


def _k32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def volume_root(path: str) -> Optional[str]:
    """`H:\\VOD.RIP-data\\archive.db` -> `H:`. None for UNC/relative paths."""
    try:
        drive = os.path.splitdrive(os.path.abspath(path))[0]
    except (OSError, ValueError):
        return None
    return drive or None


def read_volume_counters(drive: str) -> Optional[dict[str, int]]:
    """One ioctl. Returns cumulative counters, or None when the device refuses
    (network drive, no permission) — the caller then simply never warns."""
    if not drive or not drive.endswith(":") or os.name != "nt":
        return None
    k32 = _k32()
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(
        f"\\\\.\\{drive}",
        _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        dp = _DISK_PERFORMANCE()
        returned = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            handle,
            _IOCTL_DISK_PERFORMANCE,
            None,
            0,
            ctypes.byref(dp),
            ctypes.sizeof(dp),
            ctypes.byref(returned),
            None,
        )
        if not ok:
            return None
        return {
            "bytes_read": int(dp.BytesRead),
            "bytes_written": int(dp.BytesWritten),
            # 100 ns units
            "busy_ticks": int(dp.ReadTime) + int(dp.WriteTime),
            "ops": int(dp.ReadCount) + int(dp.WriteCount),
            "queue": int(dp.QueueDepth),
        }
    finally:
        try:
            k32.CloseHandle(handle)
        except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a CloseHandle that raised would turn a measurement into a failure; there is no caller to report to
            pass


# Children are re-listed at most this often. `Process.children()` walks every
# pid on the box (~400 here) and costs 24-84 ms per call; the sampler needs one
# EVERY 5 s forever, so the idle cost was ~1.7-17 % of a core for a census whose
# answer changes when a worker boots, not between ticks. MEASURED 2026-11-28,
# `_tree_io` averaged 38.4 ms/call over 3 reps (min 23.9) and ran 12x/minute.
_CHILD_CENSUS_SEC = 60.0
_child_cache: list = []          # psutil.Process handles, refreshed on the timer
_child_cache_at = 0.0
_child_cache_lock = threading.Lock()


def _child_procs() -> list:
    """This process's children, re-listed at most once per `_CHILD_CENSUS_SEC`.

    A child that exited reads as `psutil.Error` and is skipped by the caller, so
    a stale handle is harmless for one census window; a child that appeared is
    counted from the next census, i.e. at most 60 s of unmeasured write traffic
    in a number that gates a WARNING, never correctness.
    """
    global _child_cache, _child_cache_at
    import psutil

    now = time.monotonic()
    with _child_cache_lock:
        if now - _child_cache_at < _CHILD_CENSUS_SEC:
            return _child_cache
        try:
            _child_cache = psutil.Process().children(recursive=True)
        except Exception:  # noqa: BLE001 - measurement must never break a request
            _child_cache = []
        _child_cache_at = now
        return _child_cache


def _tree_io() -> dict[str, float]:
    """This process + children: read/write bytes since start. psutil is a hard
    dependency of the backend; a failed read answers zeros."""
    try:
        import psutil

        me = psutil.Process()
        procs = [me, *_child_procs()]
    except Exception:  # noqa: BLE001 - measurement must never break a request
        return {"read": 0.0, "write": 0.0}
    read = write = 0.0
    for p in procs:
        try:
            io = p.io_counters()
        except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — an exited child has no io_counters; skipping it is the measurement, not a swallowed failure
            continue
        read += io.read_bytes
        write += io.write_bytes
    return {"read": read, "write": write}


class DiskBurden(threading.Thread):
    """Sampler + verdict. One instance, started from the app lifespan."""

    def __init__(self, watch_paths: list[str]):
        super().__init__(name="disk-burden", daemon=True)
        # Every volume this app writes to: the archive/data root, the downloads
        # root and the preview cache can each live on a different disk, and the
        # owner's slow one is `I:` while his data sits on `H:` today.
        drives = {volume_root(p) for p in watch_paths if p}
        self.drives: list[str] = sorted(d for d in drives if d)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._samples: dict[str, list[dict[str, float]]] = {d: [] for d in self.drives}
        self._prev_volume: dict[str, dict[str, int]] = {}
        self._prev_tree: Optional[dict[str, float]] = None
        self._prev_tree_t = 0.0   # the LAST CENSUS clock, not the last sample
        self._prev_t = 0.0
        self._latest: dict[str, Any] = {"active": False, "drives": self.drives}

    # ── sampling ─────────────────────────────────────────────────────────
    def _sample_once(self) -> None:
        now = time.monotonic()
        first = self._prev_t <= 0
        dt = max(1e-3, now - self._prev_t) if not first else 0.0
        # The app's own write rate only matters for a drive that is ALREADY
        # pressured (`_verdict` requires both). Compute the volume deltas first
        # and pay for the tree census only when some drive crossed the board —
        # on an idle box that is never, so the 12-per-minute census stops.
        pressured = False
        per_drive: list[tuple[str, dict[str, int], dict[str, float]]] = []
        for drive in self.drives:
            vol = read_volume_counters(drive)
            prev = self._prev_volume.get(drive)
            self._prev_volume[drive] = vol  # type: ignore[assignment]
            if vol is None or prev is None or first:
                continue
            dv = {k: vol[k] - prev.get(k, vol[k]) for k in vol}
            busy_pct = min(100.0, (dv["busy_ticks"] / 1e7) / dt * 100.0)
            ops = dv["ops"]
            sample = {
                "busy_pct": busy_pct,
                "latency_ms": (dv["busy_ticks"] / 1e4) / ops if ops > 0 else 0.0,
                "ops": float(ops),
                "queue": float(vol["queue"]),
            }
            if busy_pct >= BUSY_WARN_PCT:
                pressured = True
            per_drive.append((drive, vol, sample))
        tree = _tree_io() if pressured else None
        # The census is skipped while no drive is pressured, so its own clock —
        # never `dt` — is the divisor: a reading taken 60 s apart divided by a
        # 5 s sample window would claim 12x the writes this app made and warn
        # about a busy disk on the strength of a number it invented.
        tree_dt = now - self._prev_tree_t
        tree_write_mib_s = (
            max(0.0, (tree["write"] - (self._prev_tree or {}).get("write", tree["write"])) / tree_dt / 2**20)
            if (tree is not None and self._prev_tree is not None and tree_dt > 0)
            else 0.0
        )
        for drive, _vol, sample in per_drive:
            sample["our_write_mib_s"] = tree_write_mib_s
            ring = self._samples[drive]
            ring.append(sample)
            del ring[:-_WINDOW]
        with self._lock:
            self._latest = self._verdict()
        if tree is not None:
            self._prev_tree = tree
            self._prev_tree_t = now
        self._prev_t = now

    def _verdict(self) -> dict[str, Any]:
        """Worst burdened drive that this app is contributing to.

        TOTAL pressure decides whether the disk is slow for the owner; VOD.RIP's
        own writes (or background work in flight) decide whether it may claim
        responsibility for it. Both, or no warning: a machine-wide stall caused
        by another program is not something this app should apologize for.
        """
        ours = _background_busy()
        worst: Optional[dict[str, Any]] = None
        warming = False
        for drive, ring in self._samples.items():
            recent = ring[-6:]
            if len(recent) < 5:
                warming = True
                continue
            busy_avg = sum(s["busy_pct"] for s in recent) / len(recent)
            lat_avg = sum(s["latency_ms"] for s in recent) / len(recent)
            our_avg = sum(s["our_write_mib_s"] for s in recent) / len(recent)
            pressured = busy_avg >= BUSY_WARN_PCT and lat_avg >= HDD_LATENCY_MS
            if not pressured or not (ours or our_avg >= OUR_WRITE_WARN_MIB_S):
                continue
            cand = {
                "active": True,
                "drive": drive,
                "busy_pct": round(busy_avg, 1),
                "latency_ms": round(lat_avg, 1),
                "our_write_mib_s": round(our_avg, 1),
            }
            if worst is None or cand["busy_pct"] > worst["busy_pct"]:
                worst = cand
        if worst is not None:
            return worst
        return {"active": False, "drives": self.drives, "warming": warming}

    # ── thread ───────────────────────────────────────────────────────────
    def run(self) -> None:  # noqa: D102
        while not self._stop.wait(SAMPLE_SEC):
            try:
                self._sample_once()
            except Exception:  # noqa: BLE001 - the sampler must not die
                logger.debug("disk_burden sample failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._latest)


_SAMPLER: Optional[DiskBurden] = None


def _background_busy() -> bool:
    """True when slow-and-steady work is in flight right now.

    Reads the pass locks that already exist (no new flag, nothing to keep in
    sync): the warm refresher's `_pass_lock` and the archive scheduler's
    `_lock` alternate with their own passes. Warm passes are not gated by the
    transcription switch, so they count as busy even while transcription waits.
    """
    try:
        import threading as _t

        from services.preview import warm_refresher

        if warm_refresher._pass_lock.locked():
            return True
        # The transcribe pump and the archive scheduler are long-lived daemons;
        # they are BUSY only while a worker inside them runs. Thread names are
        # the honest, lock-free signal the code already sets ("archive-transcribe"
        # is created per job, not once per process).
        busy_names = ("archive-transcribe", "asr-")
        return any(
            name.startswith(busy_names) for name in (t.name for t in _t.enumerate())
        )
    except Exception:  # noqa: BLE001 - attribution must never break sampling
        return False


def start(watch_paths: list[str]) -> None:
    global _SAMPLER
    if os.name != "nt" or _SAMPLER is not None:
        return
    try:
        _SAMPLER = DiskBurden(watch_paths)
        _SAMPLER.start()
    except Exception:  # noqa: BLE001 - a monitor must never fail boot
        logger.debug("disk_burden start failed", exc_info=True)
        _SAMPLER = None


def status() -> dict[str, Any]:
    return _SAMPLER.status() if _SAMPLER is not None else {"active": False}


def reset_for_tests() -> None:
    global _SAMPLER
    if _SAMPLER is not None:
        _SAMPLER.stop()
    _SAMPLER = None
