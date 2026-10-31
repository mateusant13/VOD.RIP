"""System-pressure guard: stop transcription when the MACHINE stutters.

Why this exists (owner, 2026-10-22): a `python -m services.archive_transcribe
--once` child was alive for ~7 h holding 7.3 GB of VRAM while the owner was
using the machine. Transcription is the only job in VOD.RIP that pegs the GPU
and the disk at once, and nothing in the app watched the *system* — every
existing watchdog watched the job (RSS cap, stall, job liveness). A job that is
technically progressing can still make the owner's game hitch, and that is the
thing being fixed here.

## The two metrics, and why these two

**(a) Stutter, in ms — the max overshoot of a 10 ms sleep, sampled in a
dedicated thread.** This is the scheduling-jitter proxy: a thread that asks to
sleep 10 ms and actually gets scheduled 150 ms later measures the same stall a
frame would feel. It needs no ETW session, no DPC counters, no admin rights and
no dependency, and it is the number that actually correlates with "my game
stuttered". Measured on this box (RTX 5080, idle desktop): 0.4-2 ms. Under a
GPU/disk-saturating transcribe it climbs into the tens of ms.

**(b) Free VRAM, in MB** from `nvidia-smi`. The hard floor is the second half of
the same problem: once the parakeet CUDA context plus the game's textures no
longer fit, the driver swaps and EVERYTHING stutters — including the app.

## Contract

* Both are sampled on one thread, once per `interval_s`.
* A breach needs `breach_samples` consecutive bad readings (a single sample must
  never kill a job — one GC pause is not a stutter).
* On breach: log exactly ONE line naming the metric, its value and its
  threshold, then call `on_breach()`. The caller kills the job.
* `blocked` stays True — and the caller must not restart the job — until every
  reading has been good for `clear_seconds` continuously.
* Env: `VODRIP_PRESSURE_DISABLE=1` turns it off;
  `VODRIP_PRESSURE_STUTTER_MS` (default 120), `VODRIP_PRESSURE_FREE_VRAM_MB`
  (default 900), `VODRIP_PRESSURE_CLEAR_SEC` (default 60).

Thresholds, justified:

* 120 ms of stutter is 7 dropped frames at 60 fps and ~18 at 144 fps — past the
  point a player reads as a hitch rather than as load. A sleeping thread that
  overshoots by more than that is a machine-wide stall, not a busy core.
* 900 MB free VRAM is below what a 1080p desktop plus a game needs for its next
  texture upload; under it, the app has already lost the ability to run
  transcription without swapping someone else's memory out.
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("services.system_pressure")

STUTTER_ENV = "VODRIP_PRESSURE_STUTTER_MS"
VRAM_FLOOR_ENV = "VODRIP_PRESSURE_FREE_VRAM_MB"
CLEAR_ENV = "VODRIP_PRESSURE_CLEAR_SEC"
DISABLE_ENV = "VODRIP_PRESSURE_DISABLE"

DEFAULT_STUTTER_LIMIT_MS = 120.0
DEFAULT_FREE_VRAM_FLOOR_MB = 900.0
DEFAULT_CLEAR_SECONDS = 60.0
SLEEP_PROBE_SEC = 0.010  # 10 ms: one game frame at 100 fps


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.environ.get(name)
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def pressure_disabled() -> bool:
    return (os.environ.get(DISABLE_ENV, "") or "").strip().lower() in {"1", "true", "yes", "on"}


# ── metric (a): scheduling stutter ───────────────────────────────────────────


class _WinTimerResolution:
    """Ask Windows for 1 ms timer resolution so the 10 ms probe is meaningful.

    Without timeBeginPeriod(1) the default ~15.6 ms tick makes every sleep look
    like it overshoots, which would report stutter on an idle machine. Released
    on exit so the app does not hold the power plan open.
    """

    def __init__(self) -> None:
        self._winmm = None
        self._held = False

    def __enter__(self) -> "_WinTimerResolution":
        if os.name == "nt":
            try:
                self._winmm = ctypes.WinDLL("winmm")
                self._held = bool(self._winmm.timeBeginPeriod(1) == 0)
            except Exception:
                self._held = False
        return self

    def __exit__(self, *exc: object) -> None:
        if self._held and self._winmm is not None:
            try:
                self._winmm.timeEndPeriod(1)
            except Exception:
                pass
            self._held = False


class StutterSampler:
    """Tracks the worst sleep-overshoot in a rolling window.

    `peek()` returns the max overshoot (ms) since the previous `peek()` and
    resets it, so one stall is reported once instead of forever.
    """

    def __init__(self, sleep_sec: float = SLEEP_PROBE_SEC) -> None:
        self._sleep = sleep_sec
        self._lock = threading.Lock()
        self._worst_ms = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._timer = _WinTimerResolution()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._timer.__enter__()
        self._thread = threading.Thread(target=self._run, name="stutter-sampler", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            t0 = time.perf_counter()
            self._stop.wait(self._sleep)
            overshoot_ms = (time.perf_counter() - t0 - self._sleep) * 1000.0
            if overshoot_ms > 0:
                with self._lock:
                    if overshoot_ms > self._worst_ms:
                        self._worst_ms = overshoot_ms

    def peek(self) -> float:
        with self._lock:
            worst = self._worst_ms
            self._worst_ms = 0.0
        return worst

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._timer.__exit__()


# ── metric (b): free VRAM ────────────────────────────────────────────────────


_VRAM_CACHE_LOCK = threading.Lock()
_VRAM_CACHE: dict = {"at": 0.0, "value": None}
_VRAM_CACHE_TTL_S = 2.0


def free_vram_mb() -> Optional[float]:
    """Free VRAM in MB, or None when there is no NVIDIA GPU / nvidia-smi.

    Cached briefly: nvidia-smi is a process spawn (~40 ms) and the guard runs it
    once per interval while transcription is alive.
    """
    with _VRAM_CACHE_LOCK:
        now = time.monotonic()
        if now - _VRAM_CACHE["at"] < _VRAM_CACHE_TTL_S:
            return _VRAM_CACHE["value"]
    value: Optional[float] = None
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode == 0:
            line = (out.stdout or "").strip().splitlines()[0]
            used, total = (float(x) for x in line.split(",")[:2])
            value = max(0.0, total - used)
    except Exception:
        value = None
    with _VRAM_CACHE_LOCK:
        _VRAM_CACHE["at"] = time.monotonic()
        _VRAM_CACHE["value"] = value
    return value


# ── the guard ────────────────────────────────────────────────────────────────


@dataclass
class PressureReading:
    stutter_ms: float
    free_vram_mb: Optional[float]


def sample_once(sampler: StutterSampler) -> PressureReading:
    return PressureReading(stutter_ms=sampler.peek(), free_vram_mb=free_vram_mb())


class PressureGuard:
    """Samples the system and calls `on_breach(metric, value)` once per breach.

    `sampler` is injectable so a test can drive it deterministically without a
    real stall (a test that needs a real GPU stall to go green is not a test).
    """

    def __init__(
        self,
        on_breach: Callable[[str, float], None],
        *,
        stutter_limit_ms: Optional[float] = None,
        free_vram_floor_mb: Optional[float] = None,
        clear_seconds: Optional[float] = None,
        interval_s: float = 1.0,
        breach_samples: int = 2,
        sampler: Optional[StutterSampler] = None,
        sample_fn: Optional[Callable[[StutterSampler], "PressureReading"]] = None,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self._on_breach = on_breach
        self.stutter_limit_ms = (
            stutter_limit_ms
            if stutter_limit_ms is not None
            else _env_float(STUTTER_ENV, DEFAULT_STUTTER_LIMIT_MS)
        )
        self.free_vram_floor_mb = (
            free_vram_floor_mb
            if free_vram_floor_mb is not None
            else _env_float(VRAM_FLOOR_ENV, DEFAULT_FREE_VRAM_FLOOR_MB)
        )
        self.clear_seconds = (
            clear_seconds if clear_seconds is not None else _env_float(CLEAR_ENV, DEFAULT_CLEAR_SECONDS)
        )
        self.interval_s = max(0.05, float(interval_s))
        self.breach_samples = max(1, int(breach_samples))
        self._sampler = sampler or StutterSampler()
        self._sample_fn = sample_fn or sample_once
        self._log = log or logger
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._blocked = threading.Event()
        self._bad_streak = 0
        self._good_since: Optional[float] = None
        self.breaches = 0
        self.last_metric: Optional[str] = None
        self.last_value: Optional[float] = None

    # -- state the caller reads ------------------------------------------
    @property
    def blocked(self) -> bool:
        return self._blocked.is_set()

    def start(self) -> "PressureGuard":
        if self._thread is not None:
            return self
        self._sampler.start()
        self._thread = threading.Thread(target=self._run, name="pressure-guard", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._sampler.stop()

    # -- the loop ---------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.interval_s)
            if self._stop.is_set():
                return
            try:
                self.step(self._sample_fn(self._sampler))
            except Exception:
                self._log.exception("pressure guard: sample failed")

    def step(self, reading: PressureReading) -> None:
        """One evaluation. Public so a test can drive it without a thread."""
        breach = self._classify(reading)
        if breach is not None:
            metric, value, limit = breach
            self._bad_streak += 1
            self._good_since = None
            if self._bad_streak >= self.breach_samples:
                first = not self._blocked.is_set()
                self._blocked.set()
                if first:
                    self.breaches += 1
                    self.last_metric, self.last_value = metric, value
                    # ONE line, and it names the metric that fired.
                    self._log.warning(
                        "system pressure: %s=%.0f (%s %.0f) — stopping transcription, "
                        "no resume until clear for %.0fs",
                        metric,
                        value,
                        ">=" if metric == "stutter_ms" else "<=",
                        limit,
                        self.clear_seconds,
                    )
                    try:
                        self._on_breach(metric, float(value))
                    except Exception:
                        self._log.exception("pressure guard: on_breach failed")
            return

        self._bad_streak = 0
        if not self._blocked.is_set():
            return
        now = time.monotonic()
        if self._good_since is None:
            self._good_since = now
        if now - self._good_since >= self.clear_seconds:
            self._blocked.clear()
            self._good_since = None
            self._log.info(
                "system pressure: clear for %.0fs — transcription may resume", self.clear_seconds
            )

    def _classify(self, reading: PressureReading):
        if reading.stutter_ms >= self.stutter_limit_ms:
            return ("stutter_ms", reading.stutter_ms, self.stutter_limit_ms)
        if reading.free_vram_mb is not None and reading.free_vram_mb <= self.free_vram_floor_mb:
            return ("free_vram_mb", reading.free_vram_mb, self.free_vram_floor_mb)
        return None
