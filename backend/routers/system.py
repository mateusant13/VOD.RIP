"""
System routes — focus, exit, info, version, update, ytdlp status, local media.
"""

import asyncio
import logging
import os
import platform
import threading
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from deps import (
    LIVENESS_EXECUTOR,
    HEALTH_EXECUTOR,
    INFO_EXECUTOR,
    OS_EXECUTOR,
    settings_mgr,
)
from utils import media_type_for_path, validate_local_media_path

logger = logging.getLogger(__name__)
router = APIRouter(tags=["system"])


@router.get("/api/system/disk-burden")
def disk_burden_status():
    """Is this app making the owner's slow disk crawl? (`services/disk_burden.py`)

    Answers from the last 5 s sample; `active` is only true after ~30 s of
    sustained pressure on a volume whose MEASURED latency says HDD, and only
    while VOD.RIP contributes writes or has background work in flight. The
    frontend shows the warning once per load and the checkbox persists
    `disk_warning_hidden`.
    """
    from services import disk_burden

    return disk_burden.status()


@router.get("/api/local/media")
async def local_media(path: str):
    """Stream a completed download from disk (Range-aware)."""
    try:
        loop = asyncio.get_running_loop()
        file_path = await loop.run_in_executor(
            OS_EXECUTOR,
            lambda: validate_local_media_path(path, settings_mgr),
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return FileResponse(
        str(file_path),
        media_type=media_type_for_path(file_path),
        filename=file_path.name,
    )


@router.post("/api/focus")
async def focus_app():
    """Bring the desktop window to the foreground (second-instance launch)."""
    from services.app_lifecycle import show_window
    show_window()
    return {"ok": True}


@router.post("/api/exit")
async def exit_app():
    """Shut down all processes and kill the server."""
    logger.warning("Exit requested via API — shutting down (caller traceback follows)")
    import traceback as _tb
    logger.warning("".join(_tb.format_stack(limit=8)))
    from services.app_lifecycle import request_app_exit
    request_app_exit()
    return {"ok": True, "message": "Shutting down"}


@router.get("/api/info")
async def server_info():
    # include features so /api/info reflects opt-in state
    def _features() -> dict:
        # Both imports are inside the worker, not the handler body: a lazy
        # `import` in an async def is synchronous work ON THE EVENT LOOP,
        # and this route is in the supervisor probe rotation, so the first
        # probe paid the module loads inline. Same rule as
        # asr_runtime_status below.
        from services.feature_registry import get_enabled_map

        # The map is derived from plugin_registry, which reads the in-memory
        # settings snapshot under the manager lock (the first call may probe
        # ffmpeg) — INFO_EXECUTOR, its own named pool. It must NOT share
        # LIVENESS: the ffmpeg probe is a process spawn, not a sub-second read,
        # and LIVENESS is the pool the lock-free /api/asr/runtime depends on
        # (see HEALTH_EXECUTOR above for the same head-of-line reasoning).
        # The liveness test already documents this route as INFO_EXEC.
        return get_enabled_map()

    _feats_error: Optional[str] = None
    try:
        _feats = await asyncio.get_running_loop().run_in_executor(
            INFO_EXECUTOR, _features,
        )
    except Exception as exc:  # noqa: BLE001 - a dead registry must not fail liveness
        # {} alone is indistinguishable from "no feature enabled", the same
        # broken-counter-reads-as-healthy-zero class the ASR/loop counters
        # below already answer with a *_error field.
        _feats = {}
        _feats_error = "%s: %s" % (type(exc).__name__, exc)
        logger.warning("health: feature registry probe failed: %s", _feats_error)
    try:
        from services._version import __version__ as app_version
    except ImportError:
        app_version = "0.0.0"
    return {
        "version": app_version,
        "name": "VOD.RIP 🪦",
        "desktop": os.environ.get("KICK_SERVE_UI", "").strip() == "1",
        "engine": "yt-dlp (Python)",
        "description": "Kick & Twitch VOD and clip downloader",
        "python_version": platform.python_version(),
        "features": _feats,
        **({"features_error": _feats_error} if _feats_error else {}),
    }


# ---------------------------------------------------------------------------
# ASR runtime status: the guaranteed engine, and the accelerator beside it.
#
# This route already answered "is the optional speech runtime installed?".
# It could not answer the question the GPU accelerator was added for: is
# Photon actually ON, and when it is not, WHICH of {off, misconfigured,
# retired by the breaker, degraded} is it. services/photon_asr knows all of
# that - status_summary() is documented as "everything needed to answer 'is
# Photon on, and why not?' in one call ... safe to call from a health/status
# route" - but nothing called it, so the state existed only as a one-shot log
# line from available(). The accelerator was invisible to the only interface
# the user has.
#
# TWO RULES THIS BLOCK IS BUILT AROUND, both paid for in this repo already:
#
#   1. UNMEASURED IS NOT ZERO. A counter that has never incremented is
#      reported as null with a reason, never as 0 - "0 timeouts" reads as a
#      clean run when it in fact means the accelerator was never consulted.
#      An unreadable check is unknown, never a plausible default.
#   2. THE PROBE NEVER STARTS THE ACCELERATOR. Proving CUDA needs a real
#      sidecar run on a GPU shared with another workload, so health is read
#      from the counters the engine already keeps, never by launching it.

# A check that could not be read says so. Never a zero, never a False.
_UNKNOWN_CHECK = "not measured: the check could not be read"
# The accelerator's OFF state is a decision, not a defect, and is reported
# as its own state so it is never mistaken for a broken install.
_PHOTON_DISABLED = "disabled"
# Proving CUDA means running the sidecar. The GPU on this box is shared and
# a status probe is not a workload, so this stays unverified and says why.
_PHOTON_CUDA_UNVERIFIED = (
    "unverified: proving CUDA needs a real sidecar run, and a status probe "
    "must not take the GPU to find out"
)
# The per-job device became honest in archive_transcribe._ran_device
# (4f6da7e), but it is recorded in the archive WORKER process and is not
# persisted, so this process cannot read it. Reporting the plan slot here
# would be exactly the lie that fix removed.
_DEVICE_UNREACHABLE = (
    "unknown: the per-job device is recorded in the archive worker process "
    "and is not persisted, so the API cannot read it"
)


def _counter(snap: dict, key: str) -> Optional[int]:
    """One engine counter as an int, or None when the engine never wrote it.

    None ("never measured") and 0 ("measured, nothing happened") are
    different facts; flattening them is how a counter that was never
    exercised ends up reading as a clean run.
    """
    val = snap.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return int(val)


def _env_number(name: str, default: float) -> float:
    """photon_asr's own env rule: blank, invalid or non-positive -> default.

    Mirrored rather than imported so the breaker threshold and cooldown
    reported here are the ones the breaker will actually use; the module's
    parser is private and this must not reach past its public surface.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val > 0 else default


def _photon_runtime_status() -> dict:
    """The opt-in accelerator's state, degrading to explicit unknowns.

    Never raises. Every check answers for itself and admits its own gaps, so
    one unreadable probe cannot cost the user the rest of the picture - a
    status endpoint that 500s is worse than one that names what it could not
    find out.
    """
    out: dict[str, Any] = {
        "state": "unknown",
        "enabled": None,
        "on": None,
        "reason": _UNKNOWN_CHECK,
        "switch_env": "VODRIP_PHOTON_ASR",
        "switch_default": "0",
        "model": None,
        "venv": {
            "path": None,
            "interpreter_present": None,
            "is_scratch_path": None,
        },
        "cuda": {"verified": None, "reason": _PHOTON_CUDA_UNVERIFIED},
        "weights": {"ok": None, "dir": None, "reason": _UNKNOWN_CHECK},
        "breaker": {
            "open": None,
            "seconds_remaining": None,
            "consecutive_failures": None,
            "failure_threshold": None,
            "cooldown_s": None,
        },
        "counters": {
            "measured": None,
            "attempts": None,
            "ok": None,
            "timeouts": None,
            "killed": None,
            "errors": None,
            "rejected": None,
            "weights_missing": None,
            "fallbacks": None,
        },
        "last_fallback_reason": None,
        "last_success_age_s": None,
    }
    try:
        from services import photon_asr
    except Exception as exc:  # pragma: no cover - the module is in-tree
        out["reason"] = f"{_UNKNOWN_CHECK}: {exc}"
        return out

    # Threshold and cooldown are configuration, not observation: they can be
    # read even when the live state cannot, so they are filled in first.
    out["breaker"]["failure_threshold"] = int(
        _env_number(photon_asr.MAX_FAILURES_ENV, photon_asr.DEFAULT_MAX_FAILURES)
    )
    out["breaker"]["cooldown_s"] = float(
        _env_number(
            photon_asr.BREAKER_COOLDOWN_ENV, photon_asr.DEFAULT_BREAKER_COOLDOWN_S
        )
    )

    try:
        snap = photon_asr.stats()
    except Exception as exc:
        out["reason"] = f"{_UNKNOWN_CHECK}: {exc}"
        return out
    if not isinstance(snap, dict):
        out["reason"] = f"{_UNKNOWN_CHECK}: stats() returned {type(snap).__name__}"
        return out

    # The switch, and the reason it is not being used. unavailable_reason()
    # names the one thing to fix, and distinguishes "off by design" from
    # "on and unusable" on its own - which is why it is read separately and
    # not inferred from the counters.
    try:
        reason = str(photon_asr.unavailable_reason() or "")
    except Exception as exc:
        reason = f"{_UNKNOWN_CHECK}: {exc}"
    enabled = snap.get("enabled")
    out["enabled"] = bool(enabled) if isinstance(enabled, bool) else None
    out["reason"] = reason or "usable"

    on = snap.get("enabled") is True and not reason
    out["on"] = bool(on)
    out["model"] = snap.get("model") or None

    # Venv + sidecar interpreter. A blank interpreter is a real measurement
    # (the module stats a file that is not there), not an unknown.
    py = str(snap.get("python") or "")
    out["venv"] = {
        "path": snap.get("venv") or None,
        "interpreter_present": bool(py),
        "is_scratch_path": snap.get("venv_is_sandbox"),
    }
    if not out["venv"]["is_scratch_path"] and "is_scratch_path" not in snap:
        try:
            out["venv"]["is_scratch_path"] = bool(photon_asr.venv_is_sandbox())
        except Exception:
            out["venv"]["is_scratch_path"] = None

    weights = snap.get("weights")
    if isinstance(weights, dict):
        out["weights"] = {
            "ok": weights.get("ok") if isinstance(weights.get("ok"), bool) else None,
            "dir": weights.get("dir") or None,
            "reason": weights.get("reason") or "",
        }

    # The breaker. seconds_remaining is a real measurement in both
    # directions: 0.0 means closed right now, which is a fact, not a gap.
    breaker_open = snap.get("breaker_open")
    left: Optional[float] = None
    until = snap.get("breaker_until")
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        left = max(0.0, float(until) - time.monotonic())
    out["breaker"].update({
        "open": bool(breaker_open) if isinstance(breaker_open, bool) else None,
        "seconds_remaining": left,
        "consecutive_failures": _counter(snap, "consecutive_failures"),
    })

    attempts = _counter(snap, "attempts")
    ok = _counter(snap, "ok")
    if attempts is None:
        # No attempts key at all: nothing here has been measured.
        out["counters"]["measured"] = None
    elif attempts == 0:
        # The switch may be off, the accelerator may simply never have been
        # consulted. Either way no failure count was measured, and 0 would
        # claim it was.
        out["counters"].update({"measured": False})
        out["counters"].update({
            k: None for k in (
                "attempts", "ok", "timeouts", "errors", "rejected",
                "weights_missing", "fallbacks",
            )
        })
    else:
        out["counters"].update({
            "measured": True,
            "attempts": attempts,
            "ok": ok,
            "timeouts": _counter(snap, "timeouts"),
            "errors": _counter(snap, "errors"),
            "rejected": _counter(snap, "rejected"),
            "weights_missing": _counter(snap, "weights_missing"),
            # Every attempt that did not succeed is a batch the caller
            # re-ran on sherpa-onnx. This is the number a "GPU" label can
            # quietly hide, so it is computed here rather than left to the
            # reader to infer from attempts-minus-ok.
            "fallbacks": (attempts - ok) if ok is not None else None,
        })
    out["counters"]["killed"] = None
    out["counters"]["killed_reason"] = (
        "not a separate counter: the sidecar is killed inside the timeout "
        "path, so kills are counted as timeouts"
    )

    last_error = str(snap.get("last_error") or "").strip()
    if last_error:
        out["last_fallback_reason"] = last_error
    elif out["counters"]["measured"] is True:
        out["last_fallback_reason"] = ""
    else:
        out["last_fallback_reason"] = None

    last_ok = snap.get("last_ok_at")
    if isinstance(last_ok, (int, float)) and not isinstance(last_ok, bool) and last_ok > 0:
        out["last_success_age_s"] = max(0.0, time.monotonic() - float(last_ok))

    # The state, as one word. Disabled is NOT broken and is never collapsed
    # into it; "degraded" is the one that matters for the UI, because it is
    # the state where the accelerator is on and jobs still went to the CPU.
    if out["enabled"] is None:
        out["state"] = "unknown"
    elif not out["enabled"]:
        out["state"] = _PHOTON_DISABLED
    elif _UNKNOWN_CHECK in reason:
        # The reason itself could not be read, so no state can be named from
        # it. Guessing "misconfigured" here would invent a fault.
        out["state"] = "unknown"
    elif "circuit breaker open" in reason:
        out["state"] = "retired"
    elif reason:
        out["state"] = "misconfigured"
    elif out["counters"]["fallbacks"]:
        out["state"] = "degraded"
    else:
        out["state"] = "ready"
    return out


def _parakeet_cache_root() -> Optional[Path]:
    """The sherpa model cache, resolved exactly as live_captions resolves it.

    A second, LIGHT copy on purpose: this route is in the supervisor probe
    rotation and must not import the 6k-line archive worker to stat a
    directory - the same reason services/live_captions keeps its own copy,
    which a test pins in lockstep with the worker's constants.
    """
    try:
        from services import live_captions as lc

        override = os.environ.get(lc._PARAAKEET_CACHE_ENV, "").strip()
        if override:
            return Path(override)
        from services.disk_hygiene import _migrated_model_dir, whisper_cache_dir

        base = whisper_cache_dir()
        return _migrated_model_dir(
            base / "parakeet-models", base.parent / "parakeet-models", "parakeet",
        )
    except Exception as exc:
        logger.debug("parakeet cache root unresolved: %s", exc)
        return None


def _engine_runtime_status() -> dict:
    """The GUARANTEED path: what actually transcribes when Photon is off.

    The accelerator made this question urgent - "so what is transcribing my
    VODs?" - and the answer has to come from facts this process can see.
    It shares its interpreter with the archive worker (worker_server spawns
    it with sys.executable), so sherpa-onnx availability and the model on
    disk are honest facts here. The DEVICE a job ran on is not: it is
    per-job state in the worker process, so it is reported as unknown rather
    than filled in with the plan slot.
    """
    out: dict[str, Any] = {
        "name": "parakeet",
        "runtime": "sherpa-onnx",
        "guaranteed": True,
        "model": None,
        "model_present": None,
        "model_present_reason": _UNKNOWN_CHECK,
        "model_dir": None,
        "missing_files": [],
        "model_selection": (
            "code constant (archive_transcribe.PARAKEET_MODEL); there is no "
            "runtime knob to change it"
        ),
        "sherpa_onnx": None,
        "sherpa_onnx_reason": _UNKNOWN_CHECK,
        "device": {"known": False, "value": None, "reason": _DEVICE_UNREACHABLE},
    }
    try:
        from services import live_captions as lc
    except Exception as exc:
        out["model_selection"] = f"unreadable: {exc}"
        return out
    out["model"] = lc._PARAAKEET_MODEL

    # find_spec does NOT import the module: a status probe must not pay a
    # CUDA-wheel import to learn whether one is installed.
    try:
        import importlib.util

        found_spec = importlib.util.find_spec("sherpa_onnx") is not None
        out["sherpa_onnx"] = found_spec
        out["sherpa_onnx_reason"] = (
            "importable in this interpreter" if found_spec
            else "not installed in this interpreter"
        )
    except Exception as exc:
        out["sherpa_onnx_reason"] = f"unreadable: {exc}"

    found: Optional[Path] = None
    probe_failed = False
    try:
        found = lc._parakeet_model_dir_probe()
        out["model_present"] = found is not None
        out["model_present_reason"] = (
            "all four model files present" if found is not None
            else "the model files are not all on disk"
        )
    except Exception as exc:
        probe_failed = True
        out["model_present_reason"] = f"unreadable: {exc}"
    if found is not None:
        out["model_dir"] = str(found)

    root = _parakeet_cache_root()
    if root is not None and not probe_failed:
        # The probe answers "is it there", not "what is absent" - the missing
        # filename is the part that lets someone fix it.
        expected = root / lc._PARAAKEET_DIR_NAME
        out["missing_files"] = sorted(
            f for f in lc._PARAAKEET_FILES if not (expected / f).is_file()
        )
    return out


@router.get("/api/asr/runtime")
async def asr_runtime_status() -> dict:
    """Report the ASR runtime: the guaranteed engine AND the opt-in GPU
    accelerator beside it, in one honest snapshot.

    Three things are deliberately NOT reported here, each for a reason the
    caller can see in the payload: the accelerator is never launched, the
    per-job device is not persisted so it is unknown rather than guessed,
    and a counter that was never exercised is null rather than 0.
    """

    def _status() -> dict:
        # The import goes HERE, not in the handler body. A lazy `import`
        # inside an async def is synchronous work ON THE EVENT LOOP: the
        # first probe of this route paid the whole module load inline and
        # was measured at 255ms while every other probe answered in 3-4ms.
        # This endpoint is in the supervisor probe rotation, so its first
        # call is exactly the one a watchdog sees at boot. Keeping the
        # import lazy (it is deliberately not module-level) but moving it
        # onto the worker thread preserves the light-import design.
        from services.asr_runtime import runtime_status

        # Reads the install marker file + stats the exe — blocking FS IO;
        # liveness pool (this endpoint is in the supervisor probe rotation).
        base = runtime_status()
        try:
            photon = _photon_runtime_status()
        except Exception as exc:  # pragma: no cover - the helper is total
            logger.warning("photon runtime status degraded: %s", exc)
            photon = {"state": "unknown", "reason": f"unreadable: {exc}"}
        try:
            engine = _engine_runtime_status()
        except Exception as exc:  # pragma: no cover - the helper is total
            logger.warning("asr engine status degraded: %s", exc)
            engine = {"name": "parakeet", "model_present_reason": f"unreadable: {exc}"}
        return {
            **base,
            "engine": engine,
            "photon": photon,
            # The headline number, hoisted out of photon.counters so it
            # cannot be missed: a silent fallback to CPU while the page
            # says "GPU" is the exact class of lie this endpoint ends.
            # One computed value in two places, so the two cannot drift.
            "photon_fallbacks": (
                photon.get("counters", {}).get("fallbacks")
                if isinstance(photon.get("counters"), dict) else None
            ),
        }

    return await asyncio.get_running_loop().run_in_executor(
        LIVENESS_EXECUTOR, _status,
    )


@router.post("/api/asr/runtime")
async def install_asr_runtime() -> dict:
    """Download and install the optional speech runtime on explicit request."""
    from services.asr_runtime import ensure_runtime, runtime_status

    loop = asyncio.get_running_loop()
    try:
        # Minutes-long blocking download + multi-GB verify/extract (serialized
        # by its own _install_lock anyway) — default pool, never LIVENESS:
        # 4 install calls would saturate the 4 liveness workers and queue
        # /api/health behind app work, the exact starvation the pool exists
        # to prevent.
        await loop.run_in_executor(None, ensure_runtime)
    except Exception as exc:
        logger.warning("ASR runtime installation failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # Sub-second FS stat after the install — back on the liveness pool.
    return await loop.run_in_executor(LIVENESS_EXECUTOR, runtime_status)


@router.get("/api/errors/latest")
async def latest_errors(limit: int = Query(20, ge=1, le=500)) -> dict:
    """Latest server/application errors (bounded ring, no secrets).

    Mirrors the live-captions error ring: unauthenticated but bounded (max
    500 entries, sanitized — cookies/tokens are stripped on ingest).
    """
    from services.error_log import error_log_stats, get_error_ring

    # unauthenticated but bounded (500 entries, sanitized); gate
    # behind auth when app auth lands (same caveat as live_captions_errors).
    #
    # On the liveness pool, never inline: reading the JSONL fallback is file
    # I/O, and this endpoint is read precisely when the app is unwell - the
    # moment the loop must not be asked to do disk work (2026-10-26 stall).
    loop = asyncio.get_running_loop()
    errors = await loop.run_in_executor(LIVENESS_EXECUTOR, get_error_ring, limit)
    # The bounded queue's own telemetry: drops, pending, and the worst time a
    # caller ever spent inside record_error (the loop-blocking budget).
    return {"errors": errors, "stats": error_log_stats()}


# Bound on the /api/health probe, in SECONDS.
#
# Must stay well under the dev supervisor probe timeout (2.5s,
# scripts/dev-all.mjs:215) - the supervisor kills the API after three
# consecutive misses, so a liveness answer that can take longer than the
# probe timeout is a self-inflicted outage. 1.0s leaves 2.5x headroom and
# sits far above the p50 (15ms) and p99 of a healthy probe.
_HEALTH_PROBE_BUDGET_SEC = 1.0

# SINGLE FLIGHT, because a deadline on the AWAIT does not free the WORKER.
#
# Measured 2026-10-26: the API was restarted by the dev supervisor every 25-90 s
# ("API silent on :7897 for 60s", "exited with code 1"), and a stall used 0.04
# cores against 2.4 cores when healthy - it was BLOCKED, not spinning. The cause
# is this endpoint: `_probe` runs four sqlite reads on the 9.6 GB live archive and
# they can block for the full busy_timeout (10 s). `asyncio.wait_for` stops
# WAITING at 1 s, but the executor task keeps running, so each timed-out probe
# holds one of HEALTH_EXECUTOR's 6 workers for the whole 10 s. The supervisor
# probes every 2.5 s, so 6 stalled probes exhaust the pool and from then on every
# /api/health call QUEUES - including the supervisor's own - and three misses get
# a live API taskkilled, which re-runs the boot warm wave and stalls the next one.
# A restart loop made of a liveness check.
#
# The guard below makes worker occupancy structurally 1 instead of 6: while one
# probe is inside the sqlite reads every other caller is answered from the last
# result (or the documented degraded tuple), immediately. The TTL keeps the
# steady-state cost flat under a supervisor + browser + tooling all polling.
_HEALTH_PROBE_TTL_SEC = 1.5
_probe_state_lock = threading.Lock()
_probe_inflight = False
_probe_cached: Optional[tuple] = None
_probe_cached_at = 0.0


def _probe_single_flight(read_fn):
    """Run *read_fn* at most once at a time; serve the last result to everyone else.

    The caller's deadline bounds how long /api/health WAITS; this bounds how long a
    WORKER is occupied. Those are different failures and only the second one takes
    the process down: one blocked worker is a degraded diagnostic, six is an
    endpoint that never answers again.

    Never raises from the guard itself - the health contract is that a hiccup
    degrades fields to None/False.
    """
    global _probe_inflight, _probe_cached, _probe_cached_at
    now = time.monotonic()
    with _probe_state_lock:
        if _probe_cached is not None and (now - _probe_cached_at) < _HEALTH_PROBE_TTL_SEC:
            return _probe_cached
        if _probe_inflight:
            return _probe_cached if _probe_cached is not None else (None, False, False, None, None)
        _probe_inflight = True
    try:
        fields = read_fn()
        with _probe_state_lock:
            _probe_cached = fields
            _probe_cached_at = time.monotonic()
        return fields
    finally:
        with _probe_state_lock:
            _probe_inflight = False


def _thread_count() -> int:
    """Python-managed threads in this process (pool threads are stacks, and
    stacks are commit).

    psutil's num_threads() walks the system process table with the GIL held
    (measured 300-500 ms on this box), and a ctypes Toolhelp walk was worse:
    the Python loop over every thread held the GIL for up to 1.2 s. The
    threads this app creates — executors, daemons, request workers — are all
    threading.Thread instances, so active_count() answers the question a
    supervisor asks ("did a pool run away?") without a system call. Native
    library threads (BLAS) are fixed by the runtime and are not counted.
    """
    return threading.active_count()

# The process stats are advisory (the 200 and the heartbeat are the liveness
# verdict), so one sample per second is enough for a supervisor's memory
# claim. The cache also keeps a burst of health probes off the OS counters.
_PROCESS_STATS_TTL_S = 1.0
_process_stats_lock = threading.Lock()
_process_stats_cached: tuple | None = None
_process_stats_at = 0.0


def _read_process_stats() -> tuple:
    """(private MB, RSS MB, thread count), read without holding the GIL.

    psutil's process-table call holds the GIL throughout (measured 300-500 ms
    per call here), so it freezes the loop even from a worker thread. ctypes
    releases the GIL around the Win32 call, and POSIX /proc reads are cheap.
    """
    if os.name != "nt":
        try:
            import psutil

            proc = psutil.Process()
            with proc.oneshot():
                info = proc.memory_info()
            private = getattr(info, "private", info.rss)
            return (
                round(private / 1_048_576, 1),
                round(info.rss / 1_048_576, 1),
                _thread_count(),
            )
        except Exception:  # noqa: BLE001 - a missing psutil never breaks /api/health
            return None, None, None
    import ctypes
    from ctypes import wintypes

    class _PMC(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX
        _fields_ = [  # noqa: RUF012
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    try:
        fn = ctypes.windll.psapi.GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        fn.restype = wintypes.BOOL
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        if not fn(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb
        ):
            return None, None, None
        return (
            round(pmc.PrivateUsage / 1_048_576, 1),
            round(pmc.WorkingSetSize / 1_048_576, 1),
            _thread_count(),
        )
    except Exception:  # noqa: BLE001 - health degrades, never raises
        return None, None, None


def _process_stats() -> tuple:
    """(private MB, RSS MB, thread count), refreshed at most once per second."""
    global _process_stats_cached, _process_stats_at
    now = time.monotonic()
    with _process_stats_lock:
        if (
            _process_stats_cached is not None
            and now - _process_stats_at < _PROCESS_STATS_TTL_S
        ):
            return _process_stats_cached
        fields = _read_process_stats()
        _process_stats_cached = fields
        _process_stats_at = time.monotonic()
        return fields


@router.get("/api/health")
async def health():
    """Aggregate liveness for external supervisors (dev-all, launcher watchdog).

    Answering 200 is itself the liveness proof; the fields let a supervisor
    tell the app's real state: queue backlog, detached worker/background
    daemons, and the age of the app's own 30s heartbeat (stale heartbeat
    with a live process = hung app). Best-effort — a DB hiccup degrades
    fields to None/False, never raises."""
    from services import archive_db

    def _probe_reads() -> tuple:
        # Each sqlite read keeps its own degrade-to-None/False; the whole
        # probe runs on one worker thread so a WAL-busy first-touch (the
        # shared connection serialises behind the write lock) can never
        # stall the event loop — /api/health is what supervisors watch.
        # It runs on its OWN pool (HEALTH_EXECUTOR), not LIVENESS: these
        # reads are the one liveness path that can block for the full
        # busy_timeout, and sharing a 4-worker pool with the lock-free
        # endpoints let a stalled probe queue /api/asr/runtime behind it.
        # Off-loop protects the loop; a separate pool protects the peers.
        try:
            pending = archive_db.has_pending_jobs()
        except Exception:
            pending = None
        try:
            worker = archive_db.worker_live(age_s=45, tag="transcribe")
        except Exception:
            worker = False
        try:
            background = archive_db.worker_live(age_s=90, tag="background")
        except Exception:
            background = False
        try:
            activity_age = archive_db.worker_heartbeat_age("app-activity")
        except Exception:
            activity_age = None
        try:
            # SUBS_PO_TOKEN_POLICY monitor (event-driven; see youtube_diag).
            # A rollout of the subtitles PO-Token policy silently discards
            # caption tracks, so supervisors need a greppable 'is it firing
            # yet' signal — last sighting + count in the trailing hour.
            # Best-effort like the rest of health: a hiccup degrades to None,
            # never a 500.
            # Off-loop for the same reason as the sqlite reads above: the
            # FIRST call rehydrates the ring from the pot-policy JSONL
            # (services/youtube_diag._pot_rehydrate), which is a real file
            # read + parse of a growing log; on an already-loaded box that
            # is exactly the kind of blocking IO the 23c600f9 pass moved.
            from services.youtube_diag import subs_pot_policy_status

            subs_pot = subs_pot_policy_status()
        except Exception:
            subs_pot = None
        return pending, worker, background, activity_age, subs_pot

    def _probe() -> tuple:
        # Single-flight: at most ONE worker may ever be inside the sqlite reads,
        # so a DB stall can never exhaust HEALTH_EXECUTOR (see the constants above).
        return _probe_single_flight(_probe_reads)

    # LIVENESS MUST NOT DEPEND ON READINESS.
    #
    # Measured 2026-10-14: 5 of 40 probes of this endpoint timed out (a 12.5%
    # failure rate, latencies p50 15 ms but max 1.85 s, 3 probes over 1 s),
    # because _probe() runs four sqlite reads plus a JSONL parse in ONE worker
    # thread. Those reads can block for the full sqlite busy_timeout (10 s),
    # which is 4x the dev supervisor's own 2.5 s probe timeout
    # (scripts/dev-all.mjs:215). Three missed probes in a row and the
    # watchdog taskkills a LIVE api mid-request - the very failure class
    # HEALTH_EXECUTOR was created to prevent, reintroduced one layer up.
    #
    # The supervisor only needs the 200; every field here is already
    # best-effort and documented to degrade to None/False. So bound the
    # probe and answer either way: a slow diagnostic degrades, it no longer
    # takes the liveness answer down with it.
    try:
        pending, worker, background, activity_age, subs_pot = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(HEALTH_EXECUTOR, _probe),
            timeout=_HEALTH_PROBE_BUDGET_SEC,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "health probe exceeded %.1fs - answering with degraded fields",
            _HEALTH_PROBE_BUDGET_SEC,
        )
        pending, worker, background, activity_age, subs_pot = None, False, False, None, None
    from services import loop_beat as _loop_beat
    from services import memory_ceiling as _memory_ceiling
    from services.user_activity import user_is_active

    def _memory_ceiling_status() -> dict:
        try:
            return _memory_ceiling.status()
        except Exception:  # noqa: BLE001 - health degrades, never raises
            return {"private_mb": None, "ceiling_mb": None, "over": None, "age_s": None}

    # psutil holds the GIL for its process-table call, so even a worker thread
    # would stall the loop; the shared 1 Hz cache above bounds both.
    mem_private_mb, mem_rss_mb, threads = await asyncio.to_thread(_process_stats)

    return {
        "ok": True,
        "name": "VOD.RIP",
        "queue_pending": pending,
        # Per-pool backlog (deps.executor_pressure): `queued` waiting, `busy`
        # worker threads, `max` ceiling. "The click took 3 s" used to have no
        # numerator — a queued request and a slow one looked identical from
        # outside. Pure memory read, no I/O.
        "executors": _executor_pressure(),
        # Declared private-commit ceiling, measured (services/memory_ceiling).
        # `age_s` makes a stale sample visibly stale: a green field that is two
        # hours old is not evidence.
        "memory": _memory_ceiling_status(),
        "worker_alive": worker,
        "background_alive": background,
        "app_activity_age_s": activity_age,
        "subs_pot_policy": subs_pot,
        # THIS PROCESS'S DECLARED CEILING, MEASURED FROM OUTSIDE.
        #
        # run.py declares "<= 900 MB private commit, lifetime = the dev server"
        # (see its BLAS-thread block), and the watcher's COMMIT DMs read a
        # NEIGHBOURING number off the same pid and ask the owner to pay for it.
        # Two measurements of one process must not need a python probe each
        # time: these three fields are the process's own page-file-backed
        # reservation, resident set and thread count. They are sampled
        # together off the loop above, at most one second old, so a DM and
        # the receipt quote the same number.
        "mem_private_mb": mem_private_mb,
        "mem_rss_mb": mem_rss_mb,
        "threads": threads,
        # In-memory, free, and the one field a supervisor needs before it is
        # allowed to interrupt the app: true while a person is waiting on a
        # click/seek (services.user_activity). dev-all waits for this to go
        # false before POSTing /api/exit on a backend file change, so a
        # reload can no longer kill an in-flight preview.
        "busy": user_is_active(),
        # Age of the event loop's own beat (services.loop_beat), in seconds.
        # run.py's listener watchdog reads the beat in-process to tell a STARVED
        # loop from a DEAD one (the 2026-10-27 19:18 kill: three 12 s silent
        # probes killed a process that had answered 23 s earlier and still lost
        # every open preview session). Exposing it here is what makes that
        # mechanism checkable from outside: a healthy app answers with an age
        # near 0, and a growing age means the loop is not scheduling.
        "loop_beat_age_s": (
            None if (self_age := _loop_beat.age()) is None else round(self_age, 3)
        ),
        # §56.1's body-sid audit population (services.preview.hls). A zero only
        # means something with its denominator, and a log line every 200 serves is
        # not an answer a person can read on demand: these two counters turn
        # "did a playlist body ever carry another session's id?" into one request.
        # `playlist_audits` = playlist bodies audited since process start,
        # `playlist_foreign_audits` = of those, how many named a foreign session.
        **_playlist_audit_counters(),
        # `vod_warm_misses*` = channel-row expands that found nothing to warm
        # (§58.3). The client reports each one as a `vod_warm_miss` timing event;
        # without this field the rate was only readable by a probe that already
        # knew the module variable existed.
        **_vod_warm_miss_counters(),
        **_vod_playback_cache_counters(),
        # Verdict of the POT behavioural self-check (services.youtube_pot_service).
        # That probe used to be an import-time connect costing 200.5 ms of every
        # boot (audit row R02); it is now lazy + memoised, so without this field
        # its verdict would only be visible in a log line. `state` is `pending`
        # until the POT path is first used. Pure memory read — never triggers it.
        **_pot_contract_status(),
    }


def _pot_contract_status() -> dict:
    """Read the POT self-check verdict without importing the POT module for it.

    `pending` is the honest answer before first use; a fault gets its own field
    so it cannot be confused with "not run yet".
    """
    try:
        from services.youtube_pot_service import pot_service_contract_status

        return {"pot_contract": pot_service_contract_status()}
    except Exception as exc:  # noqa: BLE001 - health must never fail on a diagnostic
        return {"pot_contract_error": f"{type(exc).__name__}: {exc}"[:200]}


def _executor_pressure() -> dict:
    """Per-pool backlog from deps (PS28). Never raises: a diagnostic must not
    be able to fail a liveness answer."""
    try:
        from deps import executor_pressure

        return executor_pressure()
    except Exception as exc:  # noqa: BLE001 - health must never fail on a diagnostic
        return {"executors_error": f"{type(exc).__name__}: {exc}"[:200]}


def _vod_warm_miss_counters() -> dict:
    """Read the VOD-warm-miss counters (§58.3). Never raises, never lies.

    A fault used to degrade to `{}`, which is INDISTINGUISHABLE on the wire from
    "no misses recorded yet" - a broken counter would read as a healthy zero, the
    same class as a status field describing a file that no longer exists.
    Found by the mandated review of §67 (2026-10-28). The numbers are still
    omitted (a diagnostic must not invent a count) and the fault gets its own
    field, carrying the exception type so a reader knows what broke.
    """
    try:
        from services.preview_timing import vod_warm_miss_counters

        return vod_warm_miss_counters()
    except Exception as exc:  # noqa: BLE001 - health must never fail on a diagnostic
        return {"vod_warm_misses_error": f"{type(exc).__name__}: {exc}"[:200]}


def _vod_playback_cache_counters() -> dict:
    """Read the Twitch VOD playback cache snapshot. Never raises."""
    try:
        from services.twitch_gql_service import vod_playback_cache_stats

        return vod_playback_cache_stats()
    except Exception as exc:  # noqa: BLE001 - health must never fail on a diagnostic
        return {"vod_playback_cache_error": f"{type(exc).__name__}: {exc}"[:200]}


def _playlist_audit_counters() -> dict:
    """Read the preview body-sid audit counters without importing heavy modules.

    A counter that cannot be read reports WHY, the way both sibling readers
    above do. Returning `{}` said "there is no audit data", which is a
    different claim from "the audit counters could not be measured" -- and
    the empty dict also silently dropped the denominator, which is the one
    thing these counters exist to carry (see the module docstring of
    tests/test_health_playlist_audit_counters.py).
    """
    try:
        from services.preview import hls as _hls

        return {
            "playlist_audits": int(getattr(_hls, "_PLAYLIST_AUDITS", 0) or 0),
            "playlist_foreign_audits": int(getattr(_hls, "_PLAYLIST_FOREIGN_AUDITS", 0) or 0),
        }
    except Exception as exc:  # noqa: BLE001 - health must never fail on a diagnostic
        return {"playlist_audit_error": f"{type(exc).__name__}: {exc}"[:200]}


@router.get("/api/app/version")
async def app_version():
    try:
        from services._version import __version__
    except ImportError:
        __version__ = "0.0.0"
    return {"version": __version__}


@router.get("/api/update/check")
def update_check(force: bool = False):
    """Update check - deliberately a SYNC handler so FastAPI runs it in its
    threadpool.

    Measured 2026-10-24 (`tmp/scan-onloop-blocking.py`): this was `async def`
    calling `UpdateChecker.check()`, which is `requests.get(..., timeout=15)`
    against api.github.com. On the event loop that stalls EVERY other request,
    including /api/health, for as long as the network takes - up to the full
    15 s timeout. The UI calls it whenever the Settings tab opens
    (src/App.tsx loadUpdateStatus), so opening Settings could make the whole
    API look dead to the browser and to the dev supervisor. A plain `def`
    moves the same call to the threadpool with no other change.
    """
    from services.settings import _get_appdata_dir
    from services.updater import UpdateChecker
    try:
        from services._version import __version__
    except ImportError:
        __version__ = "0.0.0"
    checker = UpdateChecker(__version__, _get_appdata_dir())
    release = checker.check(force=force)
    return {"current": __version__, "update": release}


@router.post("/api/update/apply")
async def update_apply():
    from services.settings import _get_appdata_dir
    from services.updater import UpdateChecker
    try:
        from services._version import __version__
    except ImportError:
        __version__ = "0.0.0"
    checker = UpdateChecker(__version__, _get_appdata_dir())
    pending = checker.get_pending() or checker.check(force=True)
    if not pending:
        raise HTTPException(status_code=404, detail="No update available")
    result = checker.download_and_install(pending)
    if not result.ok:
        raise HTTPException(status_code=500, detail=result.message or "Update failed")
    return {"ok": True, "message": result.message or "Installing update"}


@router.get("/api/ytdlp/status")
async def ytdlp_status():
    try:
        import yt_dlp
        return {"available": True, "version": yt_dlp.version.__version__}
    except ImportError:
        return {"available": False, "version": None}


@router.post("/api/presence")
async def presence(body: dict):
    """Presence heartbeat: POST {foreground: bool} toggles governor ceiling 40%<->80%."""
    fg = bool(body.get("foreground", True)) if isinstance(body, dict) else True
    try:
        from services.resource_governor import get_governor
        target = get_governor().set_foreground(fg)
    except Exception:
        target = 0.80 if fg else 0.40
    return {"foreground": fg, "effective_target": target}
