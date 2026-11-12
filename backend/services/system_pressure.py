"""System-pressure guard: stop transcription when the MACHINE is under pressure.

Why this exists (owner, 2026-10-22): a `python -m services.archive_transcribe
--once` child was alive for ~7 h holding 7.3 GB of VRAM while the owner was
using the machine. Transcription is the only job in VOD.RIP that pegs the GPU
and the disk at once, and nothing in the app watched the *system* — every
existing watchdog watched the job (RSS cap, stall, job liveness). A job that is
technically progressing can still make the owner's game hitch, and that is the
thing being fixed here.

## The two metrics, and why these two

**(a) Stutter, in ms — the max overshoot of a sleep, sampled in a dedicated
thread.** This is the scheduling-jitter proxy: a thread that asks to sleep
250 ms and actually gets scheduled 150 ms later measures the same stall a frame
would feel. It needs no ETW session, no DPC counters, no admin rights and no
dependency. Measured on this box with the interpreter idle: p50 0.5-4 ms,
p95 15-45 ms.

**(b) Free VRAM, in MB** from `nvidia-smi`. The hard floor is the second half of
the same problem: once the parakeet CUDA context plus the game's textures no
longer fit, the driver swaps and EVERYTHING stutters — including the app.

## Why (a) no longer stops a job

The old sampler asked Windows for a 1 ms timer (`timeBeginPeriod(1)`), slept
10 ms, and stopped the worker on a 120 ms overshoot. On THIS box that reading is
manufactured by the process under test: a Python thread cannot finish measuring
until it has the GIL back, and the API holds ~150 threads. `watcher profile` on
the live pid (2026-11-01) measured 285 % of one core over 150 distinct thread
ids in 6.3 s — a GIL-starved interpreter reports exactly the overshoot the guard
was told to treat as a machine stall. Measured consequence:
"in-process archive worker stopped by system pressure" 9 times in one log, and
a reproduction on this box (8 tight Python loops in one process, nothing else)
produced `stutter_ms=1013` and stopped the worker.

So each probe now carries its own attribution. Around the sleep it reads
`time.process_time()` (CPU burned by THIS process, all threads) and the wall
span: `own_load = cpu_s / sleep_s`. A probe whose wait was interpreter-hot
(`own_load >= 0.25` — a quarter of one core used by our own threads for the
whole wait) is DISCARDED into `StutterSampler.gil_bound_samples`. Attribution
alone is still not enough to justify killing a job: in the same reproduction
most spans were 400-2 600 ms with 78-844 ms of our own CPU inside them, because
the wait for the GIL is a LOCK wait that no CPU counter reflects. So (a) is
measured, attributed, counted in `PressureGuard.stutter_alerts` and logged at
DEBUG, and it does not stop anything. (b) — free VRAM, measured by nvidia-smi
outside the interpreter — is the stop, and it is the metric the incident that
created this guard (7.3 GB of VRAM held for 7 h) was about.

The 1 ms timer request is gone with it: holding it for the process lifetime
lowers the tick for every other process on the box, and a 250 ms probe is
meaningful at the default ~15.6 ms tick because the threshold is 120 ms.

A note on the gate that was tried first, so nobody rebuilds it: comparing
machine CPU (`resource_governor._probe_system_cpu`) against our own share does
NOT separate the two cases here. This box reports 0.82 machine-wide busy with
nothing but an idle probe process running (8 samples, p50 0.83) — owner's app
plus background — so "load we do not own" is permanently above any threshold a
real stall would cross, and the guard fired anyway (`stutter_ms=1198`). The
measurement has to be attributed at the probe, and even then it is not evidence
enough to kill a job.

## Contract

* Both are sampled on one thread, once per `interval_s`.
* STOPPING requires a metric the interpreter cannot manufacture: currently
  free VRAM from `nvidia-smi` (below its floor). A stutter reading never stops
  the worker on its own — see below.
* A breach needs `breach_samples` consecutive bad readings (a single sample must
  never kill a job — one GC pause is not a stutter).
* On breach: log exactly ONE line naming the metric, its value and its
  threshold, then call `on_breach()`. The caller kills the job.
* `blocked` stays True — and the caller must not restart the job — until every
  reading has been good for `clear_seconds` continuously.
* Env: `VODRIP_PRESSURE_DISABLE=1` turns it off;
  `VODRIP_PRESSURE_STUTTER_MS` (default 120, the ALERT threshold),
  `VODRIP_PRESSURE_FREE_VRAM_MB` (default 900), `VODRIP_PRESSURE_CLEAR_SEC`
  (default 60).

## Why the stutter reading no longer stops anything

It fired 9 times in one log on a backend that was working, and every one of
those firings was this process reporting itself. Two candidate corroborations
were measured on 2026-11-01 and both are noise on this box:

* "load the process does not own" (system CPU minus our own share) — the box
  sits at 0.82 machine-wide busy on its own (8 samples, idle process, p50 0.83),
  so any threshold that a real stall would cross is crossed permanently;
* "our own CPU inside the probe window" — an 8-thread GIL burn holds only ~0.5
  core, yet produces 400-2 600 ms spans (measured), because the wait for the
  GIL is a LOCK wait that neither CPU counter reflects.

`stutter_ms` is therefore reported and attributed (it is the signal that would
explain a user's "my game hitched"), counted in `PressureGuard.stutter_alerts`
and logged at DEBUG, but it does not kill a job. The upgrade path that would
give it force again is a measurement taken OUTSIDE this interpreter (a
single-threaded helper process timing its own sleeps): it is not built here
because the failure it would guard against — a GPU/VRAM squeeze — is already
the (b) floor, and a second resident process on a box already at 0.82 CPU is a
cost the owner did not ask for.

Thresholds, justified:

* 120 ms of stutter is 7 dropped frames at 60 fps and ~18 at 144 fps — past the
  point a player reads as a hitch rather than as load. A sleeping thread that
  overshoots by more than that is a machine-wide stall, not a busy core.
* 900 MB free VRAM is below what a 1080p desktop plus a game needs for its next
  texture upload; under it, the app has already lost the ability to run
  transcription without swapping someone else's memory out.
* 0.25 of a core of our own CPU for the whole 250 ms probe window means the
  interpreter was busy while we waited — below that, a measured overshoot is at
  least not explained by our own CPU (it is still not evidence enough to stop a
  job; see above).
"""
from __future__ import annotations

import logging
import os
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
# Own CPU burned DURING one probe window, as a fraction of the sleep that was
# requested, at or above which the reading is OUR interpreter's rather than the
# machine's. 0.25 = a quarter of one core held for the whole wait: that is a
# process with Python threads running while the probe was suspended, which is
# exactly the condition under which the GIL round trip — not the OS — produces
# the overshoot. Measured on this box: an idle interpreter uses 0.01-0.05 of a
# core per window; the live API (1.5-3 cores over ~150 threads) uses 1.2-3.0.
_GIL_BOUND_LOAD = 0.25
# 250 ms, not 10 ms. A 100 Hz probe woke this thread 100 times a second for the
# whole life of the process to answer a question whose threshold is 120 ms, and
# each wake-up cost a GIL round trip that competed with the app's own work. The
# probe still measures only its own sleep against `perf_counter`, so a longer
# sleep loses nothing a stall of 120 ms+ would have produced (a stall is
# cumulative inside the window: the overshoot is the total delay past 250 ms).
SLEEP_PROBE_SEC = 0.25


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.environ.get(name)
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def pressure_disabled() -> bool:
    return (os.environ.get(DISABLE_ENV, "") or "").strip().lower() in {"1", "true", "yes", "on"}


# ── metric (a): scheduling stutter ───────────────────────────────────────────


def attribute_probe(span_s: float, own_cpu_s: float, sleep_s: float) -> Optional[float]:
    """Overshoot in ms IF the probe is attributable to the machine, else None.

    The one thing a GIL-bound process cannot measure about the machine is its
    own scheduling delay: the probe thread is only allowed to finish timing
    after it holds the GIL again, so a window during which OUR threads used the
    interpreter reports the GIL round trip as an overshoot. `own_cpu_s` is this
    process's CPU (all threads) inside `span_s`; measured against the sleep we
    asked for, `own_cpu_s / sleep_s >= _GIL_BOUND_LOAD` means our threads were
    running Python while we waited, and then the reading is worthless as
    machine evidence. Measured: 8 tight loops in one process hold ~0.3-0.9 core
    and produce 400-2 600 ms spans.
    """
    overshoot_ms = (span_s - sleep_s) * 1000.0
    if overshoot_ms <= 0.0 or sleep_s <= 0.0:
        return None
    if (own_cpu_s / sleep_s) >= _GIL_BOUND_LOAD:
        return None
    return overshoot_ms


class StutterSampler:
    """Tracks the worst MACHINE sleep-overshoot in a rolling window.

    `peek()` returns the max overshoot (ms) since the previous `peek()` and
    resets it, so one stall is reported once instead of forever.

    A probe is attributed before it counts: see the module docstring. The wall
    span of the wait is measured with `perf_counter` and the CPU this process
    burned inside it with `process_time`; a window the interpreter filled
    (`own_load >= _GIL_BOUND_LOAD`) is a measurement of our own GIL round trip,
    not of the machine, so it is counted in `gil_bound_samples` and excluded.

    No `timeBeginPeriod` any more: the 1 ms tick it asked for is a
    PROCESS-LIFETIME change to the whole box's timer resolution (every other
    process pays for it), and at a 250 ms probe the default ~15.6 ms tick is
    noise next to a 120 ms threshold.
    """

    def __init__(self, sleep_sec: float = SLEEP_PROBE_SEC) -> None:
        self._sleep = sleep_sec
        self._lock = threading.Lock()
        self._worst_ms = 0.0
        self._gil_bound_worst_ms = 0.0
        self.gil_bound_samples = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="stutter-sampler", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            cpu0 = time.process_time()
            t0 = time.perf_counter()
            self._stop.wait(self._sleep)
            span = time.perf_counter() - t0
            own_cpu = time.process_time() - cpu0
            attributed_ms = attribute_probe(span, own_cpu, self._sleep)
            if attributed_ms is not None:
                with self._lock:
                    if attributed_ms > self._worst_ms:
                        self._worst_ms = attributed_ms
                continue
            # Not attributable: keep the worst of those for diagnostics only,
            # never for a breach.
            raw_ms = (span - self._sleep) * 1000.0
            if raw_ms > 0.0:
                with self._lock:
                    self.gil_bound_samples += 1
                    if raw_ms > self._gil_bound_worst_ms:
                        self._gil_bound_worst_ms = raw_ms

    def peek(self) -> float:
        with self._lock:
            worst = self._worst_ms
            self._worst_ms = 0.0
        return worst

    def peek_gil_bound(self) -> float:
        """Worst overshoot seen in a window our own interpreter filled (never
        a breach — kept so a diagnostic can say the guard is seeing stalls it
        refuses to attribute to the machine)."""
        with self._lock:
            worst = self._gil_bound_worst_ms
            self._gil_bound_worst_ms = 0.0
        return worst

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


# ── metric (b): free VRAM ────────────────────────────────────────────────────


def free_vram_mb() -> Optional[float]:
    """Free VRAM in MB, or None when there is no NVIDIA GPU / nvidia-smi.

    Reads the governor's shared `nvidia-smi` snapshot (one read per 5 s for the
    whole process). The local copy used to spawn `nvidia-smi` itself — a
    process launch every 2 s, on top of the governor's, for the same two
    fields — and it did it with no CSIDL guard on the CLI's console.
    """
    try:
        from services.resource_governor import _nvidia_smi_snapshot

        snap = _nvidia_smi_snapshot()
    except Exception:
        return None
    vram = (snap or {}).get("vram")
    if not vram:
        return None
    try:
        return max(0.0, float(vram[1]) / (1024.0 * 1024.0))
    except (TypeError, ValueError, IndexError):
        return None


# ── the guard ────────────────────────────────────────────────────────────────


@dataclass
class PressureReading:
    stutter_ms: float
    free_vram_mb: Optional[float]


def sample_once(sampler: StutterSampler) -> PressureReading:
    """`stutter_ms` is already attributed: the sampler only reports overshoots
    measured while this process was NOT filling the interpreter (see
    StutterSampler._run)."""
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
        interval_s: float = 2.0,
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
        # 2 s, not 1 s: with the VRAM probe sharing the governor's 5 s snapshot
        # this is the sampling granularity of a floor breach (2 consecutive
        # readings, so ~4 s to act) and half the wake-ups.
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
        # Attributed stutter readings above the alert threshold. Diagnostic:
        # they never stop a job (see the module docstring).
        self.stutter_alerts = 0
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
        if reading.stutter_ms >= self.stutter_limit_ms:
            # Reported, never acted on: see the module docstring. On this box a
            # Python-timed overshoot is produced by the process that measures it
            # as readily as by the machine, so it cannot be the reason a job
            # dies.
            self.stutter_alerts += 1
            if self.stutter_alerts == 1:
                self._log.debug(
                    "system pressure: attributed stutter %.0f ms (>= %.0f) — alert only, "
                    "not stopping the worker",
                    reading.stutter_ms,
                    self.stutter_limit_ms,
                )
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
                        "system pressure: %s=%.0f (<= %.0f) — stopping transcription, "
                        "no resume until clear for %.0fs",
                        metric,
                        value,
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
        # The ONLY stop condition is a metric measured outside this interpreter.
        # A stutter reading is attributed by the sampler (it discards windows
        # our own threads filled) but it is still a Python-timed number: on this
        # box it is produced by the process that measures it as readily as by
        # the machine, which is how the worker got stopped 9 times while it
        # worked. It is counted and logged instead — `step()` does that.
        if reading.free_vram_mb is not None and reading.free_vram_mb <= self.free_vram_floor_mb:
            return ("free_vram_mb", reading.free_vram_mb, self.free_vram_floor_mb)
        return None
