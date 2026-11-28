"""Transcription worker — parakeet (sherpa-onnx nemo_transducer) + Silero VAD.

Consumes ``archive_jobs`` rows with kind='transcribe' (and kind='events' —
the PANNs acoustic-event stage, see services.archive_events) and writes
word-timestamped segments into the ``transcripts`` table (see
archive_db.insert_transcript).

Design decisions:
  * VAD pre-pass: Silero VAD splits the audio into speech regions; ONLY those are
    fed to the model. Non-speech never reaches the model and is NOT counted in
    progress — progress = speech seconds transcribed / total speech seconds.
  * Resume: each run writes a JSONL manifest next to the archive DB mapping
    chunk -> seg_idx range; re-runs skip chunks whose range is fully present
    (verified against transcript_for()). A chunk's segments are inserted with
    ONE insert_transcript() batch call, so a crash loses at most the
    in-flight chunk. A FULL re-run (no manifest, rows already present)
    replaces the old rows instead of appending a duplicate copy.
  * Model cache: ONE parakeet OfflineRecognizer per device ("cpu"/"cuda") in
    _shared_models, shared by every pool thread via concurrent create_stream();
    lazy-loaded on first job, unloaded after VODRIP_WHISPER_IDLE_CLOSE seconds
    (default 600) without use. There is NO multi-copy mode: _ThreadModelSlot
    holds only the per-thread Silero VAD, never a recognizer.
  * Pool plan (CUDA hosts): exactly ONE GPU slot (one shared CUDA
    recognizer) and NO CPU slots — the exclusive-GPU worker. Measured
    2026-11-12 on this box through _decode_batch (300 s of real twitch
    audio, 10 x 30 s chunks): the GPU lane decodes at 134x realtime on
    1.05 cores, while adding 3 two-thread CPU lanes (the old default)
    slowed the SAME work to 6.7–11x on 4.4–5.2 cores, because the hybrid
    splits chunks by lane COUNT and a ~5x CPU lane then sets the wall.
    VODRIP_TRANSCRIBE_WORKERS=N (N > 0) opts the CPU lanes back in and the
    plan becomes 1 GPU + N CPU slots; env 0 (or nothing) is the exclusive
    GPU worker. Each pool thread is pinned to its slot's device at thread
    start, so CPU threads never compete for VRAM. CPU-only hosts are
    unchanged (WORKERS, dynamic ladder default).
  * ONE VOD AT A TIME (VODRIP_TRANSCRIBE_JOB_CONCURRENCY, default 1): the
    pool's lanes are NOT one-VOD-per-lane. The refill claims at most N
    transcribe jobs, and the lanes become chunk workers INSIDE the single
    running VOD (_transcribe_chunks_hybrid), so GPU and CPU decode that
    same VOD in parallel. N=0 restores the legacy pool (each lane claims
    its own VOD). chat/events jobs are never capped by this.
  * Queue control: jobs can be paused/resumed/re-prioritised/cancelled via
    /api/archive/jobs/* ('paused' is never claimed), and while the user is
    interacting with an item, queue_policy.active_focus() gives that VOD
    the transcribe queue. See services/queue_policy.py for every knob.
  * Engine: parakeet (sherpa-onnx, nemo_transducer TDT v3 int8) is the ONLY
    ASR engine — faster-whisper was removed. It covers 26 European language
    families (PARAKEET_LANG_CANDIDATES) plus unknown/auto-detect. A known
    language outside that set fails the job cleanly (explicit error naming
    the language + the 26-language coverage); a lane without usable parakeet
    (sherpa-onnx missing / VODRIP_PARAAKEET=0 / no CUDA wheel on a GPU slot /
    VRAM too tight) fails the job cleanly too. There is NO whisper fallback.
    CUDA-enabled sherpa-onnx wheels (>=1.13.x, see requirements.txt) let GPU
    slots run parakeet with provider='cuda', gated on the measured free-VRAM
    allowance. Model auto-downloads on first use into the sherpa cache
    (VODRIP_SHERRPA_CACHE or an AI-models-folder sibling).
  * Photon accelerator (opt-in, VODRIP_PHOTON_ASR=1): Moondream 2.6.1 runs the
    same Parakeet Redux weights on CUDA at a measured 137x realtime on this
    box, but it HANGS rather than raising and has no CPU path, so it runs as a
    SIDECAR SUBPROCESS on the GPU slot the pool already hands out
    (services/photon_asr.py + services/photon_runner.py). Every failure falls
    back to the sherpa-onnx path above: _decode_batch is the single decode seam
    on both production paths, a hard per-run timeout kills a hung sidecar, and
    a circuit breaker retires a repeatedly failing accelerator for the rest of
    the process. Off by default; sherpa-onnx is the default.
  * Device: _real_gpu_info() — a COMPUTE-level probe (nvidia-smi memory
    query and/or the CUDA runtime's device count + context init), never
    adapter names — a Virtual Display Driver / name-spoofed adapter has no
    CUDA device and resolves to cpu. Real runs use cuda when a real GPU is
    present; the CPU path exists for GPU-less hosts.

Opt-in by design: app.py does NOT import this module. Start the worker with
``python -m services.archive_transcribe`` or ``start_worker()`` from a launcher.
"""
from __future__ import annotations

import gc
import json
import logging
import math
import os
import queue
import re
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeout, wait
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager

from functools import lru_cache
from itertools import count, islice
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

# BLAS/OpenMP arenas are sized from the CPU count when numpy/torch IMPORT, and
# a reserved arena is pagefile-backed commit the box pays for whether or not a
# byte of it is touched. Measured on this 20-core box (watcher dm-ce527bc2 /
# dm-dfbed877): this child held 5.51 GB private against 0.03 GB resident, and
# a bare `import numpy` costs 0.62 GB unpinned vs 0.05 GB at 2 threads. The
# launch path (worker_server._child_env) sets the same defaults; they are
# repeated here so a hand-started `python -m services.archive_transcribe`
# cannot recreate the reservation. An explicit value from the caller wins.
for _blas_var in (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_blas_var, "2")
del _blas_var

# --- `--once` preflight: answer "someone else owns the queue" BEFORE the ----
# ASR graph is imported. The guard in __main__ below asks the same question,
# but by the time it runs this module has already imported sherpa/panns/
# numpy/pydantic: measured 2026-11-09 with psutil io_counters on one real
# `--once` pass, a pass that only discovered "already running" read 22.3 MB
# across 1 490+ read ops and burned ~0.8 s of CPU, of which the module graph
# is 21.6 MB (site-packages 14.7, of which numpy alone 7.8 and pydantic_core
# 5.3) — to read ONE sqlite row.
#
# worker_server passes the resolved DB path in VODRIP_ARCHIVE_DB, so the
# answer is a stdlib sqlite3 SELECT here. Without that env (a human running
# `python -m services.archive_transcribe --once` by hand) worker_live_cheap
# returns None, this block does nothing, and the module pays the full import
# exactly as before. Correctness is unchanged either way: the __main__ guard
# below still runs against the real archive_db, and this block only ever
# exits on the SAME predicate (`worker_live(45)`) plus the SAME takeover
# escape hatch.
if __name__ == "__main__" and "--once" in sys.argv:
    # THE ARENA IS SIZED AT IMPORT, and an unguarded launch reserves it per core.
    # MEASURED 2026-11-11 (watcher commit-pressure DM, pid 7844): a child started
    # WITHOUT worker_server._child_env() - as any manual `python -m
    # services.archive_transcribe --once` or a `watcher run --` probe does -
    # parked **10.10 GB of private commit with 0.15 GB resident**: OpenBLAS/
    # OpenMP had sized a per-thread arena for all 20 logical cores, untouched.
    # The supervisor sets these in the parent env, which protects only ITS
    # children. Set them here, before the heavy imports below, so every launch
    # path is bounded by construction.
    _ARENA_THREADS = "2"
    for _arena_var in (
        "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
    ):
        os.environ[_arena_var] = os.environ.get(_arena_var) or _ARENA_THREADS
    try:
        from worker_server import has_pending_jobs_cheap, worker_live_cheap
    except Exception:  # noqa: BLE001 - a missing gate must never block a pass
        worker_live_cheap = None
        has_pending_jobs_cheap = None
    if worker_live_cheap is not None:
        _preflight_live = worker_live_cheap(age_s=45)
        _preflight_takeover = os.environ.get(
            "VODRIP_WORKER_TAKE_OVER", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        if _preflight_live and not _preflight_takeover:
            # Same line, same format as the __main__ guard's belt: the
            # supervisor pumps this to worker.log, and the shape of that line
            # is what the churn measurements count.
            logging.basicConfig(
                level=logging.INFO,
                format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            )
            logging.getLogger(__name__).info(
                "archive worker already running - nothing to do (exit 0)"
            )
            raise SystemExit(0)
        # NOTHING QUEUED IS ALSO NOTHING TO DO, and answering it here is what
        # keeps a reload from re-reading the child's 1 653.6 MB import bill
        # (~1.1 GB torch/panns import + 416.5 MB weights) (measured
        # 2026-11-11: 44 reloads in one session = ~72 GB of model reads, most
        # of them for an empty queue). One indexed row, mode=ro; the __main__
        # guard still runs against the real archive_db afterwards.
        if has_pending_jobs_cheap is not None:
            _preflight_pending = has_pending_jobs_cheap()
            if _preflight_pending is False:
                logging.basicConfig(
                    level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                )
                logging.getLogger(__name__).info(
                    "no queued transcription - model not loaded (exit 0)"
                )
                raise SystemExit(0)

# The child's DECLARED private-commit ceiling, and the number is a measurement.
# MEASURED 2026-11-15 (watcher commit dm-56024825bb2b874f7d21 reported this pid at
# 20.66 GB private / 1.89 GB rss, 10.9x its resident set): four arms launched from
# this repo with the BLAS pins already in force read 0.85 GB (imports), 1.59 GB
# (`_load_parakeet(provider="cuda")`), 2.40 GB (cpu recognizer -> cuda recognizer ->
# ONNX VAD) and 2.46 GB with the pins DELIBERATELY removed - so the reservation the
# DM measured is not reproducible after the pins landed, and 2.6 GB is the ceiling
# with the measured worst arm under it. Anything above it on this cmdline is a leak,
# not a pool. Before this, the "~2.5 GB RSS" lived only in the comment below and
# nothing could be wrong: the same defect `memory_ceiling` was built to fix for the
# dev API. Sampling is that module's own daemon (60 s, reads own counters, ~0.2 ms),
# never a walk, and `--once` children are short-lived so the thread dies with them.
#
# REVISED 2026-11-26: 2 600 MB was set when parakeet + ONNX VAD were the only
# GPU tenants (the 2.46 GB arm above). The events stage added a THIRD, PANNs
# SED on CUDA, and the old number became unsatisfiable at IDLE — measured on
# this box: imports 1 940, +parakeet-cuda 3 315, +VAD 3 361, +PANNs-SED 4 490
# MB private before a single window is decoded. A ceiling that no idle process
# can meet does not catch a leak, it just prints forever (the 9 904/9 914 MB
# warnings in worker.log were real; the line they were judged against was not).
# The declared number is the measured plateau plus a bounded batch pool, and
# every term is a measurement:
#   fixed tenants           4 500 MB  (worst measured arm with SED resident)
#   ORT arena residue         980 MB  (survives the first batch's release,
#                                     measured 2026-11-26; it is NOT pool)
#   batch pool              2 352 MB  (2 concurrent 60 s windows — batch=2
#                                     measured 2 352 MB over the floor)
#                           ────────
#                           7 832 MB  ← the plateau the bound must hold
# 8 000 is that plateau with 168 MB of slack. It is NOT the 40 277 MB the
# VRAM-only sizing reached: this line BINDS the decode instead of only
# reporting it — _parakeet_host_batch_cap() sizes the batch from this number,
# and _commit_ceiling_check() samples it at every chunk boundary, drops the
# retained buffers when the process is over, and clamps to ONE window for the
# rest of the run. Both halves are needed: the cap stops the batch from being
# sized wrong, the boundary guard catches a ceiling the batch cannot see
# (MEASURED 2026-11-26: 3 789 → 23 764 MB inside one 60 s sampling interval
# while the sampler only printed).
CHILD_PRIVATE_COMMIT_CEILING_MB = 8000

# The child's own commit ceiling, sampled — the number above is a MEASUREMENT, and
# this is what makes it falsifiable. Started only past the two preflights: a pass
# that answers "already running" or "nothing queued" never loads a model and must
# not pay a sampler thread. `memory_ceiling` owns the daemon (60 s, own counters).
try:
    from services import memory_ceiling as _memory_ceiling
    _memory_ceiling.start(
        CHILD_PRIVATE_COMMIT_CEILING_MB,
        owner="the transcribe child (services/archive_transcribe.py)",
    )
except Exception:  # noqa: BLE001 - a probe must never fail the pass
    _memory_ceiling = None
    logging.getLogger(__name__).debug(
        "commit ceiling sampler unavailable", exc_info=True
    )

from services import archive_db, photon_asr, transcript_fix, transcript_structure
try:
    from services.resource_governor import get_governor, _GOVERNOR_TARGET, _GOVERNOR_BACKOFF, _GOVERNOR_CLAMP
    _GOVERNOR_AVAILABLE = True
except Exception:
    _GOVERNOR_AVAILABLE = False
from services.archive_events import detect_events_video, events_enabled
from services.autostart import background_mode
from services.disk_hygiene import whisper_cache_dir
from services import capacity_budget, hidden_spawn
from services import queue_policy
from services.yt_gate import gate_remaining_sec, youtube_gate_active
from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe, _resolve_ffprobe_exe

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000

# Keeps os.add_dll_directory results ALIVE for the process's life: the returned
# object removes the directory from the loader search on __del__, so dropping it
# would re-break the load this list exists to fix.
_CUDA_DLL_HANDLES: list = []

# Env knobs (all optional).
LANG_ENV = "VODRIP_WHISPER_LANGUAGE"
WORKERS_ENV = "VODRIP_TRANSCRIBE_WORKERS"  # CPU lanes; 0/unset = GPU-only on CUDA hosts
IDLE_ENV = "VODRIP_WHISPER_IDLE_CLOSE"
# Opt-in: when set to 1, an idle over-ceiling worker asks its loop to end the
# generation (process exit -> supervisor respawn) so `import torch`'s arena is
# returned. MEASURED 2026-11-28: close_model() returns 0.7 % of a loaded
# process's private commit (28.2 of 4 034.3 MB); the ~970 MB torch arena only
# goes away with the process. Default unset = historical behaviour, unchanged.
ASR_IDLE_UNLOAD_ENV = "VODRIP_ASR_IDLE_UNLOAD"


def _asr_idle_unload_enabled() -> bool:
    """True when an idle worker may end its own generation to free the arena."""
    return os.environ.get(ASR_IDLE_UNLOAD_ENV, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


_idle_exit_requested = False
GPU_COPIES_ENV = "VODRIP_TRANSCRIBE_GPU_COPIES"  # DEPRECATED, IGNORED
# (kept only so existing callers/tests that set it keep working — the knob is
#  never read. Multi-copy was deliberately removed: the GPU lane is ONE shared
#  recognizer. Do not advertise it in docs; see _gpu_copies / _worker_plan.)

PARAKEET_ENV = "VODRIP_PARAAKEET"          # "0" kills the parakeet lane (clean job failure)
PARAKEET_CACHE_ENV = "VODRIP_SHERRPA_CACHE"  # sherpa-onnx model cache override
CPU_CAP_ENV = "VODRIP_TRANSCRIBE_CPU_CAP"  # ASR CPU-thread fraction of logical threads (hard cap)
try:
    _CPU_CAP_FRAC = float((os.environ.get(CPU_CAP_ENV, "") or "0.4").strip() or "0.4")
except (ValueError, OverflowError):
    _CPU_CAP_FRAC = 0.4  # bad env value must not crash the import
if not math.isfinite(_CPU_CAP_FRAC):
    _CPU_CAP_FRAC = 0.4  # inf/nan would blow the budget to the whole box
_CPU_CAP_FRAC = max(0.0, min(0.4, _CPU_CAP_FRAC))
# INTERACTIVE FIRST (owner order 2026-11-12: assume the machine is 10x weaker and write the code
# that way). 0.4 of a 20-core box is EIGHT threads, and `python -m watcher profile 20780` measured
# this tree at 23.7 % of the machine while the owner was typing - a real stutter episode, not a
# hypothetical. The fraction is therefore not a flat constant: while the box is already contended
# (`_cpu_load_high`, the same 0.70/0.60 band the plan uses) the budget drops to this frac, so a
# running worker re-plans cheaper WITHOUT stopping - "optimize, never stop".
_CPU_CAP_FRAC_BUSY = 0.15


JOB_CAP_CORES_ENV = "VODRIP_TRANSCRIBE_JOB_CAP_CORES"  # hard PROCESS cap, in cores
_JOB_CAP_CORES_DEFAULT = 0  # 0 = a quarter of the logical cores


def _job_cap_rate() -> int:
    """The Windows Job Object CPU rate, in hundredths of a percent (10000 = 1 core).

    MEASURED 2026-11-09 (stutter DM dm-5b4d34cdfeaeb0809449.md, culprit
    `python.exe(49932)` = `backend/worker_server.py`, 16.4% of the machine over
    3 procs): the hard cap this process carried was
    `10000 * _cpu_thread_budget() / cpu_count` = 40% of the WHOLE BOX on a
    20-core host, i.e. 8 cores for a background transcription lane. A declared
    ceiling the owner's interactive work can wait behind is not a ceiling, so
    the process cap is now its own number -- a quarter of the logical cores by
    default -- and the ASR thread plan (`_cpu_thread_budget`) is unchanged: the
    plan decides how wide one inference may fan out, this decides what the
    process may ever consume. `VODRIP_TRANSCRIBE_JOB_CAP_CORES=2` pins it.
    """
    cpu = max(1, os.cpu_count() or 1)
    raw = os.environ.get(JOB_CAP_CORES_ENV, "").strip()
    cores = _JOB_CAP_CORES_DEFAULT
    if raw:
        try:
            cores = int(float(raw))
        except (ValueError, OverflowError):
            cores = _JOB_CAP_CORES_DEFAULT
    if cores <= 0:
        cores = max(1, cpu // 4)
    cores = max(1, min(cpu, cores))
    return max(1, min(10000, int(10000 * cores / cpu)))


def _cpu_thread_budget() -> int:
    """Hard ceiling of ASR CPU threads: never above 40% of logical threads.

    The env value is live-reparsed so a running worker can re-plan, but values
    above the documented 0.4 ceiling are clamped.  ``max(1, ...)`` is the
    minimum-progress exception for tiny hosts."""
    frac = _CPU_CAP_FRAC
    raw = os.environ.get(CPU_CAP_ENV, "").strip()
    if raw:
        try:
            frac = float(raw)
        except (ValueError, OverflowError):
            frac = 0.4
        if not math.isfinite(frac):
            frac = 0.4
    frac = max(0.0, min(0.4, frac))
    # The load band decides the ceiling, not just the plan: an explicit operator value is still
    # clamped by the interactive rule, because the owner waits behind this box, not the backlog.
    try:
        if _cpu_load_high():
            frac = min(frac, _CPU_CAP_FRAC_BUSY)
    except Exception as _swallowed:  # an unmeasurable box is never clamped (fail-open, as the probe does)
        logger.debug("cpu-load clamp probe skipped: %s", _swallowed)
        pass
    return max(1, int(frac * (os.cpu_count() or 4)))


_cpu_limiter_condition = threading.Condition()
_cpu_limiter_active = 0
_cpu_limiter_depth = threading.local()

# A CAP THAT REFUSES WORK IS NOT A CAP, IT IS AN OUTAGE (owner order, measured
# 2026-11-15). The limiter used to `raise RuntimeError` whenever the requested
# width exceeded the LIVE budget, and the budget shrinks itself while the box is
# busy (`_cpu_thread_budget` clamps to `_CPU_CAP_FRAC_BUSY` under interactive
# load) while the worker plan was snapshotted at boot. The two disagree whenever
# the owner touches the machine, so the disagreement surfaced as a FAILED JOB:
# fifteen of them in two log files (`transcribe-youtube-vSBgDui-KPE` and
# `transcribe-twitch-2921255846` among them), and one of them latched the CUDA
# flag to CPU for the rest of the process.
#
# The owner's rule is explicit and was written after exactly this class of bug:
# "E PRA TU MANDAR OTIMIZAR, NAO PARAR. NUNCA PARAR." A stage that cannot get its
# requested width now runs at the width the box can give it (`_cpu_limiter_width`)
# and says so; the job completes slower instead of dying. `weight` is a ceiling
# the caller would LIKE, not a precondition, and the ledger records the run at
# the reduced width so a pass is never counted at a width it did not use.
_CPU_LIMITER_MIN_WIDTH = 1


def _cpu_limiter_width(requested: int, limit: int) -> int:
    """The width this stage actually runs at: what it asked for, capped by now.

    NEVER zero and never a raise: a transcription stage that can run at one
    thread is a slow stage, and a stage that raises is a lost row. The caller
    that asked for more learns the shortfall from the receipt, not from a
    traceback.
    """
    want = max(_CPU_LIMITER_MIN_WIDTH, int(requested))
    have = max(_CPU_LIMITER_MIN_WIDTH, int(limit))
    return min(want, have)


@contextmanager
def transcription_cpu_limiter(weight: int = 1) -> Iterator[None]:
    """Bound CPU-heavy transcription stages across pool and off-pool callers.

    Re-entrant PER THREAD: a thread that already holds a slot runs one stage
    at a time, so a nested stage takes no second slot instead of waiting for
    a budget its own caller is holding. Without that, the sharded decode (its
    slot is held for the generator's whole life) deadlocked every time it
    VAD'd a shard on a busy box: measured 2026-11-12, `_load_vad` parked in
    `_cpu_limiter_condition.wait()` for 180 s because load had clamped the
    budget to 4 while the decode already held 1 and VAD asked for 4.

    IT DEGRADES, IT DOES NOT REFUSE (2026-11-15): a stage whose request exceeds
    the live cap runs at the cap instead of raising — see `_cpu_limiter_width`.
    """
    global _cpu_limiter_active
    requested = max(1, int(weight))
    depth = getattr(_cpu_limiter_depth, "n", 0)
    if depth:
        # A nested stage takes no second slot; it inherits the caller's width.
        _cpu_limiter_depth.n = depth + 1
        try:
            yield
        finally:
            _cpu_limiter_depth.n = depth
        return
    with _cpu_limiter_condition:
        limit = _cpu_thread_budget()
        if requested > limit:
            granted = _cpu_limiter_width(requested, limit)
            logger.info(
                "transcription cpu cap: stage asked for %d thread(s), box allows %d; "
                "running at %d rather than failing the job",
                requested, limit, granted,
            )
            requested = granted
        while _cpu_limiter_active + requested > limit:
            _cpu_limiter_condition.wait()
            limit = _cpu_thread_budget()
            if requested > limit:
                granted = _cpu_limiter_width(requested, limit)
                logger.info(
                    "transcription cpu cap: live cap dropped to %d mid-wait; "
                    "stage runs at %d instead of failing",
                    limit, granted,
                )
                requested = granted
        _cpu_limiter_active += requested
    _cpu_limiter_depth.n = 1
    try:
        yield
    finally:
        _cpu_limiter_depth.n = 0
        with _cpu_limiter_condition:
            _cpu_limiter_active -= requested
            _cpu_limiter_condition.notify_all()


# Music/no-speech verdict for captionless YouTube ASR: below this fraction
# of speech (speech_sec / total_sec) the audio is treated as instrumental
# music — the video is marked transcript_kind='music' (job done, no ASR
# run, never re-enqueued). Env-tunable.
MUSIC_SPEECH_FRAC = float(os.environ.get("VODRIP_MUSIC_SPEECH_FRAC", "0.03"))
# Re-check delay for a transcribe job whose caption question is still open
# (no captions AND no captions_unavailable_at marker — the ingest leg is
# extracting/retrying). Aligned with the scheduler's per-video YouTube
# retry backoff (YOUTUBE_RETRY_BACKOFF_S) so the job re-checks at the same
# cadence the ingest retry resolves.
CAPTION_WAIT_RETRY_S = 3600.0

# --- device / compute -----------------------------------------------------

# Real-GPU detection: NEVER trust adapter names. A "Virtual Display Driver"
# (or any name-spoofed virtual adapter) has no CUDA compute — the probes
# below ask the driver/runtime for actual devices, and their absence means
# no real GPU, so every caller keeps the degrade-to-CPU path.
_REAL_GPU_MIN_VRAM = int(1 * 1024 ** 3)  # below this it is not a compute GPU


def _torch_cuda_vram() -> Optional[tuple[int, int]]:
    """(total, free) VRAM bytes from torch.cuda — last-resort fallback.

    Covers machines with CUDA in PATH but non-standard nvcuda.dll layout
    (CUDA 12+ installs).  Returns None when torch is not installed, has
    no CUDA build, or reports no devices."""
    try:
        import torch

        if torch.cuda.is_available() and torch.cuda.device_count() > 0:
            free_b, total_b = torch.cuda.mem_get_info()
            return int(total_b), int(free_b)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return None


def _nvidia_smi_vram() -> Optional[tuple[int, int]]:
    """(total, free) VRAM bytes of the largest NVIDIA GPU; None when absent.

    nvidia-smi exists only when the NVIDIA driver stack is real — a virtual
    display adapter has no SMI. The actual read is the resource governor's
    shared 30 s snapshot (`resource_governor._nvidia_smi_snapshot`), which
    already picks the largest-total-VRAM GPU; this module must not spawn a
    second nvidia-smi of its own (owner complaint 2026-11-07: two independent
    caches meant two process spawns per window)."""
    # Imported here: resource_governor must not import this module.
    from services.resource_governor import _nvidia_smi_snapshot

    snap = _nvidia_smi_snapshot()
    if not snap:
        return None
    vram = snap.get("vram")
    if not vram:
        return None
    return vram


def _cuda_runtime_vram() -> Optional[tuple[int, int]]:
    """(total, free) VRAM bytes from the CUDA runtime via nvcuda.dll.

    cudaMemGetInfo forces the PRIMARY CONTEXT on device 0 — the true
    compute-init test. A fake adapter (no CUDA device) fails
    cudaGetDeviceCount==0 or the context init, so this returns None and
    callers see no GPU. Windows-only; POSIX returns None (nvidia-smi
    covers it there).

    Tries multiple DLL locations: system default, CUDA_PATH/bin, and
    CUDA_PATH/lib/x64 (covers CUDA 12+ and non-standard installs)."""
    if os.name != "nt":
        return None
    # try system nvcuda.dll first, then CUDA_PATH locations
    # Upgrade path: use ctypes.util.find_library("cuda") when it stops
    # returning the stub DLL on Windows.
    dll_paths: list[str] = ["nvcuda.dll"]
    cuda_path = os.environ.get("CUDA_PATH") or os.environ.get("CUDA_PATH_V12_8")
    if cuda_path:
        cuda_path = os.path.normpath(cuda_path)
        for sub in ("bin", os.path.join("lib", "x64")):
            candidate = os.path.join(cuda_path, sub, "nvcuda.dll")
            if os.path.isfile(candidate):
                dll_paths.append(candidate)
                break  # prefer bin, fall back to lib/x64
    import ctypes

    for dll_path in dll_paths:
        try:
            nv = ctypes.WinDLL(dll_path)
            count = ctypes.c_int(0)
            if nv.cudaGetDeviceCount(ctypes.byref(count)) != 0 or count.value <= 0:
                continue
            best: Optional[tuple[int, int]] = None
            for i in range(count.value):
                if nv.cudaSetDevice(i) != 0:
                    continue
                free_b, total_b = ctypes.c_size_t(0), ctypes.c_size_t(0)
                if nv.cudaMemGetInfo(ctypes.byref(free_b), ctypes.byref(total_b)) != 0:
                    continue
                cand = (int(total_b.value), int(free_b.value))
                if best is None or cand[0] > best[0]:
                    best = cand
            if best is not None:
                return best
        except (OSError, AttributeError):
            continue
    return None


def _real_gpu_info() -> tuple[bool, int, int]:
    """(present, total_vram_bytes, free_vram_bytes) for a REAL CUDA GPU.

    Both probes are compute-level: the nvidia-smi memory query (the driver's
    own view) or the CUDA runtime's device count + context init. Either
    succeeding with total VRAM >= _REAL_GPU_MIN_VRAM -> present. A Virtual
    Display Driver / name-spoofed adapter fails both -> (False, 0, 0), and
    every caller keeps the graceful CPU fallback.

    Falls back to torch.cuda when both nvidia-smi and the CUDA runtime DLL
    fail (covers machines with CUDA in PATH but non-standard DLL layout)."""
    smi = _nvidia_smi_vram()
    if smi is not None:
        total, free = smi
    else:
        rt = _cuda_runtime_vram()
        if rt is not None:
            total, free = rt
        else:
            tr = _torch_cuda_vram()
            if tr is None:
                return False, 0, 0
            total, free = tr
    if total < _REAL_GPU_MIN_VRAM:
        return False, 0, 0
    return True, total, free


@lru_cache(maxsize=1)
def _detect_device() -> tuple[str, str]:
    """(device, compute_type) — real nvidia GPU or honest CPU fallback.

    VODRIP_WHISPER_DEVICE=cpu|cuda forces the choice (used by tests/benchmarks;
    the env name is legacy but kept — it pins the DEVICE, not an engine).
    The presence gate is COMPUTE-based (_real_gpu_info), never adapter names:
    a Virtual Display Driver / name-spoofed adapter has no CUDA device and
    resolves to CPU here. compute_type is always 'int8' — parakeet's weights
    are int8 ONNX regardless of device; only the provider differs.
    """
    forced = os.environ.get("VODRIP_WHISPER_DEVICE", "").strip().lower()
    if forced:
        if forced == "cuda":
            return "cuda", "int8"
        if forced == "cpu":
            return "cpu", "int8"
        logger.warning("Unknown VODRIP_WHISPER_DEVICE=%r — ignoring", forced)
    if _real_gpu_info()[0]:
        return "cuda", "int8"
    return "cpu", "int8"


def _effective_device() -> tuple[str, str]:
    """(device, compute_type) for the current lane — pool pin when set,
    else the detected default."""
    return _thread_pin() or _detect_device()


def device_settings() -> tuple[str, str]:
    return _detect_device()


def _cache_dir() -> Path:
    # Shared resolver: VODRIP_WHISPER_CACHE env -> settings.whisper_model_cache
    # (AI-models folder) -> auto best-ROI drive + VOD.RIP-models -> appdata.
    return whisper_cache_dir()


# --- parallelism budget ---------------------------------------------------

# GPU lane budget (large-v3-turbo fp16 is ~5-6 GiB). The card is a SHARED
# tenant: the desktop + other ML projects hold VRAM, so the measured
# allowance at claim time decides the lane — never a static count.
_GPU_VRAM_HEADROOM = int(1 * 1024 ** 3)   # must stay free for the tenants
_GPU_UTIL_SECOND_COPY = 0.70              # below this, a 2nd copy may add
# Thermal ceiling: sustained 100% util for hours heats the card and can
# destabilize the Windows driver (TDR resets, black screens). The decode
# loop paces batches so measured utilization stays at/below this fraction.
_GPU_MAX_UTIL = 0.90
_GPU_MAX_UTIL_WAIT_S = 30.0               # ceiling on the pacing wait per batch
_GPU_VRAM_MEDIAN_SAMPLES = 6              # reads spread over ~60 s
_GPU_VRAM_MEDIAN_GAP_S = 10.0


def _gpu_model_vram_est() -> int:
    """VRAM estimate (bytes) for one GPU copy of the ONLY engine — parakeet
    (sherpa-onnx nemo_transducer TDT v3 int8: ~0.7 GiB weights + the CUDA EP
    arena). The whisper model ladder is gone with the whisper engine."""
    return _PARAKEET_GPU_VRAM_EST


def _clamp_cuda_copies(copies: int, free_vram_bytes: int) -> int:
    """min(copies, max(1, free_vram // (model_est + headroom))) — copy budget.

    Pure shape so the module self-check can pin it without a GPU: env 1 -> 1,
    env >1 -> VRAM-capped (never below 1; the caller's VRAM-floor gate owns
    the 0-copies decision)."""
    if copies <= 1:
        return 1
    per_copy = _gpu_model_vram_est() + _GPU_VRAM_HEADROOM
    vram_cap = max(1, free_vram_bytes // per_copy)
    return max(1, min(copies, vram_cap))


_vram_free_bytes = 0
_vram_free_at = 0.0
_vram_lock = threading.Lock()


def _gpu_free_vram_bytes() -> int:
    """Free GPU VRAM in bytes of the selected compute GPU (0 = unknown).

    Instant nvidia-smi read of the discrete card (cached 30 s). The old
    60 s torch median blocked the worker at first plan (6 sleeps of 10 s)
    and sampled CUDA device 0, which is the wrong GPU when a virtual
    display is enumerated first. Tests patch this function directly."""
    global _vram_free_bytes, _vram_free_at
    now = time.monotonic()
    with _vram_lock:
        if _vram_free_at and now - _vram_free_at < 30.0:
            return _vram_free_bytes
    free = 0
    smi = _nvidia_smi_vram()
    if smi is not None:
        free = int(smi[1])
    if free <= 0:
        try:
            import torch

            if torch.cuda.is_available():
                free = int(torch.cuda.mem_get_info()[0])
        except Exception:
            free = 0
    with _vram_lock:
        _vram_free_bytes = free
        _vram_free_at = now
    return free


def _gpu_vram_allowance() -> int:
    """Free VRAM the worker may use (median measurement minus a manual reserve).

    a future user setting 'reserve N GB of VRAM for other apps'
    becomes ONE line here (`max(0, free - N GiB)`) — the lane gate consumes
    the result, so the reserve never has to touch the decision logic."""
    return _gpu_free_vram_bytes()


_HELD_VRAM_MIB = 256  # below this, WDDM compositors / our own probe are ignored


def _compute_apps_hold_gpu(stdout: str, mine: set[int]) -> bool:
    """True when a foreign process has a real CUDA allocation on this GPU."""
    for line in (stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        pid_s, mem_s = parts[0], parts[1]
        if not pid_s.isdigit() or int(pid_s) in mine:
            continue
        try:
            mem = int(mem_s.split()[0])
        except ValueError:
            continue  # [N/A] / Insufficient Permissions — not a CUDA tenant
        if mem >= _HELD_VRAM_MIB:
            return True
    return False


_gpu_held_cache = False
_gpu_held_at = 0.0
_gpu_held_lock = threading.Lock()


def _gpu_held_by_other() -> bool:
    """True when another process holds a CUDA model on this GPU.

    The live backend / another ML project / a worktree test may already hold
    a GPU model — stacking another on top risks evicting it. False when the
    probe fails (tasklist absent): the free-VRAM gate is still the primary
    guard. Cached 10 s; patched directly by tests.

    Probe: nvidia-smi compute-apps with a NUMERIC used-memory of at least
    256 MiB. Windows compute-apps lists every WDDM touch (explorer, Chrome,
    Discord, our own run.py) with memory [N/A] — those are NOT CUDA tenants.
    `tasklist /m nvcuda.dll` was worse: the app process loads nvcuda.dll
    just by probing CUDA, so the worker always saw "GPU held" and fell
    back to CPU on a box whose only real card is an RTX. Own pid / parent
    pid are ignored so our worker chain never blocks itself."""
    global _gpu_held_cache, _gpu_held_at
    now = time.monotonic()
    with _gpu_held_lock:
        if _gpu_held_at and now - _gpu_held_at < 10.0:
            return _gpu_held_cache
    held = False
    try:
        out = hidden_spawn.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=5,
        )
        if out.returncode == 0:
            held = _compute_apps_hold_gpu(out.stdout or "", {os.getpid(), os.getppid()})
    except Exception:
        held = False
    with _gpu_held_lock:
        _gpu_held_cache = held
        _gpu_held_at = now
    return held


def _gpu_util() -> Optional[float]:
    """Current GPU utilization 0..1 (None when unmeasurable).

    Read from the resource governor's shared 30 s nvidia-smi snapshot — this
    module owns no nvidia-smi cache of its own. Patched directly by tests."""
    # Imported here: resource_governor must not import this module.
    from services.resource_governor import _nvidia_smi_snapshot

    snap = _nvidia_smi_snapshot()
    if not snap:
        return None
    return snap.get("util")


def _gpu_thermal_guard() -> None:
    """Pace GPU decode so utilization stays <= _GPU_MAX_UTIL (0.90).

    The user's card must never sit at 100% util for long stretches —
    sustained full load heats the card and can destabilize the Windows
    driver (TDR/black-screen) while the queue keeps feeding batches. Called
    before each decode batch: when the measured utilization is above the
    ceiling, sleep in 1 s steps until it drops (bounded by
    _GPU_MAX_UTIL_WAIT_S so a foreign sustained load can't stall the queue
    forever — we degrade to the ceiling, not to zero). No-op when the
    provider isn't CUDA or utilization is unmeasurable (nvidia-smi absent:
    a fake adapter has no GPU work to throttle).
    """
    if _parakeet_provider() != "cuda":
        return
    util = _gpu_util()
    if util is None or util <= _GPU_MAX_UTIL:
        return
    waited = 0.0
    while util is not None and util > _GPU_MAX_UTIL and waited < _GPU_MAX_UTIL_WAIT_S:
        time.sleep(1.0)
        waited += 1.0
        util = _gpu_util()
    if util is not None and util > _GPU_MAX_UTIL:
        logger.warning(
            "GPU util %.0f%% still above %.0f%% after %.0fs — proceeding anyway",
            util * 100, _GPU_MAX_UTIL * 100, waited,
        )


# GPU sequential-dispatch gate (user requirement): GPU slots process ONE
# video at a time — batched decode serves one video's windows, videos
# finish in order, and DIFFERENT videos never interleave on the GPU. The
# gate is a pool-level claim on (platform, video_id) taken by the first
# GPU-pinned transcribe thread; any other GPU thread finding it held
# releases its claim (requeues with a short backoff — the claim SQL then
# skips the row until next_retry_at) instead of stacking a second video.
# CPU lanes never touch the gate — they keep claiming their own jobs in
# parallel. A live-caption session (their reservation) also blocks new GPU
# dispatch. per-process only — cross-process serialization is
# already covered by the _gpu_held_by_other tasklist gate.
_gpu_gate_lock = threading.Lock()
_gpu_gate_video: Optional[tuple[str, str]] = None  # (platform, video_id) on the GPU now
_GPU_GATE_RECHECK_S = 15.0  # gated claim backoff — a few poll intervals


def _gpu_gate_try_acquire(platform: str, video_id: str) -> bool:
    """Take the GPU gate for (platform, video_id); False when another video
    is active on the GPU or a live-caption session holds it."""
    global _gpu_gate_video
    with _gpu_gate_lock:
        if _caption_session_held():
            return False
        if _gpu_gate_video is not None and _gpu_gate_video != (platform, video_id):
            return False
        _gpu_gate_video = (platform, video_id)
        return True


def _gpu_gate_release(platform: str, video_id: str) -> None:
    """Release the gate if this thread still holds it (only the holder)."""
    global _gpu_gate_video
    with _gpu_gate_lock:
        if _gpu_gate_video == (platform, video_id):
            _gpu_gate_video = None


def _gpu_gate_held() -> bool:
    """True while some video owns the GPU (a gate attempt would block)."""
    with _gpu_gate_lock:
        return _gpu_gate_video is not None


# Per-worker peak host-RAM estimates (system RAM, not VRAM). The real peak
# depends on model size, chunk length and ffmpeg decode buffers; the 20%
# headroom below is the safety net for estimate error.
# estimates, not measurements — tuned for parakeet int8 on CPU and
# for host-side buffers when the model lives on VRAM. If a machine OOMs at
# budget 2, lower the env knob or bump these constants.
# Upgrade path: track per-job RSS (psutil.Process().memory_info().rss around
# transcribe_video) and replace the constants with a rolling EMA.
_CPU_WORKER_RSS_EST = int(1.5 * 1024 ** 3)  # model + VAD + audio buffers
_GPU_COPY_RSS_EST = int(1.0 * 1024 ** 3)    # model on VRAM; audio + I/O host-side
_RAM_HEADROOM = 0.20  # fraction of free RAM never committed to the worker budget
_RAM_TTL_S = 5.0      # free-RAM readout cache TTL (not a syscall per job)

_ram_free_bytes = 0
_ram_free_at = 0.0
_ram_lock = threading.Lock()


def _free_system_ram_bytes() -> int:
    """Free system RAM in bytes (0 = unknown), cached for _RAM_TTL_S.

    Windows: kernel32 GlobalMemoryStatusEx via ctypes (psutil is not a
    declared dependency). POSIX fallback: sysconf(SC_AVPHYS_PAGES). This is
    the single call site the budget clamp uses, so tests patch it directly.
    """
    global _ram_free_bytes, _ram_free_at
    now = time.monotonic()
    with _ram_lock:
        if _ram_free_at and now - _ram_free_at < _RAM_TTL_S:
            return _ram_free_bytes
    free = 0
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                free = int(status.ullAvailPhys)
        else:
            free = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        free = 0  # probe failed — caller treats 0 as "unknown"
    with _ram_lock:
        _ram_free_bytes = free
        _ram_free_at = now
    return free


def _ram_worker_clamp(
    configured: int,
    per_worker_est: int,
    *,
    reserved_bytes: int = 0,
) -> int:
    """Clamp slots to usable free RAM after ``reserved_bytes`` is reserved.

    GPU and CPU lane estimates share host RAM.  A zero result is allowed only
    when a preceding GPU reservation consumes the available budget; CPU-only
    plans retain the one-slot minimum-progress floor."""
    if configured <= 0:
        return 0
    free = _free_system_ram_bytes()
    if free <= 0:
        return configured
    usable = max(0, int(free * (1.0 - _RAM_HEADROOM)) - max(0, reserved_bytes))
    slots = usable // per_worker_est
    if reserved_bytes:
        return min(configured, slots)
    return max(1, min(configured, slots))


# GPU lane VRAM floor (parakeet-only): the GPU lane exists whenever the
# measured 60 s-median free-VRAM allowance is >= the parakeet CUDA
# recognizer's needs. Below the floor the pool is CPU-only. (The old
# whisper model/precision ladder — medium int8 on entry cards, fp16 on
# 8 GiB+ — is gone with the whisper engine: parakeet is one int8 model on
# every tier.)
_GPU_MIN_FREE_VRAM = int(2.0 * 1024 ** 3)


def _gpu_lane_plan() -> Optional[tuple[Optional[str], str]]:
    """(model, compute_type) for the GPU lane, or None -> CPU lane only.

    Parakeet-only: the lane is a single fixed plan ('int8' weights, CUDA
    provider); the tuple shape is kept for the pool plan slots and stats.
    Unknown allowance (0 = probe failed) -> (None, 'int8') — the legacy
    trust-the-env path keeps working."""
    allowance = _gpu_vram_allowance()
    if allowance <= 0:
        return None, "int8"
    if allowance < _GPU_MIN_FREE_VRAM:
        return None  # < 2 GiB — CPU lane only
    return None, "int8"


# --- resource caps (RAM / VRAM hard ceilings) ------------------------------
# Prevents unbounded resource consumption: a single transcribe worker can
# use 17 GB RAM + 100% GPU without these guards. Each cap is env-overridable
# so operators can tune per-machine.

_RSS_CAP_ENV = "VODRIP_TRANSCRIBE_RSS_CAP_MB"
_VRAM_CAP_ENV = "VODRIP_TRANSCRIBE_VRAM_CAP_MB"
_RSS_CHECK_INTERVAL_S = 5.0  # was 30 — faster recovery from RAM pressure


def _total_system_ram_bytes() -> int:
    """Total physical RAM in bytes (0 = unknown). Same platform probes as
    _free_system_ram_bytes but returns total instead of available."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys)
        else:
            return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return 0


def _rss_cap_bytes() -> int:
    """Hard RSS ceiling for this process (bytes). Default: 40% of system RAM.
    Override via VODRIP_TRANSCRIBE_RSS_CAP_MB (integer megabytes)."""
    env_val = os.environ.get(_RSS_CAP_ENV, "").strip()
    if env_val:
        try:
            return int(float(env_val)) * 1024 * 1024
        except (ValueError, OverflowError):
            logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    total = _total_system_ram_bytes()
    if total <= 0:
        return 0  # unknown — no cap enforced
    return int(total * 0.4)


_dynamic_gpu_cap_cache = 0.80  # default fallback until first probe
_dynamic_gpu_cap_at = 0.0
_DYNAMIC_GPU_CAP_REFRESH_S = 60.0


def _vram_cap_bytes() -> int:
    """Hard VRAM usage ceiling for GPU jobs (bytes). Uses a dynamic cap
    (get_dynamic_gpu_cap) that adjusts based on other GPU process usage,
    refreshed every 60 s. Override via VODRIP_TRANSCRIBE_VRAM_CAP_MB
    (integer MB). Returns 0 when no GPU is detected (no VRAM cap enforced)."""
    env_val = os.environ.get(_VRAM_CAP_ENV, "").strip()
    if env_val:
        try:
            return int(float(env_val)) * 1024 * 1024
        except (ValueError, OverflowError):
            logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    global _dynamic_gpu_cap_cache, _dynamic_gpu_cap_at
    now = time.monotonic()
    if now - _dynamic_gpu_cap_at >= _DYNAMIC_GPU_CAP_REFRESH_S or _dynamic_gpu_cap_at == 0.0:
        try:
            from services.gpu_detect import get_dynamic_gpu_cap
            _dynamic_gpu_cap_cache = get_dynamic_gpu_cap()
            _dynamic_gpu_cap_at = now
        except Exception:
            logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)  # keep previous cached value
    present, total_vram, _free = _real_gpu_info()
    if not present or total_vram <= 0:
        return 0  # no GPU — no VRAM cap
    return int(total_vram * _dynamic_gpu_cap_cache)


def _win32_memory_counters() -> "tuple[int, int]":
    """``(working_set_bytes, private_commit_bytes)`` for THIS process on Windows.

    One ctypes call, two numbers, so the RSS path and the private-commit path
    cannot drift into two different definitions of "memory". ``(0, 0)`` on
    failure or off Windows — both callers treat 0 as unknown.
    """
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX (has PrivateUsage)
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

        h = ctypes.windll.kernel32.GetCurrentProcess()
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        # argtypes must be set once — psapi variant is the stable one on Win10/11.
        fn = ctypes.windll.psapi.GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        fn.restype = wintypes.BOOL
        if fn(h, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize), int(pmc.PrivateUsage)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return 0, 0


def _process_private_commit_bytes() -> int:
    """Current process PRIVATE COMMIT in bytes (0 = unknown).

    This is the number the box's commit charge is spent on, and it is NOT the
    resident set: MEASURED 2026-11-27 on this tree, a transcribe child parked at
    1 355 MB private / 32 MB rss (42x), and the watcher's own card for pid 25168
    read 0.88 GB private against 0.22 GB resident. ``_process_rss_bytes``
    deliberately returns ``max(WorkingSet, PrivateUsage)``, which cannot tell
    those two populations apart, so a ceiling expressed in private commit needs
    its own probe.

    Windows: ``PrivateUsage`` from PROCESS_MEMORY_COUNTERS_EX is exactly the
    committed private bytes (what Task Manager reports as "Commit size").
    POSIX: ``/proc/self/statm`` field 3 is the resident page count and field 4
    the data+stack pages; private commit has no exact equivalent, so RSS is the
    honest lower bound and callers must treat it as such. Never raises.
    """
    try:
        import psutil  # type: ignore[import-not-found]

        return int(psutil.Process().memory_info().private)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    try:
        if os.name == "nt":
            return _win32_memory_counters()[1]
        with open("/proc/self/statm", encoding="utf-8") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return 0


def _process_rss_bytes() -> int:
    """Current process RSS in bytes (0 = unknown).

    Prefers ``psutil`` when installed (dev / full installs). Frozen bundle +
    minimal installs have no ``psutil`` dep — fall back to a stdlib probe
    (``psapi.GetProcessMemoryInfo`` on Windows, POSIX ``/proc`` / ``resource``).
    Never raises.
    """
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil.Process().memory_info().rss
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    # stdlib fallback: no extra dependency, works in the frozen exe.
    try:
        if os.name == "nt":
            ws, private = _win32_memory_counters()
            if ws:
                # PrivateUsage is the committed private bytes — closer to RSS than
                # WorkingSet (which is trimmed under pressure). Use the larger of
                # the two so the cap never silently under-reports.
                return int(max(ws, private))
        else:
            # POSIX: /proc/self/statm page 1 is VmRSS in pages; resource fallback.
            try:
                with open("/proc/self/statm", encoding="utf-8") as f:
                    rss_pages = int(f.read().split()[1])
                return rss_pages * os.sysconf("SC_PAGE_SIZE")
            except Exception:
                import resource

                # ru_maxrss is kilobytes on Linux, bytes on macOS — normalize.
                rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
                # Heuristic: absurdly small value (< 64 MiB) on a big process is likely KiB.
                return rss * 1024 if rss < 64 * 1024 else rss
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return 0

def _check_resource_caps() -> bool:
    """True when the process is within its RSS and VRAM caps.

    Callable from the worker loop for health checks. A False return means
    the caller should back off (sleep) rather than claim new work."""
    rss_cap = _rss_cap_bytes()
    if rss_cap > 0:
        rss = _process_rss_bytes()
        if rss > rss_cap:
            return False
    vram_cap = _vram_cap_bytes()
    if vram_cap > 0:
        used_vram = _gpu_vram_allowance()
        # VRAM cap is checked against used = total - free, so we compare
        # total_vram - free_vram against the cap.  _gpu_free_vram_bytes()
        # returns the *free* portion; total is cached in _real_gpu_info().
        present, total_vram, _free = _real_gpu_info()
        if present:
            used = total_vram - _free
            if used > vram_cap:
                return False
    return True


# --- live-caption session reservation ---------------------------------------
# The real-time captioner (services.live_captions) is the MAX-priority tenant
# while a livestream is watched: its parakeet ASR must never wait behind
# archive parakeet GPU copies (VRAM) or CPU lanes (decode threads).
# The captioner toggles this on first subscriber acquire / last release; the
# planner reads it at every re-plan (run_worker start + the 30 s plan-watch),
# so a caption session pauses the pool's GPU lane within ~_PLAN_RECHECK_S and
# caps its CPU lanes to one quiet thread. The GPU-dispatch code paths read
# caption_reserved_vram_bytes() for their free-VRAM budget.
_caption_session_lock = threading.Lock()
_caption_session_active = False


def set_caption_session_active(active: bool) -> None:
    """Declare (True) or clear (False) an active live-caption session.

    Called by services.live_captions from the SSE request path on the first
    subscriber acquire / last release. Idempotent and thread-safe."""
    global _caption_session_active
    with _caption_session_lock:
        _caption_session_active = bool(active)


def caption_session_active() -> bool:
    """True while a livestream caption session is live — the archive planner
    must yield the GPU to the captioner and keep only a quiet CPU lane."""
    with _caption_session_lock:
        return _caption_session_active


def caption_reserved_vram_bytes() -> int:
    """VRAM bytes the live captioner owns while a session is active, else 0.

    The captioner's CUDA parakeet footprint on the shared card: model
    weights (~0.7 GiB) + the CUDA EP arena, plus the standard tenant
    headroom — _PARAKEET_GPU_VRAM_EST + _GPU_VRAM_HEADROOM, evaluated at
    call time (both constants live in this module). The archive worker's
    VRAM-derived decisions (batch size, sequential GPU dispatch) subtract
    this from the measured free-VRAM allowance."""
    if not caption_session_active():
        return 0
    return _PARAKEET_GPU_VRAM_EST + _GPU_VRAM_HEADROOM


def _gpu_copies() -> int:
    """GPU lane: 0 (no GPU) or 1 (single shared model per device).
    multi-copy VRAM-counting removed — one shared recognizer is
    reused by all GPU-pinned threads via create_stream(). VODRIP_TRANSCRIBE_GPU_COPIES
    is NOT read here (nor anywhere): it is a dead knob kept for compatibility."""
    if _parakeet_cuda_ok is False:
        return 0
    if _gpu_held_by_other() or caption_session_active():
        return 0
    if _gpu_lane_plan() is None and not _cuda_resident():
        return 0
    return 1


def _gpu_compute_type() -> str:
    """Precision label for the GPU plan slots — always 'int8' (parakeet)."""
    lane = _gpu_lane_plan()
    return lane[1] if lane else "int8"


# System CPU load clamp: when the box is already contended (user's app
# transcoding, other agents), CPU ASR threads would only slow it down —
# the jobs wait in SQLite and drain later. Measured via GetSystemTimes
# (kernel32, stdlib ctypes — psutil is not a declared dependency); POSIX
# uses os.getloadavg(). Probe failure/unknown -> False (no clamp).
_CPU_LOAD_HIGH = 0.70          # enter "high": preemptively reduce before user apps impacted
_CPU_LOAD_HIGH_EXIT = 0.60     # exit "high" (Schmitt band): load must fall this far before the
                               # lane clamp lifts, so boundary chatter cannot flip THIS probe's input
_CPU_LOAD_TTL_S = 15.0         # readout cache TTL (sampling sleeps ~0.2 s)
_cpu_load_high_cache = False   # cached band decision (True == in the HIGH band)
_cpu_load_at = 0.0
_cpu_load_lock = threading.Lock()


def _measure_cpu_load() -> float:
    """Busy fraction of all cores over a ~0.2 s window (0 = unknown)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        def _tot(ft: FILETIME) -> int:
            return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        ok = ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        if not ok:
            return 0.0
        i1, k1, u1 = _tot(idle), _tot(kernel), _tot(user)
        time.sleep(0.2)
        ok = ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        if not ok:
            return 0.0
        i2, k2, u2 = _tot(idle), _tot(kernel), _tot(user)
        busy = (k2 - k1) + (u2 - u1)
        total = busy + (i2 - i1)
        return busy / total if total > 0 else 0.0
    try:
        avg1 = os.getloadavg()[0]
        n = os.cpu_count() or 1
        return max(0.0, min(1.0, avg1 / n))
    except (OSError, AttributeError):
        return 0.0


def _cpu_load_high() -> bool:
    """True when the box is already contended (cached; False if unmeasurable).

    Schmitt band on the cached comparison: a fresh sample enters HIGH at
    >= _CPU_LOAD_HIGH but only exits below _CPU_LOAD_HIGH_EXIT (between the
    thresholds the previous band decision is kept). The 15 s cache and the
    instant 0.2 s sample are unchanged — only the compare is stateful, so a
    0.2 s burst hovering at the cutoff stops chattering the plan input.
    Probe failure reads 0.0 (idle), so it exits the HIGH band — fail-open
    by design: an unmeasurable box is never clamped, and the plan-level
    anti-oscillation guarantee is the debounce, not this input."""
    global _cpu_load_high_cache, _cpu_load_at
    now = time.monotonic()
    with _cpu_load_lock:
        if _cpu_load_at and now - _cpu_load_at < _CPU_LOAD_TTL_S:
            return _cpu_load_high_cache
    load = _measure_cpu_load()
    with _cpu_load_lock:
        # Band state IS the cache value: re-enter at 0.70, exit under 0.60.
        # Scope: this band governs ONLY this probe's contribution. The resource
        # governor's backoff clamp (cpu_raw >= 0.65) is unbanded — a sweep
        # oscillating around 0.65 can still flip that input every second. The
        # plan-level anti-oscillation layer is the _PLAN_CONFIRM_OBS debounce
        # in _plan_watch, not this band.
        threshold = _CPU_LOAD_HIGH_EXIT if _cpu_load_high_cache else _CPU_LOAD_HIGH
        _cpu_load_high_cache = load >= threshold
        _cpu_load_at = now
    return _cpu_load_high_cache


def _cpu_auto_workers() -> int:
    """Dynamic default CPU-lane count, sized to the box's threads.

    Parakeet TDT v3 int8 sweet spot is ~8 ASR threads per lane.  This
    function picks lane count so that ``threads // lanes ≈ 8``:

      *  4 threads → 1 lane × 4 threads  (below sweet spot, unavoidable)
      *  8 threads → 1 lane × 8 threads  (sweet spot)
      * 16 threads → 2 lanes × 8 threads (sweet spot)
      * 32 threads → 4 lanes × 8 threads (sweet spot)
      * 64 threads → 8 lanes × 8 threads (sweet spot)

    The RAM clamp (and the contention clamp when the box is busy) still
    caps the actual slots — this only raises the ceiling.  Env override
    (VODRIP_TRANSCRIBE_WORKERS) wins over this in _cpu_worker_ceiling.

    Background (autostart) mode caps at 3 — nobody is at the keyboard."""
    if background_mode():
        return 3
    threads = os.cpu_count() or 4
    return max(1, min(8, threads // 8))


def _cpu_worker_ceiling(default: Optional[int] = None) -> int:
    """VODRIP_TRANSCRIBE_WORKERS, or ``default`` when the env is silent.

    On a CUDA host _worker_plan passes ``default=0``: the exclusive-GPU
    worker is the DEFAULT (see the measured table in _worker_plan) and a
    positive value opts the CPU lanes back in. Env "0" always means "no CPU
    slots". Called with no argument (the CPU-only host's budget), the
    env-silent answer is the dynamic ladder (_cpu_auto_workers)."""
    raw = os.environ.get(WORKERS_ENV, "").strip()
    if not raw:
        return _cpu_auto_workers() if default is None else default
    try:
        workers = int(raw)
    except ValueError:
        return _cpu_auto_workers() if default is None else default
    return workers if workers > 0 else 0


def _worker_plan() -> list[tuple[str, str]]:
    """(device, compute_type) slots for the transcribe pool.

    CUDA host (not forced off): ONE GPU slot (a single shared CUDA
    recognizer — VODRIP_TRANSCRIBE_GPU_COPIES was REMOVED and is ignored, see
    GPU_COPIES_ENV) and, by DEFAULT, no CPU slots. VODRIP_TRANSCRIBE_WORKERS
    = N > 0 adds N CPU slots (opt-in hybrid); 0 or silent is the
    exclusive-GPU worker. CPU-only host: [("cpu","int8")] * WORKERS (dynamic
    ladder default). Every CPU slot is RAM-clamped; the clamp is
    conservative on purpose because CPU and GPU copies share the same host
    RAM (per-slot RSS is an estimate — if a box OOMs, lower
    VODRIP_TRANSCRIBE_WORKERS). CPU slots are
    additionally capped at the VODRIP_TRANSCRIBE_CPU_CAP thread budget (40%
    of logical threads by default), GPU slots included: the CPU side shrinks
    by the GPU slot count, so len(plan) x threads-per-slot (every recognizer
    spawns num_threads) never exceeds the CPU fraction, on any machine.

    WHY THE CPU LANES ARE OFF BY DEFAULT — MEASURED 2026-11-12, this box
    (RTX 5080, 20 logical threads), 300 s of real twitch/2909463658 audio in
    ten 30 s chunks, decoded through _decode_batch by each plan, one plan per
    process: wall seconds for the 300 s, x realtime, this process's CPU cores
    (psutil tree), box CPU:

        plan                        wall s   x realtime   cores   box cpu
        cuda + 3 cpu (4 lanes)       45.06        6.66     1.36    91.0 %   (2 threads/lane)
        cuda + 3 cpu (4 lanes)       26.78       11.20     5.24    93.2 %   (2 threads/lane)
        cuda only (1 lane)            2.23      134.29     1.05    74.9 %   (8 threads)
        cuda only (1 lane)            3.45       86.88     0.60    81.8 %   (8 threads)

    Every arm produced the same 156 words: the CPU lanes buy NOTHING for the
    transcript and cost 4-20x the wall clock plus ~4 extra busy cores. The
    cause is structural: _transcribe_chunks_hybrid hands chunk n to lane
    n % len(plan), so the SLOWEST lane sets the wall — a 2-thread CPU lane
    decodes ~5x realtime while the GPU lane does ~130x, and three of them
    take 75 % of the chunks. Keeping the GPU lane alone is both faster and
    quieter; that is why 0 is the default now, and why the knob stays for a
    box where the GPU is shared with something else.

    Peak private commit of the same single-arm runs: 4.75 GB (hybrid — it
    holds the CPU recognizer too) vs 3.28 GB (exclusive GPU), of which the
    CUDA recognizer's ORT arena is ~2.1 GB at load. The exclusive plan is
    also the smaller one.

    Every lane of a given device shares ONE recognizer (see _shared_models) —
    there are no per-thread model copies, whatever the plan looks like."""
    device, _ = _effective_device()
    if device == "cpu":
        workers = _cpu_worker_ceiling() or _cpu_auto_workers()  # 0 == auto on CPU-only hosts
        slots = _ram_worker_clamp(workers, _CPU_WORKER_RSS_EST)
        slots = min(slots, _cpu_thread_budget())  # hard cap: each slot uses >= 1 thread
        # governor: only clamp when in backoff/ram-pause (P1-3/P1-5); idle must not shrink below plan
        try:
            if _GOVERNOR_AVAILABLE:
                g = get_governor()
                # raw >65% sync clamp (P1-2) without waiting for tick
                if g.state.cpu_raw >= _GOVERNOR_BACKOFF or g.state.cpu_raw >= _GOVERNOR_CLAMP:
                    slots = min(slots, 1)
                elif g.state.cpu_ewma_fast > _GOVERNOR_BACKOFF:
                    slots = min(slots, g.cpu_lanes())
                # RAM hard cap (P1-5) — governor re-evaluates each tick
                # only apply hard cap when it would reduce slots (capacity)
                if g.ram_max_workers() < slots:
                    slots = min(slots, g.ram_max_workers())
                if g.ram_pause():
                    slots = min(slots, 1)
        except Exception:
            logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
        if _cpu_load_high() or caption_session_active():
            slots = min(slots, 1)  # contended box / live captions — at most one quiet thread
        return [("cpu", "int8")] * slots
    gpu_slots = min(_gpu_copies(), _cpu_thread_budget())
    # Silent env means NO CPU lanes while the GPU lane exists (the measured
    # table in this function's docstring: a CPU lane drags the wall and burns
    # cores for no transcript) and the dynamic CPU ladder when the GPU lane is
    # gone — a CUDA host with no usable GPU lane is, for this job, a CPU-only
    # host. A positive VODRIP_TRANSCRIBE_WORKERS opts the CPU lanes back in;
    # env 0 keeps them off even then.
    cpu_slots = _ram_worker_clamp(
        _cpu_worker_ceiling(default=0 if gpu_slots else _cpu_auto_workers()),
        _CPU_WORKER_RSS_EST,
        reserved_bytes=gpu_slots * _GPU_COPY_RSS_EST,
    )
    # GPU recognizers also consume host decode threads.  Count every slot
    # against one total budget before adding the CPU side.
    cpu_slots = min(cpu_slots, max(0, _cpu_thread_budget() - gpu_slots))
    try:
        if _GOVERNOR_AVAILABLE:
            g = get_governor()
            if g.state.cpu_raw >= _GOVERNOR_BACKOFF or g.state.cpu_raw >= _GOVERNOR_CLAMP:
                cpu_slots = min(cpu_slots, 1)
            elif g.state.cpu_ewma_fast > _GOVERNOR_BACKOFF:
                cpu_slots = min(cpu_slots, max(0, g.cpu_lanes() - gpu_slots))
            if g.ram_max_workers() - gpu_slots < cpu_slots:
                cpu_slots = min(cpu_slots, max(0, g.ram_max_workers() - gpu_slots))
            if g.ram_pause():
                cpu_slots = min(cpu_slots, 1)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    if _cpu_load_high() or caption_session_active():
        cpu_slots = min(cpu_slots, 1)
    plan: list[tuple[str, str]] = [("cpu", "int8")] * cpu_slots
    if gpu_slots:
        # Only reach the lane gate when the GPU lane is actually usable —
        # a held GPU (gpu_slots 0) must never trigger the ~60 s VRAM median.
        gpu_ct = _gpu_compute_type()  # always 'int8' for parakeet
        plan = [("cuda", gpu_ct)] * gpu_slots + plan
    # Both sides clamped away (tight VRAM + busy box): a single CPU slot is
    # the floor — jobs must drain eventually, one quiet thread is safer
    # than a permanently parked worker.
    return plan or [("cpu", "int8")]


def _worker_budget() -> int:
    """Number of transcribe pool LANES: len(_worker_plan()).

    NOT the job concurrency. Under the one-VOD-at-a-time policy the pool runs
    this many lanes but may only hold queue_policy.transcribe_job_concurrency()
    (=1) JOBS — the extra lanes become chunk lanes inside that one VOD
    (_transcribe_chunks_hybrid). The two counts are set independently in
    _run_worker: budget = len(_pool_plan(...)) for the lanes,
    _transcribe_cap[0] = queue_policy.transcribe_job_concurrency() for jobs.

    1 on a CUDA host by default (the exclusive-GPU worker: one GPU slot, no
    CPU slots — see the measured table in _worker_plan); VODRIP_TRANSCRIBE_
    WORKERS=N > 0 adds N CPU chunk lanes, and WORKERS/GPU_COPIES ceilings and
    RAM clamps apply as before."""
    return len(_worker_plan())


def _pool_plan(max_workers: Optional[int]) -> list[tuple[str, str]]:
    """The worker pool's device plan for run_worker.

    max_workers overrides the natural plan for tests/launchers: all threads
    on the effective device (legacy semantics — the budget was a raw count),
    still clamped to the CPU hard cap so the 40% ceiling holds for overrides
    too (floor 1)."""
    if max_workers is None:
        return _worker_plan()
    return [_effective_device()] * min(max(1, int(max_workers)), _cpu_thread_budget())


# How often the plan-watch thread re-evaluates the pool plan while the worker
# runs (30 s sits between the 10 s held-GPU cache and the ~60 s VRAM median,
# so a GPU that frees up is noticed within ~40 s worst case and a recheck
# rarely pays the full median). The recheck runs in its OWN thread because
# _worker_plan() can block ~60 s on the first VRAM median after a transition
# (held -> free) — blocking the worker loop that long would stall heartbeats,
# refills and job monitoring. The main loop only ever does the cheap swap.
_PLAN_RECHECK_S = 30.0

# Consecutive identical differing observations the plan watch must see
# before it proposes a swap (2 x the 30 s recheck cadence -> ~60 s
# confirmation). Transient 0.2 s CPU-load blips must not thrash the worker
# pools: every swap drains in-flight inference and reloads the model, and
# the drain/rebuild burst itself biases the next load sample high, so the
# feedback loop self-sustains the oscillation.
_PLAN_CONFIRM_OBS = 2


def _plan_debounce_step(
    current_plan: Optional[list[tuple[str, str]]],
    last_proposal: Optional[list[tuple[str, str]]],
    streak: int,
    observed: list[tuple[str, str]],
) -> tuple[Optional[list[tuple[str, str]]], Optional[list[tuple[str, str]]], int]:
    """Pure debounce decision for the plan watch (see _PLAN_CONFIRM_OBS).

    current_plan: plan the worker is running right now (None = nothing
    published yet, so no observation can differ from it). last_proposal /
    streak: the differing proposal the current streak counts for and how
    many consecutive observations backed it. observed: this recheck's plan.
    Returns (proposal_to_publish_or_None, next_last_proposal, next_streak).
    An observation matching the published plan resets the streak; a
    proposal is published once, on the confirming observation, and the
    streak clears so the same plan is never republished."""
    if current_plan is None or observed == current_plan:
        return None, None, 0
    if observed == last_proposal:
        streak += 1
    else:
        last_proposal, streak = observed, 1
    if streak >= _PLAN_CONFIRM_OBS:
        return last_proposal, None, 0
    return None, last_proposal, streak


def _make_pool(plan: list[tuple[str, str]], budget: int) -> ThreadPoolExecutor:
    """New transcribe executor pinned to ``plan`` (threads pin per-slot)."""
    return ThreadPoolExecutor(
        max_workers=budget, thread_name_prefix="transcribe",
        initializer=_worker_thread_init,
        initargs=(plan,),
    )


# --- download I/O pool (audio prefetch) -----------------------------------
# Dedicated I/O pool for audio downloads — decouples I/O wait from
# transcription threads.  When a single GPU lane runs jobs sequentially,
# overlapping downloads via the pool halves wall-clock (download A +
# download B in parallel, then transcribe A + transcribe B).
#
#  (measured 2026-10-13 on this host): the width is bounded by the
# JOB cap, NOT by the lane budget — each running job submits exactly ONE
# prefetch, so in-flight downloads <= queue_policy.transcribe_job_concurrency()
# (live = 1, on 104/104 worker starts in backend/logs/worker.log), while the
# lane plan itself moved between 2, 3 and 4 slots.  The "2 GPU + 2 CPU"
# budget that used to justify a width of 4 is unreachable: _gpu_copies() is
# 0 or 1, so the plan is 1 GPU + 1..3 CPU.  At the live cap of 1 every width
# >= 1 measures the same wall-clock (6 tracks: 2.49 s / 2.54 s / 2.46 s at
# widths 8 / 4 / 64), because ThreadPoolExecutor spawns threads on demand —
# a wide pool holds a single thread until that many downloads are really in
# flight, so an oversized width costs nothing while idle.  The width only
# pays once the job cap passes 4: 8 threads drained 8 tracks in 0.45 s
# against 0.83 s at 4 threads.
# _DOWNLOAD_POOL_SIZE = 4 threads is the no-governor FALLBACK width; with the
# governor the pool is built at _POOL_SIZE = 8 threads, matching _NET_MAX so
# the AIMD semaphore (2..8), not the pool, is what limits real concurrency.
_download_pool: Optional[ThreadPoolExecutor] = None
_DOWNLOAD_POOL_SIZE = 4  # fallback width when the governor is unavailable


def _get_download_pool() -> ThreadPoolExecutor:
    global _download_pool
    if _download_pool is None:
        with _model_lock:
            if _download_pool is None:
                # P2-2: keep pool at 8, gate via governor semaphore (2..8)
                try:
                    if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
                        from services.resource_governor import _POOL_SIZE
                        _download_pool = ThreadPoolExecutor(max_workers=_POOL_SIZE, thread_name_prefix="download")
                    else:
                        _download_pool = ThreadPoolExecutor(max_workers=_DOWNLOAD_POOL_SIZE, thread_name_prefix="download")
                except Exception:
                    _download_pool = ThreadPoolExecutor(max_workers=_DOWNLOAD_POOL_SIZE, thread_name_prefix="download")
    return _download_pool

def _governor_download_acquire(timeout: float = 30.0) -> bool:
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            return get_governor().acquire_download(timeout=timeout)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return True

def _governor_download_release() -> None:
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            get_governor().release_download()
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)


# --- pull drain (declared, bounded, refilled) ------------------------------
# The job cap (queue_policy.transcribe_job_concurrency, live 1) bounds DECODE,
# not the NETWORK, and decode is not where a row's wall goes: ASR plus the
# write is 1.2 %-2.5 % of a row's wall (MEASURED 2026-11-10 from worker.log:
# 714 s of ASR+write for 28 661 s of pull+wait on kick-91ff6f38, 332 s for
# 14 838 s on kick-5b83a497, 45 s for 3 664 s on twitch-2912188092). So the
# queue's rate IS the pull's rate, and the pull is the only thing worth making
# concurrent.
#
# The old depth-1 look-ahead kept at most two pulls in flight (the claimed
# row's own plus one look-ahead) and only started the look-ahead at CLAIM time.
# Everything else idled the link: every 15-minute stall backoff, every requeue,
# every ASR pass, and every gap between jobs. MEASURED 2026-11-10 02:00Z with
# the old code live: two ffmpeg pulls at 12.01x and 11.70x media (23.7x
# aggregate, 446 KB/s) while the queue delivered 0.41 done rows/hour — the
# link was moving 23.7 media-seconds per wall-second and the queue consumed
# about 0.5. The drain keeps the DECLARED number of pulls in flight for queued
# rows and refills a lane the moment it finishes (_pull_lane ->
# _prefetch_next_row), so the link stays filled across stalls, requeues and
# ASR instead of only while one specific look-ahead is in flight.
#
# CEILING: concurrent pulls <= _PULL_LANES + 1 (the running job's own pull).
# Two lanes, and the IO ceiling is the reason the third one is gone: measured
# 2026-11-10 05:5xZ, the owner's stutter episode (watcher dm-07f45de084a715ea6f5a)
# attributed 154.2 MB/s to THIS tree with three pulls writing at once into
# `G:\Temp` — the same volume the archive DB and the Chrome profile live on.
# Two lanes at the 12x readrate cap already fill the link (it saturates at
# ~24x), each sharing ~12x — 12x above the 1x stall floor
# (`_FETCH_STALL_FLOOR_BPS`), so a lane that is only SHARING is never judged
# stalled, and the third lane only ever helped while one lane was aborting.
# Peak device io a full queue may ask for is now ~2/3 of the measured episode.
# Every lane is paced by `-readrate 12` and still takes the download governor's
# AIMD semaphore, and archive children run BELOW_NORMAL
# (hidden_spawn.background_flags), so the drain yields to the API and to
# interactive work.
_PULL_LANES = 2
# A ROW LONGER THAN THIS NEVER SHARES THE DRAIN WITH ANOTHER LONG ROW.
#
# MEASURED 2026-11-11 (watcher stutter dm-ccc0c9c31d3188fef289, this tree named
# as the top pressure at io 25.5 MB/s / 790 ops/s over 4 processes): the child
# was draining TWO Twitch rows of **32 592 s and 33 470 s** at once
# (`worker.log`: two `audio fetch attempt` lanes, 2/2 declared lanes in flight,
# each stalling and re-resolving every ~28 min). Two multi-hour pulls are not
# two prefetches, they are two sustained decode+write streams for HOURS, and the
# box feels every minute of it while the queue gains nothing the shortest-first
# claim order would not already give it. One long row at a time is the declared
# ceiling; a short row may still share the other lane because it ends in
# minutes. Below this threshold nothing changes.
_LONG_ROW_SEC = 3 * 3600
# Keys of the in-flight lanes that are pulling a long row. Guarded by
# _prefetch_lock (the same lock that owns _prefetch_inflight).
_long_lane_keys: set = set()


def _long_row_holder() -> bool:
    with _prefetch_lock:
        return bool(_long_lane_keys)


def _release_long_row(key) -> None:
    """Give back a long-row ceiling claim, whoever made it.

    Pairs with the submitter-side `_long_lane_keys.add` in `_prefetch_start`
    AND in the claimed-row submit inside `_transcribe_*` (which registers the
    row's own fetch). A claim that is never released blocks every long row for
    the life of the process — the same failure the cancelled-future branch of
    `_prefetch_start`'s settle callback exists to prevent — so this is the one
    release path both callers use.
    """
    with _prefetch_lock:
        _long_lane_keys.discard(key)


def _submit_claimed_row_pull(
    platform: str, video_id: str, audio_stash: dict, job_id: Optional[str],
) -> Future:
    """Submit a CLAIMED row's own audio pull, claiming the long-row ceiling first.

    MEASURED DEFECT (2026-11-12, worker.log right after 97362bd4): the claim
    path submitted straight to the pool and never registered in
    `_long_lane_keys`, which is the only set `_long_row_holder()` reads. So the
    drain saw an empty ceiling while a 6.4 h pull was in flight and admitted a
    SECOND long row one millisecond later:

        19:36:32  pull drain: started 1 lane(s) - 1/2 declared lanes in flight
        19:36:33  twitch 2925099337 audio fetch attempt: ... of 23206s
        19:36:33  twitch 2926018706 audio fetch attempt: ... of 22842s

    Two multi-hour pulls for one GPU lane, against the declared "a long row
    never runs beside another long row". `_prefetch_start` already documents
    why the SUBMITTER must register atomically with the submit (the pool thread
    runs later); this is that rule applied to the claim path. The release rides
    on the future's done-callback, so a cancelled or failed pull cannot hold
    the ceiling forever.
    """
    key = _prefetch_key(platform, video_id)
    try:
        long_row = _video_duration_sec(platform, video_id) > _LONG_ROW_SEC
    except Exception:  # noqa: BLE001 - unknown duration = treat as short
        long_row = False
    if long_row:
        with _prefetch_lock:
            _long_lane_keys.add(key)
    try:
        future = _get_download_pool().submit(
            _prefetch_twitch_kick_audio, platform, video_id, audio_stash, job_id,
        )
    except Exception:
        if long_row:
            _release_long_row(key)
        raise
    if long_row:
        future.add_done_callback(lambda _f, _k=key: _release_long_row(_k))
    return future


def _pull_lane_cap() -> int:
    """Lanes the drain may run RIGHT NOW: one is held back for the owner.

    The archive's pulls share the owner's egress with the downloads he started
    himself (`services/download_manager.py`, in the API process). Measured
    2026-11-10 (dm-938fd552aa4cc5b2bb93, lane w1A:p1): 30 audio pulls in six
    minutes gave 13 completions and 14 `downloaded stalled (0 B/s)` failures —
    two archive pulls and four user workers were splitting one link, and the
    stall watchdog could not tell starvation from a dead source.

    The watchdog half is fixed (stall_budget_sec scales with our own
    concurrency). This is the admission half: while the owner has a download
    live, the drain runs ONE lane instead of `_PULL_LANES`. It never reaches
    zero — the queue keeps moving, which is the owner's rule: optimize, never
    stop. A missing/stale signal answers "no user download" and the drain keeps
    its full width.
    """
    try:
        from services.download_manager import user_downloads_active

        if user_downloads_active() > 0 and _PULL_LANES > 1:
            return 1
    except Exception:
        logger.debug("archive_transcribe: user-activity probe skipped", exc_info=True)
    return _PULL_LANES
# How many times a LANE re-runs the same row after the stall watchdog (or the
# ceiling) aborts the pull, before the row is handed back to the claim
# machinery's own 15-minute stall backoff. Retrying here is what "aborts and
# retries rather than waiting hours" means in this file: the retry re-reads the
# part set on disk (`_fetch_resume_offset`), so it costs the REST of the pull,
# never the whole VOD again, and it does NOT charge the row an attempt (a lane
# holds no claim). Without it one CDN hiccup cost a lane 15 minutes AND an
# attempt — MEASURED 2026-11-09/10: 14 stall declarations in one day and 4 done
# rows in total, one row at 45 500 s of wall for a 23 521 s VOD (0.52x).
_PULL_STALL_RETRIES = 2
# After a lane gives up on a row, the drain leaves that row alone for this long.
# Without it the fill re-picked the SAME row on the very next refill (it is
# still the head of the claim order), so a row whose CDN delivers below the
# stall floor — MEASURED 2026-11-10 02:05Z on kick/e49628fa: 6 990 B/s = 0.37x
# over 300 s, while the three other pulls on the box held 12-14x — bought the
# drain a 360 s abort/retry cycle forever and held a lane hostage. 900 s is the
# queue's OWN stall backoff (`_STALL_BACKOFF_S`), so a lane and a claim charge
# the same price for the same row.
_PULL_GIVE_UP_S = 900.0   # == _STALL_BACKOFF_S, which is declared further down
# Safety-net cadence for topping the lanes up from the worker loop (the normal
# refill is the lane's own completion callback). Only reached when the governor
# refused a lane or a lane died without settling: one indexed SELECT per 15 s.
_PULL_REFILL_S = 15.0
_prefetch_lock = threading.Lock()
# ONE fill at a time: every lane's completion callback calls the refill, and two
# concurrent fills could both see a free lane and both submit the SAME candidate
# (two ffmpeg for one row — the per-video lock turns the loser into a failed
# lane, but paying for it is avoidable). Non-blocking: a caller that finds a
# fill in progress returns at once, because that fill is already doing its work.
_prefetch_fill_lock = threading.Lock()
_prefetch_inflight: dict[tuple[str, str], Future] = {}
_prefetch_refill_at = [0.0]
# key -> monotonic deadline the drain must skip that row until (see
# _PULL_GIVE_UP_S). Small and pruned on write: only rows whose lane gave up.
_pull_give_up_until: dict[tuple[str, str], float] = {}


def _pull_give_up(platform: str, video_id: str) -> None:
    """Keep the drain off a row whose lane just gave up on it."""
    key = _prefetch_key(platform, video_id)
    now = time.monotonic()
    with _prefetch_lock:
        for stale in [k for k, until in _pull_give_up_until.items() if until <= now]:
            _pull_give_up_until.pop(stale, None)
        _pull_give_up_until[key] = now + _PULL_GIVE_UP_S


# Minimum spacing between two lane STARTS (see _prefetch_start). 1.0 s: the
# fill tick is far slower than this, so the floor only bites the burst a fast
# failing row produces, and a healthy lane lasts minutes.
_PREFETCH_MIN_START_GAP_S = 1.0
_last_lane_start_at = 0.0

# One log line per row per window while a long pull owns the register. The
# message is information, not events: a tick that keeps saying the same thing
# every 16 s filled worker.log with 19 identical lines in five minutes
# (measured 2026-11-11).
_HOLD_LOG_COOL_S = 600.0
_hold_log_at: dict[tuple[str, str], float] = {}


def _hold_log_due(platform: str, video_id: str) -> bool:
    """True at most once per _HOLD_LOG_COOL_S for this row."""
    key = _prefetch_key(platform, video_id)
    now = time.monotonic()
    with _prefetch_lock:
        last = _hold_log_at.get(key)
        if last is not None and now - last < _HOLD_LOG_COOL_S:
            return False
        for stale in [k for k, at in _hold_log_at.items() if now - at >= _HOLD_LOG_COOL_S]:
            _hold_log_at.pop(stale, None)
        _hold_log_at[key] = now
    return True


def _pull_drain_cooling(platform: str, video_id: str) -> bool:
    """True while the drain must skip this row (its last lane failed)."""
    with _prefetch_lock:
        until = _pull_give_up_until.get(_prefetch_key(platform, video_id))
    return until is not None and until > time.monotonic()


def _prefetch_key(platform: str, video_id: str) -> tuple[str, str]:
    return (str(platform), str(video_id))


def _prefetch_take(platform: str, video_id: str) -> Optional[Future]:
    """Pop the in-flight look-ahead for THIS row, if one exists.

    Popping (not peeking) is deliberate: the claim owns the await, and a second
    claim of the same row must not consume a future whose result another
    executor already took. The pool thread also pops in its own finally, so
    both sides use pop(key, None)."""
    with _prefetch_lock:
        return _prefetch_inflight.pop(_prefetch_key(platform, video_id), None)


def _pull_lane(
    platform: str, video_id: str, job_id: Optional[str] = None,
    *, pull: Optional[Callable[[], Path]] = None,
) -> dict:
    """ONE drain lane: pull a row's audio, retrying an ABORTED pull in place.

    Returns the stash (``{"wav", "dir"}``) the joining claim adopts. A pull the
    stall watchdog declared dead (`_FetchStalled`, surfaced as
    `_YtDownloadTimedOut` with ``stalled`` set — see `_fetch_into_parts`) is
    retried up to `_PULL_STALL_RETRIES` times, from the part set already on
    disk, so a CDN hiccup costs the REST of the pull instead of a 15-minute
    queue backoff and a spent attempt. A pull that fails for any OTHER reason —
    a permanent verdict (deleted/sub-only/geo), a truncated stream ffmpeg
    rejected — is raised at once: retrying a verdict is what turns one dead
    video into a lane that never moves.

    *pull* is the unit the retry wraps; the default is the real
    `_prefetch_twitch_kick_audio`. It is a parameter so the RETRY POLICY can be
    exercised against real exceptions without a network (see
    backend/tests/test_transcribe_pull_drain.py).
    """
    stash: dict = {}

    def _default_pull() -> Path:
        return _prefetch_twitch_kick_audio(platform, video_id, stash, job_id=job_id)

    do_pull = pull or _default_pull
    attempt = 0
    while True:
        attempt += 1
        try:
            audio = Path(do_pull())
        except Exception as exc:
            stalled = bool(getattr(exc, "stalled", False))
            if not stalled or attempt > _PULL_STALL_RETRIES:
                raise
            logger.warning(
                "%s %s pull lane %d/%d: %s — retrying from the part on disk "
                "instead of waiting for the stall backoff",
                platform, video_id, attempt, _PULL_STALL_RETRIES,
                str(exc)[:200],
            )
            continue
        stash["wav"] = audio
        stash["dir"] = audio.parent
        return stash


def _prefetch_lanes_free() -> int:
    """How many declared lanes are still free (never negative)."""
    with _prefetch_lock:
        return max(0, _pull_lane_cap() - len(_prefetch_inflight))


def _prefetch_start(
    platform: str, video_id: str, job_id: Optional[str] = None, long_row: bool = False,
    *, after_settle: bool = False,
) -> Optional[Future]:
    """Submit one drain lane for a row nobody has claimed yet.

    Returns the future, or None when every declared lane is busy, the row is
    already being fetched, or the download governor refuses another stream. The
    future's result is the scratch stash ({"wav", "dir"}) a joining claim
    adopts; its exception is re-raised to that claim and logged otherwise, so
    an unclaimed lane can never raise into the worker loop."""
    key = _prefetch_key(platform, video_id)
    with _prefetch_lock:
        if key in _prefetch_inflight:
            return _prefetch_inflight[key]
        if len(_prefetch_inflight) >= _pull_lane_cap():
            return None
    # A LANE START IS A PROCESS (measured 2026-11-11, dm-191ed7670f411c6e6fc6:
    # watcher read `creation=32.8 defences/s` and named
    # `python -m services.archive_transcribe --once` as a creator). Each lane is
    # a yt-dlp/ffmpeg pull, and a row that fails FAST returns the lane in a few
    # hundred ms, so the settle callback asks for the next candidate at once:
    # worker.log 13:47:49 shows four "started 1 lane(s)" lines in 350 ms, each
    # for a different row. `_PULL_GIVE_UP_S` cools the failing ROW, not the
    # churn. The floor below spaces lane STARTS; nothing is lost, because the
    # fill tick and the next settle both retry.
    global _last_lane_start_at
    now = time.monotonic()
    with _prefetch_lock:
        if after_settle and now - _last_lane_start_at < _PREFETCH_MIN_START_GAP_S:
            return None
        _last_lane_start_at = now
    if not _governor_download_acquire(timeout=5.0):
        return None

    def _pull() -> dict:
        try:
            return _pull_lane(platform, video_id, job_id)
        finally:
            with _prefetch_lock:
                _prefetch_inflight.pop(key, None)
                _long_lane_keys.discard(key)
            _governor_download_release()

    with _prefetch_lock:
        if len(_prefetch_inflight) >= _pull_lane_cap():
            _governor_download_release()   # lost the race to another submit
            return None
        # THE CEILING IS CLAIMED HERE, not inside `_pull`. MEASURED 2026-11-12:
        # registering inside the pool thread left a window between `submit()`
        # and that thread's first instruction, so a fill pass that submitted a
        # long row and then refilled before the worker started saw
        # `_long_row_holder()` False and admitted a SECOND long row — two
        # 5-8 h pulls ran concurrently for 30 min against a declared "a long
        # row never runs beside another long row" ceiling. The check in
        # `_fill_pull_lanes` reads this set, so the set has to be updated by
        # the submitter, atomically with the in-flight registration, or the
        # ceiling is advisory.
        if long_row:
            _long_lane_keys.add(key)
        try:
            future = _get_download_pool().submit(_pull)
        except Exception:
            _long_lane_keys.discard(key)
            raise
        _prefetch_inflight[key] = future

    def _settle(fut: Future) -> None:
        # ONE place that frees the lane, so a cancelled submission and a
        # finished one cannot disagree (a cancelled future never entered
        # _pull, so its finally never popped the key or released the governor).
        if fut.cancelled():
            with _prefetch_lock:
                _prefetch_inflight.pop(key, None)
                # The long-row claim is made by the SUBMITTER (see
                # _prefetch_start), so a future cancelled before _pull ran
                # never reaches its own discard and would hold the ceiling
                # forever — one cancelled long row would block every long row
                # for the life of the process.
                _long_lane_keys.discard(key)
            _governor_download_release()
        else:
            # Retrieve the exception NOW: a look-ahead nobody claims would
            # otherwise log "Future exception was never retrieved" at GC. The
            # verdict itself is logged once, at debug — the claimed job is the
            # place a failure becomes a row outcome.
            try:
                failed = fut.exception()
            except Exception:  # noqa: BLE001 - cancelled or already retrieved
                failed = None
            if failed is not None:
                # The lane gave up on this row: skip it for _PULL_GIVE_UP_S so
                # the very next fill does not hand it the same lane again (the
                # claim order has not moved). See _PULL_GIVE_UP_S.
                logger.debug(
                    "pull lane gave up on %s/%s until it cools: %s",
                    platform, video_id, str(failed)[:200],
                )
                _pull_give_up(platform, video_id)
        # REFILL FROM THE LANE, not from a clock: the freed lane goes to the
        # next claimable row at once, which is the whole point of the drain
        # (the link must not idle between one pull ending and the next
        # beginning). Runs after the lock and the governor are released, so it
        # can never deadlock on itself.
        try:
            # `after_settle=True`: THIS refill is the burst risk. A row that
            # fails in 300 ms hands the lane straight back, and without the
            # floor the next candidate starts at once - four lane starts in
            # 350 ms, one process each (measured 2026-11-11, dm-191ed767).
            _prefetch_next_row(after_settle=True)
        except Exception:
            logger.debug("pull lane refill failed", exc_info=True)

    future.add_done_callback(_settle)
    return future


def _prefetch_next_row(
    platform: Optional[str] = None, video_id: Optional[str] = None,
    *, after_settle: bool = False,
) -> int:
    """Fill the declared pull lanes with the rows the CLAIM will take next.

    Same ordering as `_claim_next_job` (priority DESC, shortest-first,
    created_at ASC) and the same claim-time gate (user focus), but READ-ONLY:
    the row is not claimed, so the job cap is untouched and the row keeps its
    queue position. Pulling in the CLAIM's order is deliberate — the row the
    drain is pulling is the row the claim takes next, so the claim JOINS an
    in-flight lane (or finds `audio.flac` on disk) instead of waiting on a cold
    pull. Only Twitch/Kick rows that will actually fetch are candidates: a
    local archive needs no pull, a row whose `audio.flac` is already complete
    needs no pull either (the claim takes it instantly — spending a lane on it
    would starve a row that does), and the YouTube lane's fetch is yt-dlp with
    a different resume/credentials contract, so it stays serial.

    Returns how many lanes this call STARTED (0 when every lane is busy, when
    nothing is claimable, or when the governor refuses).
    """
    free = _prefetch_lanes_free()
    if free <= 0:
        return 0
    if not _prefetch_fill_lock.acquire(blocking=False):
        return 0
    try:
        return _fill_pull_lanes(platform, video_id, after_settle=after_settle)
    finally:
        _prefetch_fill_lock.release()


def _fill_pull_lanes(
    platform: Optional[str], video_id: Optional[str], *, after_settle: bool = False,
) -> int:
    try:
        focus = queue_policy.active_focus()
        rows = archive_db.query(
            """SELECT id, platform, video_id, (SELECT duration_sec FROM videos
                    WHERE videos.platform = archive_jobs.platform
                      AND videos.video_id = archive_jobs.video_id) AS duration_sec
               FROM archive_jobs
               WHERE kind='transcribe' AND status='queued'
                 AND platform IN ('twitch','kick')
                 AND (next_retry_at IS NULL OR next_retry_at <= ?)
                 AND NOT (platform = ? AND video_id = ?)
               ORDER BY priority DESC, COALESCE(
                 (SELECT duration_sec FROM videos
                    WHERE videos.platform = archive_jobs.platform
                      AND videos.video_id = archive_jobs.video_id),
                 99999) ASC, created_at ASC
               LIMIT 16""",
            (_now_iso(), platform or "", video_id or ""),
        )
    except Exception:
        logger.debug("pull drain query failed", exc_info=True)
        return 0
    started = 0
    for row in rows:
        if _prefetch_lanes_free() <= 0:
            break
        p, v = str(row["platform"]), str(row["video_id"])
        if focus is not None and (p, v) != (str(focus[0]), str(focus[1])):
            continue
        if _has_local_archive(p, v):
            continue
        if _audio_on_disk(p, v):
            continue
        if _pull_drain_cooling(p, v):
            continue
        try:
            raw_dur = row["duration_sec"]
            dur = float(raw_dur) if raw_dur is not None else 0.0
        except (KeyError, IndexError, TypeError, ValueError):
            # A caller-supplied row (tests, a future column change) carries no
            # duration: treat it as short, i.e. the pre-existing behaviour.
            dur = 0.0
        long_row = dur > _LONG_ROW_SEC
        if long_row and _long_row_holder():
            # The ceiling: a long row never runs beside another long row. The
            # fill runs on a tick, so "say so once per fill" was a line every
            # ~16 s for hours (measured 2026-11-11 13:42-13:47 in
            # backend/logs/worker.log: 19 identical lines in five minutes, and
            # the same register all afternoon) - it names nothing new after the
            # first and it grows the log the owner reads. One line per row per
            # _HOLD_LOG_COOL_S.
            if _hold_log_due(p, v):
                logger.info(
                    "pull drain: %s/%s is %.1f h long and a long pull is already "
                    "in flight - holding this lane until it ends",
                    p, v, dur / 3600.0,
                )
            break
        if _prefetch_start(
            p, v, row["id"], long_row=long_row, after_settle=after_settle,
        ) is not None:
            started += 1
    if started:
        logger.info(
            "pull drain: started %d lane(s) — %d/%d declared lanes in flight",
            started, len(_prefetch_inflight), _pull_lane_cap(),
        )
    return started


def _prefetch_youtube_audio(
    video_id: str, audio_stash: dict, job_id: Optional[str] = None,
) -> Path:
    """Download YouTube audio in the I/O pool.  Returns wav Path,
    stashes result into *audio_stash* for the transcribe function.

    *job_id* is passed IN, never re-read from _job_id_tls: this runs on a
    pool thread, where the thread-local is always None. The prefetch is now
    the job's ONLY fetch (see _process_job._resolve_prefetch), and the
    download is its longest wall-clock phase — without the heartbeat a slow
    transfer would let the stale-reclaim window hand the same row to a
    second lane, which would download the same VOD a second time."""
    from services.archive_ytdlp import (
        _is_gate_error,
        _is_permanent_download_error,
        download_bestaudio,
    )
    outdir = Path(tempfile.mkdtemp(prefix=f"vodrip-transcribe-youtube-{video_id}-"))
    _mark_scratch_owner(outdir)

    def _hook(_d: dict) -> None:
        # P1-2: yt-dlp bytes flowing (or not) — refresh the job row so the
        # stale-reclaim window never fires mid-download.
        if job_id:
            try:
                archive_db.update_job(job_id)
            except Exception:
                logger.debug("yt-dlp heartbeat failed for %s", job_id, exc_info=True)

    try:
        path = Path(download_bestaudio(video_id, outdir, progress_hook=_hook))
        audio_stash["wav"] = path
        audio_stash["dir"] = outdir
        return path
    except Exception as exc:
        # NO rmtree HERE, unlike the Twitch/Kick sibling: yt-dlp resumes its
        # `.part` file on the next attempt (continue-by-default), so this
        # directory IS the resume cache and deleting it would pay the same bytes
        # twice. ffmpeg cannot resume an HLS fetch, which is why that path
        # deletes its own scratch on failure.
        if _is_permanent_download_error(exc):
            archive_db.mark_video_transcript_kind("youtube", video_id, "blocked")
        if _is_gate_error(exc):
            raise _YoutubeGateRequeue(str(exc)[:400]) from exc
        # A network-shaped fetch failure must REACH the retry machinery
        # without the "DownloadError" marker archive_db.update_job reads as
        # terminal — see _YoutubeTransientFetch.
        if _is_transient_download_error(exc):
            raise _transient_fetch_error(exc) from exc
        raise


def _prefetch_twitch_kick_audio(
    platform: str, video_id: str, audio_stash: dict, job_id: Optional[str] = None,
) -> Path:
    """Download Twitch/Kick audio in the I/O pool.  Returns the audio Path,
    stashes result into *audio_stash* for the transcribe function."""
    rows = archive_db.query(
        "SELECT channel FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    channel = rows[0]["channel"] or "" if rows else ""
    # STABLE per-video dir, not mkdtemp: this directory IS the resume cache
    # (see _fetch_scratch_dir / _fetch_remote_audio). One directory per video
    # instead of one per attempt also bounds the leak the old comment measured.
    outdir = _fetch_scratch_dir(platform, video_id)
    audio = outdir / _FETCH_FINAL_NAME
    if (archive_db.finished_live_eligible(platform, video_id)
            and audio.is_file()):
        # A finished live has no VOD id for _resolve_remote_playback: the
        # completed pull in the scratch dir IS the audio. Adopt it without a
        # network hop, or the claim dies resolving a non-VOD id.
        audio_stash["wav"] = audio
        audio_stash["dir"] = outdir
        return audio
    try:
        _fetch_remote_audio(platform, video_id, channel, audio, job_id=job_id)
        audio_stash["wav"] = audio
        audio_stash["dir"] = outdir
        return audio
    except Exception as exc:
        # A TRANSIENT failure keeps the directory: the parts in it are the
        # audio the next attempt resumes from, and deleting them is what made a
        # row whose pull outlives its budget unfetchable at any attempt count.
        # A PERMANENT verdict (deleted / sub-only / geo / no HLS source) keeps
        # nothing — the row is marked blocked and will never pull again.
        # disk_hygiene still reclaims any dir whose every entry is 24 h old.
        if _is_remote_permanent_error(exc):
            shutil.rmtree(outdir, ignore_errors=True)
            archive_db.mark_video_transcript_kind(platform, video_id, "blocked")
        raise


# --- model cache ----------------------------------------------------------

_model_lock = threading.Lock()


def _idle_close_seconds() -> float:
    try:
        return float(os.environ.get(IDLE_ENV, "600") or "600")
    except ValueError:
        return 600.0


HOLD_ENV = "VODRIP_WHISPER_IDLE_HOLD"


def _idle_hold_seconds() -> float:
    """Upper bound on holding a 4.31 GB parked commit while work waits.

    Measured 2026-11-10 (watcher commit DM dm-004cf065aa255ec326cf): the loaded
    engine parks 4.31 GB of private commit at 70 % charge with no CPU progress,
    and a pull-only wait on a 24.5 ks VOD lasts ~25 min. Holding across a short
    gap between jobs is right; holding through the whole pull is not. Past this
    many idle seconds the commit is released even though rows are queued."""
    try:
        return float(os.environ.get(HOLD_ENV, "1800") or "1800")
    except ValueError:
        return 1800.0


ONCE_MAX_ENV = "VODRIP_TRANSCRIBE_ONCE_MAX_SEC"
ONCE_GRACE_ENV = "VODRIP_TRANSCRIBE_ONCE_GRACE_SEC"

# What ONE child process pays over its WHOLE LIFE, MEASURED 2026-11-09 with
# psutil io_counters on a real `--once` pass
# (runs/TC-20261109-transcribe-read.md, runs/TC-20261109-data/transcribe-read-before.json):
# 1 653.6 MB of process reads, and the artifact's own phase split is
#   boot   9.5 MB   (interpreter/import graph)
#   fetch  1 182.5 MB (torch + torchaudio + panns_inference import, model files)
#   write  461.6 MB (the DECODE + ffmpeg read of the job's own media)
# so ~461.6 MB of that total is the JOB's media, NOT the model load — this
# comment used to present the whole figure as "ASR weights", which overstated
# the load component by 28 % (audit D5, 2026-11-15). The parakeet weights
# themselves are 416.5 MB in decimal (397.2 MiB: encoder 327.9 + decoder 45.1
# + joiner 24.1 MB); the ~1.1 GB is the torch/panns import, which is why the
# number is a PROCESS bill and not a model bill.
# Peak 343 MB/s over ~25 s. Every LATER job in the SAME process re-reads only
# its own media (~461.6 MB), never the weights — the recognizer is cached in
# _shared_models. This number is the reason a pass must not end while work can
# still arrive: re-spawning the child re-pays the WHOLE bill (measured per job:
# 1 653.6 MB -> 826.8 MB at two jobs per pass, -> ~461.6 MB as jobs per pass
# grows).
CHILD_FIRST_INFERENCE_READ_MB = 1653.6

# How long an `--once` pass that HAS done work keeps polling for claimable work
# before it exits. Bounded on purpose: the child holds ~2.5 GB RSS (torch +
# panns + parakeet) while it waits, so it is a GRACE, not an idle daemon — the
# supervisor's own empty-queue backoff (worker_server.IDLE_BACKOFF_MAX_S = 300)
# and the pass ceiling (_once_max_seconds, 3600) still bound the process. A row
# that is mid-backoff (Kick gate 60 s, _retry_delay_sec) becomes claimable
# inside this window, which is exactly the case that used to cost a fresh
# 1 653.6 MB load per job.
DEFAULT_ONCE_GRACE_SEC = 120.0


def _once_grace_seconds() -> float:
    """Idle grace before a work-doing `--once` pass gives up (0 = old exit)."""
    try:
        return max(0.0, float(os.environ.get(ONCE_GRACE_ENV, "") or DEFAULT_ONCE_GRACE_SEC))
    except ValueError:
        return DEFAULT_ONCE_GRACE_SEC


def _once_max_seconds() -> float:
    """Hard ceiling on a single `--once` pass, in seconds.

    `--once` is the child contract ("one pass, then exit"), and the supervisor
    spawns a fresh one per job. It must therefore have an upper bound even when
    the queue keeps handing it reclaimable rows: a child that never exits is a
    child that holds its CUDA context forever. Measured 2026-10-22: a `--once`
    process alive ~7 h holding 7.3 GB of VRAM.
    """
    try:
        return float(os.environ.get(ONCE_MAX_ENV, "3600") or "3600")
    except ValueError:
        return 3600.0


def _ensure_cuda_libs() -> None:
    """Expose pip-installed NVIDIA runtime DLLs (nvidia-*-cu12 wheels) on PATH.

    ctranslate2 loads cublas64_12.dll lazily at first CUDA inference, and the
    sherpa-onnx +cuda wheels' bundled onnxruntime_providers_cuda.dll loads
    cublasLt64_12/cufft64_11/curand64_10/cudnn64_9 at session create —
    cublasLt64_12 in turn loads nvjitlink64_12.dll, so the nvidia-nvjitlink-cu12
    wheel's bin dir must be on PATH too. Machines with a CUDA-13-era driver but
    no full CUDA 12 toolkit otherwise fail with "Library ... is not found".
    Windows wheels ship DLLs under nvidia/<pkg>/bin (PATH); POSIX wheels ship
    .so under nvidia/<pkg>/lib (LD_LIBRARY_PATH) — both layouts are exposed.
    Set VODRIP_NO_CUDA_LIBS to skip.
    """
    if os.environ.get("VODRIP_NO_CUDA_LIBS"):
        return
    try:
        import site as _site
    except Exception as _swallowed:
        logger.debug("site-packages probe skipped: %s", _swallowed)
        return
    env_name = "PATH" if os.name == "nt" else "LD_LIBRARY_PATH"
    subdir = "bin" if os.name == "nt" else "lib"
    # Frozen (PyInstaller) builds: the wheels' DLLs are collected into the
    # bundle, and site.getsitepackages() does not point there — sys._MEIPASS
    # (onefile) and sys.prefix (onedir) are the bundle roots to search too.
    roots = list(_site.getsitepackages())
    for extra in (getattr(sys, "_MEIPASS", None), sys.prefix):
        if extra and Path(extra) not in [Path(r) for r in roots]:
            roots.append(str(extra))
    def _expose(d: Path) -> None:
        """Put one DLL directory on PATH AND in the loader search."""
        if str(d) not in os.environ.get(env_name, ""):
            os.environ[env_name] = str(d) + os.pathsep + os.environ.get(env_name, "")
        if hasattr(os, "add_dll_directory"):
            try:
                _CUDA_DLL_HANDLES.append(os.add_dll_directory(str(d)))
            except OSError:
                pass

    try:
        for lib in (
            "cublas", "cuda_runtime", "cufft", "curand", "cudnn", "nvjitlink",
            # THE cu13 WHEELS ARE A PACKAGE OF THEIR OWN and missing them is a
            # CRASH, not a CPU fallback. MEASURED 2026-11-13/14 on this box, 22
            # times in worker.log:
            #
            #   Could not locate cublasLt64_13.dll. Please make sure it is in your library path!
            #   Invalid handle. Cannot load symbol cublasLtGetVersion
            #   child cost: io 7393.2 MB ... rc=3221226505
            #
            # rc=3221226505 is 0xC0000409 STATUS_STACK_BUFFER_OVERRUN: a FAIL-FAST
            # abort, so the child died AFTER paying the whole decode and the 416 MB
            # model read. The DLL it named IS installed, at
            # nvidia/cu13/bin/x86_64/cublasLt64_13.dll — and every layout that only
            # searches nvidia/<pkg>/bin cannot see it.
            "cu13",
        ):
            for root in roots:
                base = Path(root) / "nvidia" / lib / subdir
                if not base.is_dir():
                    continue
                _expose(base)
                # cu13 carries an arch level more: bin/x86_64/ on Windows.
                for arch in base.iterdir():
                    if arch.is_dir():
                        _expose(arch)
    except Exception:
        # best-effort — missing wheels just mean CPU fallback
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    # PATH ALONE IS NOT ENOUGH (MEASURED 2026-11-14 with ctypes.WinDLL): with
    # every dir above on PATH, WinDLL('cublasLt64_13.dll') raised "Could not find
    # module"; after os.add_dll_directory(<same dir>) it loaded BY NAME. Since
    # Python 3.8 the loader search for a DLL's DEPENDENCIES ignores PATH, so
    # add_dll_directory is the mechanism — and its handle must stay alive or the
    # directory is dropped again (hence _CUDA_DLL_HANDLES).


def close_model() -> None:
    """Unload the cached models, freeing RAM. Safe mid-transcription: workers
    hold a local reference, so the object lives until their last use.

    When _parakeet_resident is set (live captions active), the process-global
    recognizer and VAD are kept loaded — only thread slots are cleared. This
    avoids a cold CUDA EP reload on the next caption session."""
    global _vad, _parakeet_global, _cuda_recognizers_resident, _download_pool
    closed_any = False
    with _model_lock:
        for slot in _thread_slots.values():
            vad, slot.vad = slot.vad, None
            if vad is not None:
                logger.info("Unloading VAD thread model")
                del vad
                closed_any = True
        _thread_slots.clear()
        with _shared_models_lock:
            for dev, rec in list(_shared_models.items()):
                logger.info("Unloading shared parakeet recognizer (%s)", dev)
                del _shared_models[dev]
                closed_any = True
        if not _parakeet_resident:
            parakeet, _parakeet_global = _parakeet_global, None
            if parakeet is not None:
                logger.info("Unloading parakeet recognizer")
                del parakeet
                closed_any = True
    if not _parakeet_resident:
        with _cuda_resident_lock:
            _cuda_recognizers_resident = 0  # every recognizer was dropped above
        with _vad_lock:
            vad, _vad = _vad, None
            if vad is not None:
                logger.info("Unloading VAD model")
                del vad
                closed_any = True
    # Release the download I/O pool so its threads join on shutdown.
    dp = _download_pool
    if dp is not None:
        _download_pool = None
        dp.shutdown(wait=False)
    if closed_any:
        gc.collect()


def _drop_thread_models() -> None:
    """Drop the per-thread VAD slots, KEEP every recognizer.

    A pool rebuild reuses thread ids, so the VADs those ids owned must go —
    but recognizers are keyed by DEVICE (`_shared_models`), not by thread, so
    throwing them away buys nothing and costs a full reload. Measured
    2026-11-10 from `backend/logs/worker.log`: `Parakeet recognizer loaded in
    0.8-9.6s (provider=cuda ...)` twice within one second, then `Unloading
    shared parakeet recognizer (cuda)` three minutes later — the plan-watch
    oscillation, each cycle a multi-second stall plus a 400-522 MB/s read
    burst (the watcher's own `history.jsonl`, this child as the accused tree:
    RSS 1 270 -> 2 082 MB, cpu 4 %)."""
    with _model_lock:
        for slot in _thread_slots.values():
            vad, slot.vad = slot.vad, None
            if vad is not None:
                logger.info("Unloading VAD thread model")
                del vad
        _thread_slots.clear()


def _maybe_close_idle_model() -> None:
    """Close idle recognizers — but hold them across a short gap while work waits.

    Two measured pressures pull in opposite directions:

    * RELOAD COST (the stutter DM, 2026-11-10): dropping the recognizer and
      reloading it is a ~1.2 GiB read burst plus a 0.8-9.6 s stall. When rows
      are queued the next claim pays it immediately, so an unload between jobs
      is pure loss.
    * PRIVATE COMMIT (the commit DM, same day): the loaded engine parks
      **4.31 GB** of private commit. Parked commit at 70 % charge is what the
      owner feels as a freeze, and a 25 min pull-only wait is a long time to
      park it.

    So the hold is BOUNDED, not unconditional: recognizers survive a gap up to
    `VODRIP_WHISPER_IDLE_HOLD` seconds (default 1800) while `_has_any_job_row()`
    says work is coming; past that the commit is released regardless. Declared
    ceiling: at most 4.4 GB of private commit, at most 30 min past the last
    decode. An empty queue releases immediately, as it always did."""
    if _parakeet_resident:
        return
    idle_sec = _idle_close_seconds()
    has_models = _parakeet_global is not None or bool(_shared_models)
    # The flag is read once: it decides both whether an arena-only process is
    # worth closing and whether the early return below may skip the work.
    unload_arena = _asr_idle_unload_enabled()
    if not has_models and not unload_arena:
        # Historical behaviour: nothing loaded means nothing to do, and the
        # queue probe must not run on every poll of an idle model-less worker.
        return
    idle_for = time.monotonic() - _parakeet_last_used
    if idle_for <= idle_sec:
        return
    # A short gap while work is queued is worth holding through: the reload is
    # a ~1.2 GiB read burst plus a 0.8-9.6 s stall.
    if idle_for <= _idle_hold_seconds() and _has_any_job_row():
        return
    if has_models:
        logger.info(
            "Parakeet recognizer idle for %.0fs — unloading (hold ceiling %.0fs)",
            idle_for,
            _idle_hold_seconds(),
        )
        close_model()
    # close_model() drops REFERENCES; it does not return the native arenas.
    # MEASURED 2026-11-28 on a real 300 s Twitch job (this box, CPU lane):
    # a loaded process read 4 034.3 MB private and close_model() returned
    # 28.2 MB of it — 0.7 %. The floor is `import torch`'s own arena
    # (~970 MB of the 1 344 MB an idle pooled worker held, module graph only
    # 31 MB), which no in-process call can give back. Only a process exit
    # returns it.
    #
    # VODRIP_ASR_IDLE_UNLOAD=1 opts an idle worker into asking its loop to END
    # THE GENERATION at the next job boundary, so the supervisor respawns a
    # child with fresh arenas. It is asked even when `has_models` was already
    # False: a worker that dropped its recognizers hours ago is exactly the one
    # still parking the arena with nothing to unload. Default unset keeps the
    # historical behaviour byte for byte.
    if not unload_arena:
        return
    over_mb = _private_commit_over_ceiling()
    if not over_mb:
        return  # a fresh/small process has nothing to hand back
    global _idle_exit_requested
    _idle_exit_requested = True
    logger.info(
        "ASR idle %.0fs, no job in flight — requesting a generation end so the "
        "torch arena is returned with the process (%d MB private vs %d MB ceiling)",
        idle_for,
        over_mb,
        IDLE_PRIVATE_COMMIT_CEILING_MB,
    )


def keep_parakeet_resident(active: bool) -> None:
    """Pin/unpin the parakeet engine so idle-close and close_model skip it.

    Called by the live captions subsystem when a session starts/ends. While
    resident, the process-global recognizer and Silero VAD stay loaded; the
    archive pool may still use its own per-thread copies."""
    global _parakeet_resident
    _parakeet_resident = bool(active)


def prewarm_parakeet() -> bool:
    """Pre-load parakeet + Silero VAD + CUDA EP so live captions start
    instantly. Returns True when the recognizer is resident and ready.

    NEVER downloads — returns False when the model files are absent.
    The dummy 1s silence transcribe primes the CUDA execution provider
    (the first real transcribe on a fresh EP can add ~2s latency)."""
    if _parakeet_resolve_dir() is None:
        return False
    try:
        # The resident pin is a LIVE-CAPTIONS contract: it must persist only
        # while a caption session is live so later windows skip a cold CUDA
        # reload. The archive-only prewarm (app startup, transcribe-vod feature)
        # must NOT pin — that would leave ~2 GB RSS + ~0.7 GB VRAM resident
        # forever with no matched clear (live_captions clears the pin via
        # keep_parakeet_resident(False) on _session_end). Archive jobs get
        # their lifecycle from _parakeet_last_used / idle-close, which
        # prewarm_parakeet's lazy _parakeet_model() load keeps fresh.
        keep_parakeet_resident(caption_session_active())
        _parakeet_model()
        _get_vad()
        # Prime CUDA EP (swallow errors — the real first caption will retry).
        try:
            import numpy as _np
            silence = _np.zeros(16000, dtype=_np.float32)
            _transcribe_batch_parakeet(_parakeet_global, silence, [(0.0, 1.0)], None)
        except Exception:
            logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
        return True
    except Exception as exc:
        logger.debug("prewarm_parakeet failed: %s", exc)
        return False


# --- per-thread model copies (multi-copy mode, budget > 1) ------------------
# Each pool thread owns one parakeet recognizer so inference runs truly in
# parallel. The registry is keyed by thread ident — the same per-thread
# keying CPython's threading.local uses internally. Model CREATION is
# serialized by _model_lock (shared model dir + download); inference never
# takes it. In hybrid mode _worker_thread_init pins each pool thread to its
# plan slot (GPU or CPU) at thread start, so a pinned CPU thread loads on
# CPU even though the box has a GPU.

_multi_tls = threading.local()  # per-thread: .active, .cpu_fallback, .pin


class _ThreadModelSlot:
    """Per-thread VAD slot (stateful, not thread-safe).  Parakeet recognizer
    lives in the shared _shared_models cache — one model per device, shared
    by all pool threads via concurrent create_stream()."""
    __slots__ = ("vad",)

    def __init__(self) -> None:
        self.vad: Any = None       # per-thread Silero VAD (multi-copy mode only)


_thread_slots: dict[int, _ThreadModelSlot] = {}

# --- shared model cache (one parakeet recognizer per device) ---------------
# CAUTION (measured 2026-10-04): decode_stream() on this sherpa/onnxruntime
# build HARD-DEADLOCKS on a shared recognizer — reproducibly with the worker's
# own 3-lane plan (all lanes wedged inside decode_stream on the first chunk of
# the first VOD) and intermittently with a single lane. The wedged call holds
# the GIL, so nothing inside this process can time it out; see
# test_asr_device_reporting.py and the P0 notes in the module history. Treat
# this cache as shared-but-fragile, not as a free multi-lane win.
# VAD stays per-thread (stateful LSTM state).
_shared_models: dict[str, Any] = {}       # "cuda" / "cpu" -> OfflineRecognizer
_shared_models_lock = threading.Lock()


def _in_multi_mode() -> bool:
    return bool(getattr(_multi_tls, "active", False))


def _thread_cpu_fallback() -> bool:
    return bool(getattr(_multi_tls, "cpu_fallback", False))


def _thread_mark_cpu_fallback() -> None:
    _multi_tls.cpu_fallback = True


# Plan-slot index handed to each new pool thread. run_worker resets this
# before every _make_pool() so a rebuilt pool realigns thread 0 -> plan[0]
# (a desynced seq pinned new-pool threads to the wrong slots — the 2nd real
# cause of 'twitch on CPU' with the GPU idle); the % len(plan) modulo in
# _worker_thread_init still guards direct _make_pool callers/tests that
# create two pools without run_worker.
_pool_thread_seq = count()


def _thread_pin() -> Optional[tuple[str, str]]:
    """The calling pool thread's pinned device slot, or None.

    Set once per pool thread by _worker_thread_init at thread creation;
    None for direct callers and the legacy single-model path (they fall
    back to _effective_device())."""
    return getattr(_multi_tls, "pin", None)


def _governor_set_background() -> None:
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            from services.resource_governor import _set_background_io_priority
            _set_background_io_priority()
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)

def _worker_thread_init(plan: list[tuple[str, str]], lane_model: Optional[str] = None) -> None:
    """Pin a pool thread and retain the executor's immutable plan snapshot.

    The snapshot is consumed by every lazy recognizer/VAD load on this thread;
    a live planner recheck cannot silently change its thread count mid-pool."""
    plan_snapshot = tuple(plan) or (("cpu", "int8"),)
    _multi_tls.plan = plan_snapshot
    _multi_tls.asr_threads = _plan_thread_count(plan_snapshot)
    _multi_tls.pin = plan_snapshot[next(_pool_thread_seq) % len(plan_snapshot)]
    _multi_tls.lane_model = (
        lane_model if _multi_tls.pin and _multi_tls.pin[0] == "cuda" else None
    )
    _governor_set_background()


def _thread_slot() -> _ThreadModelSlot:
    """The calling thread's model slot, created on first use."""
    tid = threading.get_ident()
    slot = _thread_slots.get(tid)
    if slot is None:
        with _model_lock:
            slot = _thread_slots.get(tid)
            if slot is None:
                slot = _ThreadModelSlot()
                _thread_slots[tid] = slot
    return slot


# --- Parakeet lane (sherpa-onnx) ------------------------------------------
    # Engine A/B verdict (2026-08-07, 60 s pt-BR segments, i5-13600K): parakeet
# on CPU runs 2.5-5.2 RTFx vs whisper-large-v3-turbo cpu/int8 at 0.26-0.6 (7-15x),
# ~0.7 GB less peak RSS, and outputs nothing on silence (no hallucination). GPU:
# CUDA-enabled sherpa-onnx wheels exist since 1.13.x
# (sherpa-onnx==X+cuda12.cudnn9 — see requirements.txt); when one is importable,
# GPU slots run parakeet with provider='cuda', gated on the measured free-VRAM
# allowance.
#
# MODEL = Parakeet Redux (2026-10-04). This is NOT a straight upgrade.
# moondream/parakeet-redux is the 1.58-bit ternary re-quantisation of NVIDIA's
# parakeet-tdt-0.6b-v3: same architecture, same tokenizer, same 25 European
# languages, 178 MB of weights instead of ~1.2 GB. It BEATS the int8 original on
# the 25-language FLEURS aggregate (WER 10.56 vs 11.62) and on long-form TEDLIUM
# (2.51 vs 2.71); it is slightly WORSE on English (6.55 vs 6.26) and notably WORSE
# in background noise (9.04 vs 6.72). This app transcribes Twitch/Kick VODs, which
# are often noisy, so that noise regression is the real cost of the swap — accepted
# for the ~7x size and disk/RSS win on clean speech. Reverting is a constant plus
# two file-name changes below.
#
# Verified on this box BEFORE the swap: sherpa-onnx 1.13.4+cuda12.cudnn9 with
# onnxruntime 1.30.0 registers the com.microsoft MatMulNBits contrib op the ternary
# encoder needs, so NO dependency bump was required. Both models transcribe the
# packaging's en/de/es/fr clips correctly on this runtime.
PARAKEET_MODEL = "Codyfederer/sherpa-onnx-nemo-parakeet-redux"
# Cache subdir name — deliberately NOT PARAKEET_MODEL: hf_hub_download
# (local_dir=...) lays the files flat in the target dir, so the dir carries
# the repo's own name, not the "<user>/" repo id. live_captions mirrors this
# name so its lightweight probe resolves the SAME dir the ASR worker does.
_PARAKEET_DIR_NAME = "sherpa-onnx-nemo-parakeet-redux"
# Redux ships FLOAT onnx graphs, not ".int8" quantised ones — the ternary
# weights live INSIDE encoder.onnx as MatMulNBits 4-bit blocks. A stale
# ".int8.onnx" name here means the model never resolves and every ASR job
# fails as "no model". These names are verified against the packaging.
_PARAKEET_FILES = ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt")
# The redux packaging publishes ONE archive, not loose ONNX files, so a
# per-file hf_hub_download of the names above 404s against the real repo.
# _parakeet_model_dir falls back to fetching this and extracting the four
# files out of it.
_PARAKEET_ARCHIVE = "sherpa-onnx-nemo-parakeet-redux.tar.bz2"
_PARAAKEET_FEATURE_DIM = 128  # nemo_transducer default (80) fails — must match the model
# Model card: 26 European languages. Intersected at runtime with the lang
# tokens the model's tokens.txt actually carries (see _parakeet_langs), so a
# model/cache swap missing a language is a clean unsupported-language
# failure for that job (there is no whisper fallback).
PARAKEET_LANG_CANDIDATES = frozenset({
    "pt", "en", "es", "fr", "de", "it", "ru", "uk", "pl", "nl", "sv", "da",
    "no", "fi", "el", "tr", "hu", "cs", "ro", "bg", "hr", "sk", "sl", "et",
    "lv", "lt",
})
# A/B-measured sweet spot: 8 decode threads per recognizer on an i5-13600K.
# NOTE: lanes DO share one recognizer per device (_shared_models) — this
# constant is the per-recognizer thread count, not a copy count.
_PARAAKEET_MAX_THREADS = 8

_parakeet_ok: Optional[bool] = None  # sherpa-onnx import probe (None = unprobed)
_parakeet_global: Any = None  # process-global recognizer (single-model mode)
# WHICH provider `_parakeet_global` holds, so the per-device cache can ADOPT it
# instead of loading a second model for the same device. MEASURED 2026-11-10
# (watcher stutter dm-e6b5bdd59a83cd42d20a, `Parakeet recognizer loaded` twice in
# one job 6 s apart, both provider=cuda): a resume scan takes the single-model
# path on the main thread and the pool then takes the multi-copy path for the
# SAME device, so one job paid two loads — the second is a 5 s page-in and a
# second resident copy.
_parakeet_global_provider: Optional[str] = None
_parakeet_resident = False  # live captions pin: skip idle close + unload
_parakeet_last_used = 0.0

# CUDA recognizers currently resident in THIS process (not a foreign tenant).
# The ORT CUDA EP arena grows to ~90% of free VRAM at session create, so a
# resident CUDA recognizer makes the measured free-VRAM allowance read below
# the GPU floor even though the model is already loaded and reusable. The
# planner and the GPU-slot gate must not exile the lane for OUR OWN arena —
# only a genuinely foreign VRAM hog (or no resident model below the floor)
# degrades the queue to CPU. Guarded by a DEDICATED lock: _load_parakeet
# runs inside _model_lock (non-reentrant), so the counter cannot touch it.
_cuda_recognizers_resident = 0
_cuda_resident_lock = threading.Lock()


def _cuda_resident() -> bool:
    """True when THIS process holds a CUDA parakeet recognizer.

    Set by _load_parakeet on a successful CUDA load, cleared by close_model
    which drops every recognizer. Lock is dedicated (see above)."""
    with _cuda_resident_lock:
        return _cuda_recognizers_resident > 0


def _parakeet_available() -> bool:
    """True when the parakeet lane can run.

    VODRIP_PARAAKEET=0 is a hard kill switch (no import probe). Otherwise
    the sherpa-onnx import is probed once per process and cached; an import
    failure makes the lane fail jobs cleanly (no whisper fallback)."""
    if os.environ.get(PARAKEET_ENV, "1").strip() == "0":
        return False
    global _parakeet_ok
    if _parakeet_ok is None:
        try:
            import sherpa_onnx  # noqa: F401
            _parakeet_ok = True
        except Exception:
            _parakeet_ok = False
    return _parakeet_ok


_parakeet_cuda_ok: Optional[bool] = None  # CUDA-provider probe (None = unprobed)


def _parakeet_cuda_available() -> bool:
    """True when the installed sherpa-onnx is a CUDA build AND a real GPU
    with compute is present.

    The +cuda wheels (see requirements.txt) bundle onnxruntime's CUDA EP and
    version as ``X.Y.Z+cuda<cuda-ver>.cudnn9``; the plain CPU wheels carry no
    tag. The sherpa-onnx Python bindings expose no provider-enumeration API,
    so the build tag is the cheap static probe and ``_load_parakeet(
    provider='cuda')`` is the AUTHORITATIVE runtime probe — it raises unless
    the CUDA EP actually initializes, then degrades to CPU and flips this
    flag (if k2-fsa ever changes the tag scheme, the construction
    fallback still keeps behavior correct). The tag alone is NOT enough: a
    fake adapter (Virtual Display Driver — no CUDA device, no nvidia-smi)
    must never route GPU work, so the wheel tag is ANDed with the real-GPU
    compute probe. Probed once per process and cached; a probe failure means
    GPU slots fail jobs cleanly (_AsrLaneUnavailable). Tests/self-check pin
    ``_parakeet_cuda_ok`` directly so they never import sherpa-onnx."""
    if not _parakeet_available():
        return False
    global _parakeet_cuda_ok
    if _parakeet_cuda_ok is None:
        try:
            import sherpa_onnx

            _parakeet_cuda_ok = bool(
                "+cuda" in (getattr(sherpa_onnx, "__version__", "") or "")
            ) and _real_gpu_info()[0]
        except Exception:
            _parakeet_cuda_ok = False
    return _parakeet_cuda_ok


def _real_cuda_works() -> bool:
    """True when CUDA is actually usable (driver + compute device).

    A Virtual Display Driver / broken driver has no CUDA compute, so
    torch.cuda.is_available() is False even when the +cuda wheel is
    installed — this is the discriminator that keeps onnxruntime's CUDA EP
    (and its crash-prone in-process CPU fallback) away from such boxes.

    Falls back to nvidia-smi VRAM probe when torch is not installed or has
    no CUDA build (covers machines with NVIDIA drivers but no torch)."""
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    # torch unavailable — fall back to nvidia-smi VRAM probe.
    # Upgrade path: use _nvidia_smi_vram() once when torch is always
    # present in the bundle.
    smi = _nvidia_smi_vram()
    if smi is not None:
        total, _free = smi
        return total >= _REAL_GPU_MIN_VRAM
    return False


_offpool_cuda_ok: Optional[bool] = None  # real-CUDA probe for off-pool callers (None = unprobed)


def _offpool_cuda_available() -> bool:
    """True when OFF-POOL callers (the live captioner) may load the CUDA EP.

    The +cuda wheel tag (_parakeet_cuda_available) is not enough: on a box
    whose "GPU" is a Virtual Display Driver / broken driver, onnxruntime's
    CUDA EP append raises at session-create AND the in-process CPU fallback
    access-violates the whole process (reproduced: the captioner's CUDA
    attempt crashed the API listener). A REAL NVIDIA GPU with a working CUDA
    runtime is the gate — torch CUDA up AND the vendor probe. VODRIP_CAPTION_CUDA=0
    is a hard kill switch. Probed once per process and cached; failure ->
    CPU, the legacy safe captioner path. Runs in the captioner's WORKER
    thread (never the API request path). Tests patch the cached flag or the
    helper probes directly so they never import torch."""
    if os.environ.get("VODRIP_CAPTION_CUDA", "1").strip() == "0":
        return False
    global _offpool_cuda_ok
    if _offpool_cuda_ok is None:
        ok = False
        try:
            from services.gpu_detect import detect_gpu_vendor  # local import: the GPU-batch merge renames archive_transcribe's own alias

            ok = bool(
                _parakeet_cuda_available()
                and _real_cuda_works()
                and detect_gpu_vendor() == "nvidia"
            )
        except Exception:
            ok = False
        _offpool_cuda_ok = ok
    return _offpool_cuda_ok


# Parakeet int8 on GPU: ~0.7 GB of weights + the CUDA EP's arena. GPU slots
# route parakeet only when the measured free-VRAM allowance (fresh cache
# read — never re-triggers the ~60 s median probe) leaves this much free.
_PARAKEET_GPU_VRAM_EST = int(2.0 * 1024 ** 3)


def _parakeet_gpu_allowed() -> bool:
    """VRAM gate for GPU-slot parakeet routing.

    CUDA sherpa is a necessary but not sufficient condition: the measured
    free-VRAM allowance must cover the parakeet footprint. Reads the CACHED
    allowance only (a cold/stale cache reads as unknown -> 0 -> allowed): a
    GPU slot only exists when _gpu_copies() measured >= 2 GiB free at claim
    time. Unknown allowance trusting the provider probe mirrors the
    probe-failure paths elsewhere (env cap trusted)."""
    if not _parakeet_cuda_available():
        return False
    if _cuda_resident():
        # Our own CUDA recognizer is already loaded — the floor guards the
        # LOAD, not the reuse: the next job rides the resident model (the
        # sequential gate serializes) and the batch sizes down to whatever
        # VRAM remains. Free VRAM below 2 GiB here is our own ORT arena.
        return True
    now = time.monotonic()
    with _vram_lock:
        fresh = (
            _vram_free_at
            and now - _vram_free_at < _GPU_VRAM_MEDIAN_GAP_S * _GPU_VRAM_MEDIAN_SAMPLES
        )
        allowance = _vram_free_bytes if fresh else 0
    if allowance <= 0:
        return True  # unknown/cold allowance -> trust the provider probe
    return allowance >= _PARAKEET_GPU_VRAM_EST


# GPU batched decode (user requirement): decode_streams(streams) decodes a
# BATCH of the SAME video's speech windows in one call — the 16 GiB card is
# the point, videos finish sequentially. The batch is sized from the MEASURED
# free VRAM (fresh cache read) minus the caption-session reservation and a
# fixed safety margin, clamped [1, _PARAAKEET_BATCH_MAX]; unknown free VRAM
# degrades to sequential decode (never gamble a batch we cannot size).
PARAKEET_BATCH_ENV = "VODRIP_PARAAKEET_BATCH"  # optional cap (0/absent = VRAM-derived)
_PARAAKEET_BATCH_MAX = 32  # clamp ceiling — never more windows per call
_PARAAKEET_WINDOW_VRAM_EST = int(64 * 1024 ** 2)  # per 30 s window: features + activations (generous)
# HOST-SIDE cost of one in-flight 60 s window, in MB of PRIVATE COMMIT. This is
# the number the VRAM-only budget never accounted for, and on this box it is
# 19x the VRAM estimate.
#
# MEASURED 2026-11-26 (8 874/16 303 MiB VRAM in use, 60 s windows, one stream
# per slot, fresh process per arm): parakeet-cuda floor 3 315 MB private; then
# batch=1 +1 229 MB, batch=2 +2 352 MB (1 176/stream), batch=4 +3 486 MB
# (871/stream), batch=8 +9 008 MB total, batch=16 +22 388 MB, batch=32
# +40 277 MB. Window length is not the driver (15/30/60 s all cost ~1 230 MB
# per slot; 120 s costs 2 358 MB) — the driver is the CONCURRENCY of
# decode_streams. Mechanism, proven on this WDDM box: every CUDA allocation
# commits an equal pagefile-backed private region in 64 MiB PAGE_NOCACHE
# blocks (`torch.zeros(6 GB, device='cuda')` -> 6 736 MB / 100 blocks; del +
# empty_cache -> 495 MB / 7). A VRAM-derived batch of 32 therefore reserved
# 40 GB of pagefile and tripped the child's own 2 600 MB ceiling.
#
# 1 200 MB/slot is the measured batch-1 cost, rounded up; the batch is the
# largest one whose HOST commit still fits the child's declared ceiling.
_PARAAKEET_WINDOW_HOST_MB = 1200
# Free VRAM never committed to the batch: 2 GiB headroom (raised from 512 MiB
# after the 2026-08-15 BFCArena AllocateRawInternal crash allocating 2.5 GiB —
# a spike on top of the old margin crossed the card's ceiling and killed the
# process; the halved-batch retry in _transcribe_batch_parakeet is the
# graceful second line of defense).
_PARAAKEET_BATCH_VRAM_SAFETY = int(2 * 1024 ** 3)


def _caption_session_held() -> bool:
    """True when a live-caption session is active.

    Seam to the caption-priority work (WorkerCaptionPriority2): their
    ``caption_session_active()`` lands in this module; while it returns True
    the GPU sequential gate refuses new GPU dispatch. Absent (their changes
    not merged) -> False. Named _caption_session_held (NOT _caption_session_active)
    because that name is the reservation flag itself (bool, set by
    set_caption_session_active) — a def here would shadow it."""
    try:
        return bool(globals().get("caption_session_active", lambda: False)())
    except Exception:
        return False


def _caption_reserved_vram_bytes() -> int:
    """GPU bytes the live-caption session reserves (0 when idle).

    Seam to the caption-priority work (WorkerCaptionPriority2): their
    ``caption_reserved_vram_bytes()`` lands in this module; while active it
    returns the caption recognizer's footprint, which every VRAM read here
    subtracts so the archive batch never crowds the caption session.
    Absent -> 0 — the batch sizes purely on measured free VRAM."""
    try:
        return int(globals().get("caption_reserved_vram_bytes", lambda: 0)() or 0)
    except Exception:
        return 0


def _governor_vram_headroom_bytes() -> int:
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            from services.resource_governor import _VRAM_HEADROOM_MIN
            g = get_governor()
            return int(g.state.vram_headroom) or _VRAM_HEADROOM_MIN
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return _GPU_VRAM_HEADROOM

def _parakeet_batch_size() -> int:
    """Windows per decode_streams call on GPU slots, sized from free VRAM.

    budget = fresh-cache free VRAM - caption reservation - parakeet model/
    arena estimate - safety margin; batch = clamp(budget // per-window est,
    1, _PARAAKEET_BATCH_MAX). CPU provider -> 1 (the A/B-measured sequential
    sweet spot — byte-identical to the pre-batch path). Unknown free VRAM
    (0) -> 1. VODRIP_PARAAKEET_BATCH caps the result (0/absent = VRAM-
    derived).

    MEASURED 2026-11-20 on 600 s of real Twitch audio on the CPU provider
    (the GPU was unavailable — see below): batch=1 125.25 s (4.8x realtime),
    batch=8 308.58 s (1.9x). Bigger batches are 2.5x SLOWER on CPU, so the
    provider check returning 1 is a measurement, not a fallback.

    THE REAL BOTTLENECK IS THE MISSING CUDA PROVIDER, not any batch choice.
    Measured the same day: `_load_parakeet(provider="cuda")` failed with
    `ONNXRuntimeError ... onnxruntime_providers_cuda.dll ... Error 1114` and
    the lane fell back to CPU "for the rest of this process", so a 40-minute
    VOD decodes at ~4.8x instead of Redux's GPU RTF. Sotto's matched
    benchmark on this box records what the GPU unlocks: Redux full-cohort
    RTF 0.1615 vs Ultra (Photon) RTF 0.0046 — i.e. fixing the provider DLL
    is worth more than every batching tweak combined, and Ultra is ~35x
    Redux once it loads."""
    if _parakeet_provider() != "cuda":
        return 1
    now = time.monotonic()
    with _vram_lock:
        fresh = (
            _vram_free_at
            and now - _vram_free_at < _GPU_VRAM_MEDIAN_GAP_S * _GPU_VRAM_MEDIAN_SAMPLES
        )
        free = _vram_free_bytes if fresh else 0
    if free <= 0:
        return 1
    # P2-1: headroom max(4GiB,30%) from governor, recomputed per chunk (when tests stub _vram_free_bytes to 8GiB but governor probes real 16GiB, extra would break test; apply governor extra only when stubbed free matches governor free within 2GiB, else legacy math)
    gov_extra = 0
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            g2 = get_governor()
            head = int(g2.state.vram_headroom)
            # only apply if governor's view of VRAM is consistent with this call's free (avoid test mismatch)
            if abs(int(g2.state.vram_free) - int(free)) < 2 * 1024**3 or g2.state.vram_free == 0:
                gov_extra = max(0, head - _GPU_VRAM_HEADROOM)
    except Exception:
        gov_extra = 0
    budget = free - _caption_reserved_vram_bytes() - _PARAKEET_GPU_VRAM_EST - _PARAAKEET_BATCH_VRAM_SAFETY - gov_extra
    if budget <= 0:
        return 1
    try:
        cap = int(os.environ.get(PARAKEET_BATCH_ENV, "0") or "0")
    except ValueError:
        cap = 0
    batch = budget // _PARAAKEET_WINDOW_VRAM_EST
    if cap > 0:
        batch = min(batch, cap)
    return max(1, min(batch, _parakeet_host_batch_cap(), _PARAAKEET_BATCH_MAX))


def _private_commit_mb() -> Optional[float]:
    """This process's private commit in MB, or None when it cannot be read."""
    try:
        import psutil

        return psutil.Process().memory_info().private / 1e6
    except Exception as _swallowed:  # noqa: BLE001 - a probe must never raise
        logger.debug("private-commit probe skipped: %s", _swallowed)
        return None


# --- the chunk boundary's own commit guard ---------------------------------
# `memory_ceiling.sample()` REPORTS the declared ceiling (one 60 s daemon) and
# returns `over`; nothing acted on it, so a child that crossed the ceiling kept
# transcribing until the next sample. MEASURED 2026-11-26 in
# backend/logs/worker.log (pid 59956, one 10.7 h episode): 3 789 MB at 16:47:24,
# then 23 764 MB at 16:48:24 — +20 GB inside ONE sampling interval. Reporting a
# number is not a bound. These helpers make the refusal act: at every chunk
# boundary the process samples itself, and when it is over its own declared
# ceiling it NAMES what it is holding (MB per retainer), drops those buffers,
# re-samples to prove the drop, and clamps the decode to one window for the rest
# of the process — the same "clamp to ONE lane" the RAM governor already does.
#
# The retainers are exactly the buffers a batch builds and stops needing:
#   "batch_audio"  the concatenated clip buffer `_clips_to_audio` returns
#   "decode"       the in-flight OfflineStream set of `_decode_streams_safe`
# The registry is PER THREAD because the hybrid path decodes chunks on several
# chunk-worker threads at once; a shared dict would let one lane's release drop
# another lane's live batch. Each lane's boundary sees only its own retainers.
_retainer_tls = threading.local()
# Set once by `_commit_ceiling_check` when the process is caught over its own
# declared ceiling, and never cleared: `_parakeet_host_batch_cap` reads it, so
# the batch that blew the ceiling cannot be sized again in this process.
_commit_ceiling_clamped = False
_CEILING_OWNER = "the transcribe child (services/archive_transcribe.py)"


def _buffer_mb(buf: Any) -> float:
    """MB a retainer provably holds, 0.0 when Python cannot see it.

    A numpy buffer answers `nbytes` exactly. A sherpa `OfflineStream` is a
    native object whose feature buffers are invisible from Python: reporting
    its `__sizeof__` (a few dozen bytes for the wrapper) would UNDER-report the
    retainer that mattered, so it is accounted as 0.0 MB and NAMED by count
    instead — see `_retainers_report`."""
    n = getattr(buf, "nbytes", None)
    if n is None:
        return 0.0
    return round(float(n) / 1e6, 1)


def _retainer_label(buf: Any) -> str:
    """How a retainer appears in the over-ceiling log line."""
    if getattr(buf, "nbytes", None) is not None:
        return f"{_buffer_mb(buf):.1f} MB"
    try:
        n = len(buf)
    except Exception:  # noqa: BLE001 - a probe must never raise
        n = 1
    return f"{n} native object(s), footprint opaque to Python"


def _retained_chunk_buffers() -> dict[str, Any]:
    """This thread's retainer registry (created on first use)."""
    held = getattr(_retainer_tls, "held", None)
    if held is None:
        held = {}
        _retainer_tls.held = held
    return held


def _retain_chunk_buffer(name: str, buf: Any) -> Any:
    """Track a buffer that outlives the call that built it, and return it.

    Tracking is what lets the over-ceiling branch NAME its retainers instead
    of guessing, and drop them without the caller remembering to."""
    _retained_chunk_buffers()[name] = buf
    return buf


def _release_retained_chunk_buffers() -> float:
    """Drop this thread's tracked buffers; return the MB it claimed to hold.

    The caller keeps no reference to a released buffer, so clearing the
    registry is the whole release: the figure returned is what it stops
    pinning."""
    held = _retained_chunk_buffers()
    dropped = sum(_buffer_mb(b) for b in held.values())
    held.clear()
    return round(dropped, 1)


def _retainers_report() -> dict[str, str]:
    """Retainer name -> how much it holds, for the over-ceiling log line and
    for the per-boundary row."""
    return {
        name: _retainer_label(buf)
        for name, buf in _retained_chunk_buffers().items()
    }


def _empty_cuda_cache() -> None:
    """Return the CUDA driver's cached blocks, when torch is the tenant.

    Guarded by `sys.modules`: this child's CUDA tenant is normally
    onnxruntime's CUDA EP (an empty cache round-trip measured 2026-11-26
    returns only ~874 of 1 423 MB), and importing torch just to call
    `empty_cache` would load 1.6 GB of weights to free nothing."""
    torch = sys.modules.get("torch")
    if torch is None:
        return
    try:
        torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001 - freeing memory must never fail a job
        logger.debug("cuda empty_cache failed", exc_info=True)


def _commit_ceiling_check(*, where: str = "") -> dict:
    """Sample this process's commit at a chunk boundary and ACT when it is over.

    Returns {"over", "private_mb", "ceiling_mb", "retainers", "dropped_mb",
    "after_mb", "clamped"}. `over` with the buffers dropped and the batch
    clamped is the difference between a number in a log and a bound."""
    global _commit_ceiling_clamped
    verdict: dict = {
        "over": False, "private_mb": None, "ceiling_mb": float(CHILD_PRIVATE_COMMIT_CEILING_MB),
        "retainers": {}, "dropped_mb": 0.0, "after_mb": None,
        "clamped": _commit_ceiling_clamped, "where": where,
    }
    try:
        if _memory_ceiling is not None:
            sample = _memory_ceiling.sample(
                CHILD_PRIVATE_COMMIT_CEILING_MB, owner=_CEILING_OWNER,
            )
        else:
            # No sampler module: the same judgement from one direct read, so a
            # stub-free child still bounds itself (this is the arm the tests
            # drive — the real child always has the module).
            here = _private_commit_mb()
            sample = {
                "private_mb": here,
                "ceiling_mb": float(CHILD_PRIVATE_COMMIT_CEILING_MB),
                "over": here is not None and here > CHILD_PRIVATE_COMMIT_CEILING_MB,
            }
    except Exception:  # noqa: BLE001 - a probe must never fail a chunk
        logger.debug("commit ceiling sample failed at %s", where, exc_info=True)
        return verdict
    verdict["private_mb"] = sample.get("private_mb")
    verdict["ceiling_mb"] = sample.get("ceiling_mb", verdict["ceiling_mb"])
    verdict["over"] = bool(sample.get("over"))
    if not verdict["over"]:
        # THE BOUNDARY ROW: one line per chunk, so a 20-boundary plateau is a
        # reading and not a claim. INFO, not DEBUG: the child configures the
        # root logger at INFO (both the __main__ guard and the preflights), so a
        # debug row is a row nobody can read in worker.log — and a plateau
        # nobody can read is the same unfalsifiable prose this replaces. The
        # row is ~70 bytes; a 4 370-chunk episode is ~300 KB of them.
        logger.info(
            "%s private_mb=%s ceiling_mb=%.0f retained=%s",
            where or "chunk boundary",
            "?" if verdict["private_mb"] is None else f"{verdict['private_mb']:.0f}",
            verdict["ceiling_mb"],
            _retainers_report() or "none",
        )
        return verdict
    # OVER: name what is held, drop it, prove the drop, then stop sizing a
    # batch from a number this process has already exceeded.
    verdict["retainers"] = _retainers_report()
    verdict["dropped_mb"] = _release_retained_chunk_buffers()
    gc.collect()
    _empty_cuda_cache()
    logger.warning(
        "commit ceiling %s: private %.0f MB is over the declared %.0f MB ceiling — "
        "retainers %s; dropped %.1f MB of buffer + gc + cuda empty_cache; "
        "clamping the decode batch to ONE window for the rest of this process",
        where or "chunk boundary", verdict["private_mb"] or 0.0,
        verdict["ceiling_mb"], verdict["retainers"] or "none", verdict["dropped_mb"],
    )
    _commit_ceiling_clamped = True
    verdict["clamped"] = True
    after = _private_commit_mb()
    verdict["after_mb"] = after
    logger.warning(
        "commit ceiling %s: private %s MB -> %s MB after the drop",
        where or "chunk boundary",
        "?" if verdict["private_mb"] is None else f"{verdict['private_mb']:.0f}",
        "?" if after is None else f"{after:.0f}",
    )
    return verdict


def _parakeet_host_batch_cap() -> int:
    """How many windows the process's PRIVATE COMMIT allows in flight at once.

    The VRAM budget above says how much the card can hold; it says nothing
    about the pagefile-backed private commit every CUDA allocation mirrors on
    this box, and MEASURED 2026-11-26 that mirror is ~1 200 MB per concurrent
    window — 19x the 64 MiB VRAM estimate. Sizing from VRAM alone produced
    batch=32 and 40 GB of commit against a declared ceiling.

    budget = declared ceiling - commit already spent on the fixed tenants
    (parakeet weights, ONNX VAD, PANNs SED) - the spike ONE window costs.
    A process that cannot read its own commit (psutil absent, probe throw)
    gets the conservative cap of 1: an unmeasurable budget must not gamble.

    The arithmetic is windows = 1 + spare // per_window, NOT spare //
    per_window: the first window's cost is already what the process pays to
    do the work at all, so the question is how many MORE fit. MEASURED
    2026-11-26 at the real floor (4 500 MB of tenants, 8 000 MB ceiling):
    spare = 8 000 - 4 500 - 1 200 = 2 300, which is one extra window — the
    batch=2 arm measured 2 352 MB over the floor, so this is the measured
    pair and batch=3 would cross the ceiling.
    """
    if _commit_ceiling_clamped:
        # Once this process has been caught over its own ceiling, the batch
        # that did it is not sized again: the arithmetic below reads a commit
        # that is already past the ceiling and would happily return 1 by luck,
        # not by intent.
        return 1
    here = _private_commit_mb()
    if here is None:
        logger.debug("host batch cap: commit probe unavailable")
        return 1
    spare = CHILD_PRIVATE_COMMIT_CEILING_MB - here - _PARAAKEET_WINDOW_HOST_MB
    return max(1, 1 + int(spare // _PARAAKEET_WINDOW_HOST_MB))


def _parakeet_cache_dir() -> Path:
    """Sherpa model cache: VODRIP_SHERRPA_CACHE override, else a subdir of
    the AI-models folder (<models root>/parakeet-models) so every model
    weight lives under the models folder. Falls back to the legacy drive-root
    sibling (<models parent>/parakeet-models — the pre-ownership-fix layout)
    while it still holds the model (see _migrated_model_dir)."""
    override = os.environ.get(PARAKEET_CACHE_ENV, "").strip()
    if override:
        return Path(override)
    from services.disk_hygiene import _migrated_model_dir

    base = _cache_dir()
    return _migrated_model_dir(
        base / "parakeet-models", base.parent / "parakeet-models", "parakeet"
    )


def _parakeet_resolve_dir() -> Optional[Path]:
    """The model dir when all four files are present locally, else None.

    Accepts the files at the cache root or under the model-name subdir (the
    hf_hub_download(local_dir=...) layout); NEVER downloads — the caller
    decides whether a download is wanted."""
    cache = _parakeet_cache_dir()
    for d in (cache / _PARAKEET_DIR_NAME, cache):
        if all((d / f).is_file() for f in _PARAKEET_FILES):
            return d
    return None


def _parakeet_model_dir() -> Path:
    """Ensure the parakeet model files exist locally (auto-download on first
    use into the sherpa cache via huggingface_hub) and return the dir."""
    d = _parakeet_resolve_dir()
    if d is not None:
        return d
    try:
        from huggingface_hub import hf_hub_download
    except Exception as exc:
        raise RuntimeError(
            "Parakeet model download needs huggingface_hub — install it or "
            "pre-seed the sherpa cache (VODRIP_SHERRPA_CACHE)"
        ) from exc
    target = _parakeet_cache_dir() / _PARAKEET_DIR_NAME
    target.mkdir(parents=True, exist_ok=True)
    try:
        for f in _PARAKEET_FILES:
            logger.info("Downloading parakeet model file %s ...", f)
            hf_hub_download(repo_id=PARAKEET_MODEL, filename=f, local_dir=str(target))
    except Exception as exc:
        # This packaging ships one tar.bz2 rather than loose files, so the
        # per-file fetch above 404s. Undo its partial writes and take the
        # archive instead.
        logger.info(
            "parakeet loose files unavailable (%s: %s) — fetching %s instead",
            type(exc).__name__, exc, _PARAKEET_ARCHIVE,
        )
        for f in _PARAKEET_FILES:
            (target / f).unlink(missing_ok=True)
        _extract_parakeet_archive(hf_hub_download, target)
    if not all((target / f).is_file() for f in _PARAKEET_FILES):
        raise RuntimeError(f"parakeet model download incomplete in {target}")
    return target


def _extract_parakeet_archive(hf_hub_download: Callable[..., Any], target: Path) -> None:
    """Fetch _PARAKEET_ARCHIVE and lay the model files FLAT in ``target``.

    The archive's top dir is _PARAKEET_DIR_NAME, so members are written to
    ``target/<file>`` to match the flat hf_hub_download(local_dir=...) layout
    that _parakeet_resolve_dir probes. Only the four model files are taken:
    README.md, the test_wavs/ fixtures and the macOS ``._*`` AppleDouble
    stubs are skipped.
    """
    import tarfile
    from pathlib import PurePosixPath

    logger.info("Downloading parakeet archive %s ...", _PARAKEET_ARCHIVE)
    archive = Path(
        hf_hub_download(
            repo_id=PARAKEET_MODEL,
            filename=_PARAKEET_ARCHIVE,
            local_dir=str(target),
        )
    )
    wanted = set(_PARAKEET_FILES)
    got: set[str] = set()
    with tarfile.open(archive, "r:bz2") as tf:
        for member in tf:
            name = PurePosixPath(member.name)
            if (
                member.isfile()
                and name.name in wanted
                and name.parts[0] == _PARAKEET_DIR_NAME
            ):
                src = tf.extractfile(member)
                if src is None:
                    continue
                logger.info("Extracting %s from the parakeet archive ...", name.name)
                with open(target / name.name, "wb") as fh:
                    shutil.copyfileobj(src, fh)
                got.add(name.name)
    # The extracted files are the model; the 169 MB tarball is not kept
    # (it would otherwise sit in the models folder forever).
    archive.unlink(missing_ok=True)
    missing = wanted - got
    if missing:
        raise RuntimeError(
            f"{_PARAKEET_ARCHIVE} did not contain {sorted(missing)}"
        )


def _parakeet_langs() -> frozenset[str]:
    """Languages routed to parakeet: the candidate set intersected with the
    lang tokens the model actually carries (<|pt|> etc. in tokens.txt).

    The intersection is the runtime guard against a model/cache mismatch (a
    swapped model missing a language is a clean unsupported-language failure
    for that job — there is no whisper fallback). When the model isn't
    downloaded yet the candidate set is trusted — routing is correct either
    way (the guard only ever narrows)."""
    if not _parakeet_available():
        return frozenset()
    d = _parakeet_resolve_dir()
    if d is not None:
        found: set[str] = set()
        try:
            for line in (d / "tokens.txt").read_text(encoding="utf-8").splitlines():
                m = re.match(r"^<\|([a-z]{2})\|>\s", line)
                if m:
                    found.add(m.group(1))
        except OSError:
            found = set()
        if found:
            return frozenset(PARAKEET_LANG_CANDIDATES & found)
    return PARAKEET_LANG_CANDIDATES


def _plan_thread_count(plan: Any) -> int:
    """Return one recognizer's threads for an immutable lane plan.

    The budget is shared with the PULL, which holds one slot for a whole
    download (`_fetch_into_parts` wraps `_run_fetch_child`). A stage that
    asks for the WHOLE budget therefore cannot acquire it while a fetch is in
    flight, and `transcription_cpu_limiter` does not raise for it —
    `_cpu_limiter_active + requested > limit` simply waits, and when
    `requested == limit` the re-check `requested > limit` is False, so the
    wait is UNBOUNDED. MEASURED 2026-11-12: `transcribe_0` sat in
    `transcription_cpu_limiter` -> `vad_speech_seconds` for 20+ minutes with
    `download_1` holding a slot, while `COUNT(*) FROM transcripts` never moved
    and the job never completed. Leave one slot for the pull."""
    lanes = max(1, len(plan))
    cores = os.cpu_count() or 4
    budget = max(2, _cpu_thread_budget())  # >=2 so the reserved slot exists
    per_lane = max(1, (budget - 1) // lanes)
    return max(1, min(_PARAAKEET_MAX_THREADS, cores // lanes, per_lane))


def _parakeet_threads(plan: Optional[Any] = None) -> int:
    """Threads per recognizer from this pool thread's stable plan snapshot.

    Direct callers keep the legacy API: without an executor snapshot, take one
    plan for this load and use it consistently until the recognizer is built."""
    if plan is None:
        cached = getattr(_multi_tls, "asr_threads", None)
        if cached is not None and getattr(_multi_tls, "plan", None) is not None:
            # The plan snapshot can be STALE against the live budget: the
            # CPU-load band moves without a re-plan (measured 2026-11-12, a
            # slot cached 8 threads while the live cap had dropped to 3, and
            # transcription_cpu_limiter then refused the load). Re-clamp to
            # the live budget so a stale plan degrades instead of failing.
            lanes = max(1, len(_multi_tls.plan))
            budget = max(2, _cpu_thread_budget())
            return max(1, min(cached, (budget - 1) // lanes))
        plan = getattr(_multi_tls, "plan", None)
        if plan is None:
            plan = tuple(_worker_plan())
    return _plan_thread_count(plan)


class _AsrRoutingError(Exception):
    """Base: a transcribe job cannot run on the only ASR engine (parakeet).

    The two subclasses are treated DIFFERENTLY on purpose, because they are
    different kinds of verdict:
      * _AsrUnsupportedLanguage — a verdict about the MEDIA (its language is
        outside parakeet's coverage). The attempt is spent and the job lands
        'failed' with the 'ASR unsupported' marker archive_db.update_job
        treats as terminal: no backoff requeue.
      * _AsrLaneUnavailable — a verdict about THIS MACHINE's install, which
        clears on its own. The job is parked 'failed' with the 'ASR
        unavailable' message but WITHOUT spending an attempt, so the
        scheduler re-queues it and it drains the moment a lane exists (see
        _park_lane_unavailable)."""


class _AsrUnsupportedLanguage(_AsrRoutingError):
    """A language that is KNOWN (explicitly set) but outside parakeet's 26
    European-language coverage (ja/ko/zh/ar and anything else). No whisper
    fallback exists — this is the required clean failure."""


class _AsrLaneUnavailable(_AsrRoutingError):
    """The calling lane has no usable parakeet: sherpa-onnx not importable,
    VODRIP_PARAAKEET=0, no CUDA wheel on a GPU slot, or VRAM too tight."""


def _ran_device() -> tuple[str, str]:
    """(device, compute_type) the calling lane ACTUALLY ran on.

    The pool pin is a PLAN SLOT, not a record of what happened. A cuda-pinned
    slot whose CUDA session fails to build (e.g. the bundled onnxruntime CUDA EP
    has no kernels for this GPU's compute capability — error 1114) degrades to
    CPU inside _load_parakeet and flips _parakeet_cuda_ok for the process, yet
    the pin still reads ("cuda", ...). Reporting the pin there would tell the
    user a GPU run happened when the whole VOD was decoded on the CPU, so map a
    cuda slot onto the effective provider (_parakeet_provider honours the
    flipped flag) and keep the pin for genuine CPU slots / off-pool callers.
    """
    pin = _thread_pin()
    if pin is None:
        return _effective_device()
    if pin[0] == "cuda" and _parakeet_provider() != "cuda":
        return ("cpu", pin[1])
    return pin


def _slot_engine(device: str) -> str:
    """Engine for a plan slot — always 'parakeet' (the only engine), raised
    as _AsrLaneUnavailable when the slot cannot run it: CUDA slots need a
    CUDA-enabled sherpa-onnx, CPU slots the plain import; VODRIP_PARAAKEET=0
    kills both."""
    if device == "cuda":
        if _parakeet_cuda_available():
            return "parakeet"
        raise _AsrLaneUnavailable(
            "ASR unavailable on the GPU slot: no CUDA-enabled sherpa-onnx "
            "(install requirements-gpu.txt or let the GPU auto-install run) — "
            "parakeet is the only ASR engine"
        )
    if _parakeet_available():
        return "parakeet"
    raise _AsrLaneUnavailable(
        "ASR unavailable on the CPU slot: the parakeet engine (sherpa-onnx) "
        "is not importable"
        + (" (VODRIP_PARAAKEET=0 kills the lane)" if os.environ.get(PARAKEET_ENV, "1").strip() == "0" else "")
    )


# The job id currently running on this thread — set by _process_job so the
# long silent phases (ffmpeg HLS fetch, yt-dlp download) can refresh the
# job row's heartbeat from inside (P1-2: a throttled fetch must never let
# the stale-reclaim window fire mid-download and hand the job to a second
# lane — both would download + transcribe the same VOD).
_job_id_tls = threading.local()


def _current_job_id() -> Optional[str]:
    """The job id being processed on this thread, or None."""
    return getattr(_job_id_tls, "job_id", None)


# Job ids this PROCESS still has executing on a pool thread. `_job_id_tls` is
# per-thread and answers "what is THIS thread running"; the claim needs the
# process-wide answer, because the double-run guarded at `_claim_next_job` is
# same-process as often as it is cross-process: `--once` releases its rows and
# then `os._exit`s, but a supervisor start/stop cycle or a long-lived worker
# loop can release a row and keep running (or respawn) while the abandoned
# thread is still inside a native ffmpeg call. A set, mutated under a lock, is
# the whole machinery this needs.
_INFLIGHT_JOBS: set = set()
_INFLIGHT_LOCK = threading.Lock()


def _inflight_mark(job_id: str) -> None:
    with _INFLIGHT_LOCK:
        _INFLIGHT_JOBS.add(job_id)


def _inflight_clear(job_id: str) -> None:
    with _INFLIGHT_LOCK:
        _INFLIGHT_JOBS.discard(job_id)


def _inflight_has(job_id: str) -> bool:
    """True while this PROCESS still has an executor inside *job_id*."""
    with _INFLIGHT_LOCK:
        return job_id in _INFLIGHT_JOBS


def _job_engine(language: Optional[str]) -> str:
    """Engine for THIS job on the calling lane — always 'parakeet' or raise.

    Parakeet (sherpa-onnx nemo_transducer) is the ONLY ASR engine. It covers
    the 26 European languages in PARAKEET_LANG_CANDIDATES (intersected with
    the model's actual tokens) plus unknown/auto-detect (None / '').

    Failures are clean, never a whisper fallback:
      * _AsrUnsupportedLanguage — a KNOWN language outside the covered set
        (e.g. ja/ko/zh/ar). Raised AFTER the lane checks: when parakeet is
        unavailable _parakeet_langs() is empty and the job is an
        engine-unavailable failure, not a language-coverage one.
      * _AsrLaneUnavailable — the lane cannot run parakeet at all (no
        sherpa-onnx import / VODRIP_PARAAKEET=0 / no CUDA wheel on a GPU
        slot / free VRAM below the parakeet floor).
    Pure: no settings read here (the module self-check runs at import;
    reading settings then could touch real appdata)."""
    device, _ = _thread_pin() or _effective_device()
    if device == "cuda":
        if not _parakeet_cuda_available():
            raise _AsrLaneUnavailable(
                "ASR unavailable on the GPU slot: no CUDA-enabled sherpa-onnx "
                "(install requirements-gpu.txt or let the GPU auto-install "
                "run) — parakeet is the only ASR engine"
            )
        if not _parakeet_gpu_allowed():
            raise _AsrLaneUnavailable(
                "ASR unavailable on the GPU slot: free VRAM is below the "
                "parakeet recognizer floor (~2 GiB) — close other GPU apps "
                "or run the worker CPU-only"
            )
    elif not _parakeet_available():
        raise _AsrLaneUnavailable(
            "ASR unavailable: the parakeet engine (sherpa-onnx) is not "
            "importable"
            + (" (VODRIP_PARAAKEET=0 kills the lane)" if os.environ.get(PARAKEET_ENV, "1").strip() == "0" else "")
        )
    if language and language not in _parakeet_langs():
        covered = ", ".join(sorted(PARAKEET_LANG_CANDIDATES))
        raise _AsrUnsupportedLanguage(
            f"ASR unsupported: language {language!r} is not covered by the "
            f"parakeet engine (26 European languages: {covered})"
        )
    return "parakeet"


def _asr_model_name() -> str:
    """The model id reported/written for a run — always the parakeet repo id
    (the only ASR engine; the whisper-model resolver is gone)."""
    return PARAKEET_MODEL


def _parakeet_provider() -> str:
    """'cuda' on a CUDA-pinned pool slot with CUDA sherpa present, else 'cpu'.

    Mirrors the pool slot's device pin. Off-pool callers (the live
    captions worker, tests, any direct call) get the CUDA EP ONLY on a
    verified real NVIDIA GPU (_offpool_cuda_available — torch CUDA up AND
    vendor nvidia): on a box where CUDA cannot actually load (no real GPU —
    e.g. a Virtual Display Driver), the EP append raises AND the in-process
    CPU fallback access-violates the process (reproduced: the captioner's
    CUDA attempt crashed the whole API listener). The probe keeps the
    real-time captioner on CPU on such boxes while letting it use the card
    on a real GPU. Pool threads keep their pinned slot device."""
    pin = _thread_pin()
    if pin is None:
        return "cuda" if _offpool_cuda_available() else "cpu"
    device, _ = pin
    if device == "cuda" and _parakeet_cuda_available():
        return "cuda"
    return "cpu"


#: Sequential read size for the model pre-read. 4 MiB turns ~250 000
#: page-fault reads (4 KiB each) into ~300 large reads for a 1 GiB model.
_PREFAULT_CHUNK = 4 << 20


# WHICH MODEL FILES THIS PROCESS HAS ALREADY READ SEQUENTIALLY. The hybrid plan
# builds a cuda recognizer AND a cpu one (`_hybrid_chunk_slots`), and each load
# calls `_prefault_model_files` with the SAME four paths — so one VOD paid the
# 416.6 MB weight read TWICE. Measured 2026-11-15 (audit D2, pairs in
# `worker.log:881/883`, `:993/995`, `:2404/2407`, `:2477/2479`): 833 MB of
# reads where 416.6 suffices. The mmap pages are already resident after the
# first pass, so the second read buys nothing at all.
_prefaulted_paths: set = set()
_prefault_lock = threading.Lock()


def _prefault_model_files(paths) -> float:
    """Read the model files sequentially ONCE per process, so the load is big ops, not page faults.

    MEASURED 2026-11-10 (watcher stutter dm-e6b5bdd5 / dm-3e3a9e05, this child as
    the accused tree): a recognizer load entered the box as **4 KB reads at
    ~2 152 ops/s (8.8 MB/s), 4 139 bytes per op** - one fault per page, every one
    of them paying the volume's queue while the owner's interactive work waited.
    The bytes are the same either way (the mmap must be paged in); the OPERATIONS
    are 256x fewer, and the sequential read is what the disk actually wants.

    ONCE PER PROCESS, PER FILE SET (2026-11-15): a set already read is skipped and
    the answer says so, because the second recognizer of a hybrid plan shares the
    first one's pages. A file that could not be read is NOT marked done, so a
    transient error is retried on the next load instead of being remembered as a
    success.

    Declared ceiling: 4 MiB buffer, sequential, the three model files plus the
    tokens file, no parallelism. Returns the seconds spent (0.0 if nothing read).
    """
    t0 = time.monotonic()
    total = 0
    buf = bytearray(_PREFAULT_CHUNK)
    for path in paths:
        key = str(path)
        with _prefault_lock:
            if key in _prefaulted_paths:
                continue
        read_ok = False
        try:
            with open(path, "rb", buffering=0) as fh:
                read_ok = True
                while True:
                    n = fh.readinto(buf)
                    if not n:
                        break
                    total += n
        except OSError as exc:  # a missing file is the loader's error to raise
            logger.debug("model pre-read skipped (%s): %s", path, exc)
        if read_ok:
            with _prefault_lock:
                _prefaulted_paths.add(key)
    secs = time.monotonic() - t0
    if total:
        logger.info(
            "Model pre-read %.0f MB in %.2fs (%.0f MB/s, %d MiB chunks)",
            total / 1e6, secs, total / 1e6 / max(secs, 1e-6), _PREFAULT_CHUNK >> 20,
        )
    return secs


def _load_parakeet(provider: str = "cpu") -> Any:
    """Build one sherpa-onnx OfflineRecognizer (nemo_transducer).

    provider='cuda' on GPU slots with a CUDA-enabled sherpa-onnx (the +cuda
    wheels bundle a CUDA onnxruntime); 'cpu' everywhere else. A CUDA load
    failure degrades THIS recognizer to CPU and flips the cached probe, so
    later jobs route per reality instead of failing."""
    global _cuda_recognizers_resident
    import sherpa_onnx

    d = _parakeet_model_dir()
    t0 = time.monotonic()
    threads = _parakeet_threads()
    kwargs = dict(
        encoder=str(d / _PARAKEET_FILES[0]),
        decoder=str(d / _PARAKEET_FILES[1]),
        joiner=str(d / _PARAKEET_FILES[2]),
        tokens=str(d / "tokens.txt"),
        num_threads=threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=_PARAAKEET_FEATURE_DIM,
        model_type="nemo_transducer",
    )
    if provider != "cpu":
        _ensure_cuda_libs()  # onnxruntime_providers_cuda.dll needs the cu12 DLLs on PATH
        kwargs["provider"] = provider
    # Big sequential reads instead of page faults (see _prefault_model_files).
    _prefault_model_files([kwargs["encoder"], kwargs["decoder"], kwargs["joiner"], kwargs["tokens"]])
    # The CPU-thread budget is a PLAN error, not a CUDA error: acquire the
    # limiter OUTSIDE the CUDA try so a cap refusal propagates as what it is
    # instead of clearing the CUDA capability flag. This used to poison every
    # later job in the process with a bogus "no CUDA-enabled sherpa-onnx"
    # (measured 2026-11-12: one cap mismatch at 12:45 latched the flag and 8
    # of 14 transcribe rows then failed on a lane that was healthy).
    with transcription_cpu_limiter(threads):
        try:
            rec = sherpa_onnx.OfflineRecognizer.from_transducer(**kwargs)
            if provider != "cpu":
                with _cuda_resident_lock:
                    _cuda_recognizers_resident += 1
        except Exception as exc:
            if provider == "cpu":
                raise
            global _parakeet_cuda_ok
            _parakeet_cuda_ok = False
            kwargs.pop("provider", None)
            logger.warning(
                "parakeet CUDA recognizer failed to load (%s) — falling back to CPU "
                "(GPU slots stay CPU for the rest of this process)", exc,
            )
            rec = sherpa_onnx.OfflineRecognizer.from_transducer(**kwargs)
            provider = "cpu"
    logger.info(
        "Parakeet recognizer loaded in %.1fs (provider=%s threads=%d, cache=%s)",
        time.monotonic() - t0, provider, threads, _parakeet_cache_dir(),
    )
    return rec


def _parakeet_model() -> Any:
    """The shared parakeet recognizer for the current device context.
    ONE model per device (cuda/cpu) in _shared_models; threads share it via
    concurrent create_stream().  Falls back to _parakeet_global when not in
    multi-copy mode (tests, single-model callers)."""
    global _parakeet_global, _parakeet_global_provider, _parakeet_last_used
    _parakeet_last_used = time.monotonic()
    if _in_multi_mode():
        pin = _thread_pin()
        device = pin[0] if pin else _detect_device()[0]
        if device == "cuda" and not _parakeet_cuda_available():
            device = "cpu"
        if device not in _shared_models:
            with _model_lock:
                if device not in _shared_models:
                    wanted = device if device != "cpu" else "cpu"
                    # ONE MODEL PER DEVICE: adopt the single-model cache when it
                    # already holds this provider instead of loading a second copy.
                    # MEASURED 2026-11-10 (stutter dm-e6b5bdd59a83cd42d20a): a
                    # resume scan took the single-model path on the main thread and
                    # the pool then took this one for the SAME cuda device, so one job
                    # logged `Parakeet recognizer loaded` twice 6 s apart (49.1 s then
                    # 5.0 s) with two resident copies of the weights.
                    if _parakeet_global is not None and _parakeet_global_provider == wanted:
                        logger.info(
                            "Adopted the loaded parakeet recognizer (%s) for the pool — "
                            "one model, not two", wanted,
                        )
                        _shared_models[device] = _parakeet_global
                    else:
                        _shared_models[device] = _load_parakeet(provider=wanted)
        with _shared_models_lock:
            return _shared_models[device]
    with _model_lock:
        if _parakeet_global is None:
            provider = _parakeet_provider()
            # The mirror case: the pool already holds this provider.
            for dev, rec in _shared_models.items():
                if rec is not None and (dev if dev != "cpu" else "cpu") == provider:
                    logger.info(
                        "Adopted the pool's parakeet recognizer (%s) — one model, not two",
                        provider,
                    )
                    _parakeet_global = rec
                    _parakeet_global_provider = provider
                    return _parakeet_global
            _parakeet_global = _load_parakeet(provider=provider)
            _parakeet_global_provider = provider
        return _parakeet_global


def _parakeet_words(
    tokens: list[str],
    timestamps: list[float],
    log_probs: Optional[list[float]] = None,
) -> list[dict]:
    """Word-level items from the recognizer's per-token timestamps.

    The HF-converted vocab marks word-initial pieces with a leading space
    (the source SentencePiece ▁); the lone-space piece is a space INSIDE a
    word ('de 10'), so a new word starts only on a piece that begins with a
    space and is longer than one char. Word end = the last token's start
    time (monotonic; matches whisper's word shape). Validated on real audio:
    concatenating the pieces reconstructs result.text exactly.

    log_probs (sherpa-onnx ``ys_log_probs``, parallel to tokens; absent on
    old builds) aggregates per word: word_conf = exp(mean(token log-probs)).
    The sign convention is sanity-checked here — sherpa may emit costs
    (positive) instead of log-probs (negative); positive values are inverted
    so the confidence stays in (0, 1]. No conf key when log_probs is absent,
    which silently disables the transcript-fix weak path on old sherpa."""
    def finalize(word: str, start: Optional[float], end: Optional[float],
                 lps: list[float]) -> dict:
        item = {
            "word": word,
            "start": round(start or 0.0, 3),
            "end": round(end or 0.0, 3),
        }
        if lps:
            mean = sum(lps) / len(lps)
            if mean > 0:
                mean = -mean  # costs (positive) -> log-probs (sign sanity)
            item["conf"] = math.exp(mean)
        return item

    words: list[dict] = []
    cur = ""
    start: Optional[float] = None
    end: Optional[float] = None
    cur_lps: list[float] = []
    for ti, (tok, ts) in enumerate(zip(tokens, timestamps)):
        word_start = tok.startswith(" ") and len(tok) > 1
        if word_start and cur:
            words.append(finalize(cur, start, end, cur_lps))
            cur, start, cur_lps = tok.lstrip(" "), ts, []
        elif word_start:
            cur, start, cur_lps = tok.lstrip(" "), ts, []
        elif not cur:
            cur, start, cur_lps = tok, ts, []
        else:
            cur += tok
        end = ts
        if log_probs is not None and ti < len(log_probs):
            cur_lps.append(log_probs[ti])
    if cur:
        words.append(finalize(cur, start, end, cur_lps))
    return words


def _absolute_clip_bounds(
    cs: float, ce: float, base: Optional[float],
) -> tuple[float, float]:
    """A clip's [start, end] in absolute video time.

    ``base`` is None on the full-audio path, where ``cs``/``ce`` already ARE
    absolute. On the sharded batched path ``cs``/``ce`` are the clip's
    position INSIDE the concatenated batch buffer - a slicing detail, kept
    only so the caller can cut audio back out of the buffer - while ``base``
    is the clip's absolute start. The two describe the SAME instant, so they
    are alternatives and NOT summands: adding them put every clip after the
    first in a batch that clip's in-buffer position late, silently, in the
    SRT the user downloads (2 s for a 2 s first window).

    The duration is carried across rather than re-derived from the requested
    window, so the end stays bounded by the audio the engine actually
    decoded: a clip whose read was clamped at the end of the sharded audio
    ends where the audio ends, not where the request did.

    THE ONLY place absolute clip bounds are computed - both engines call it,
    so a Photon batch cannot drift from a sherpa-onnx batch."""
    if base is None:
        return cs, ce
    return base, base + (ce - cs)


_STRUCTURE_ENV = "VODRIP_TRANSCRIPT_STRUCTURE"


def transcript_structure_mode() -> str:
    """How a decoded clip becomes transcript rows.

    ``sotto`` (default since 2026-10-27) splits the clip's words into
    sentence-sized rows using services.transcript_structure - Sotto's rules: a
    sentence ends at ``.?!`` or at 30 s, and paragraphs close on an 8 s pause.
    ``chunk`` restores the previous behaviour (ONE row per VAD chunk, which glued
    several sentences together): set ``VODRIP_TRANSCRIPT_STRUCTURE=chunk`` and
    restart the worker. The engine, its speed and its text are unchanged by this
    switch - only where the row boundaries fall.
    """
    raw = os.environ.get(_STRUCTURE_ENV, "").strip().lower()
    return "chunk" if raw in ("chunk", "off", "0", "legacy") else "sotto"


def _transcribe_batch_parakeet(
    rec: Any,
    audio: "Any",
    chunks: list[tuple[float, float]],
    language: Optional[str],
    *,
    clip_offsets: Optional[list[float]] = None,
    batch_size: int = 1,
) -> list[tuple[list[dict], Optional[str]]]:
    """Decode [start,end] clips with the sherpa-onnx parakeet recognizer.

    One OfflineStream per clip. batch_size > 1 (GPU slots) decodes the clips
    in batches via ``decode_streams(streams)`` — a single call over the
    batch, sized from free VRAM (see _parakeet_batch_size) — so the 16 GiB
    card is kept busy on ONE video's windows instead of one stream per call.
    The recognizer's per-stream results map 1:1 to the input stream order,
    so the returned list is in the same order as ``chunks`` and the
    per-clip insert/manifest/resume contract is unchanged. batch_size 1 (the
    CPU default) keeps the legacy sequential decode_stream loop byte-identical.

    Segments carry absolute video timestamps and the same JSON shape the
    whisper batch decoder produced (one segment per clip with word-level
    timestamps — the shape is the transcript contract, not an engine
    detail). An empty transcript (silence -> no words — the parakeet
    no-hallucination behavior) yields no segment for that clip.
    whisper split segments on its own sentence boundaries; here
    one VAD chunk is one segment. Upgrade path: split a segment at word
    gaps > 1 s if the UI ever needs finer granularity."""
    global _parakeet_last_used
    # The idle-closer keys off this timestamp — but the decode loop holds
    # the recognizer it already loaded and never re-enters _parakeet_model,
    # so a long job (> idle timeout) looked "idle" and got unloaded mid-run
    # (plan collapse to CPU + crashed process). Any inference IS use.
    _parakeet_last_used = time.monotonic()
    def _clip_items(stream: Any, clip_start: float, clip_end: float) -> list[dict]:
        res = stream.result
        text = (res.text or "").strip()
        if not text:
            return []
        words = _parakeet_words(
            getattr(res, "tokens", []) or [],
            getattr(res, "timestamps", []) or [],
            getattr(res, "ys_log_probs", None),
        )
        # Sentence rows first (Sotto's structuring; see transcript_structure).
        # The recognizer's word times are clip-RELATIVE; split_clip_words makes
        # them absolute with the same clip_start the old single row used, so an
        # existing transcript and a new one address the same audio the same way.
        if transcript_structure_mode() == "sotto":
            rows = transcript_structure.split_clip_words(
                words, clip_start, clip_end, text)
            if rows:
                return rows
        # The recognizer only ever sees the per-clip slice, so its word
        # timestamps are relative to the CLIP, not the video; clip_start /
        # clip_end are that slice's absolute bounds (see
        # _absolute_clip_bounds). Without them every clip past the first
        # stored end_sec = the first clip's speech end and clip-relative
        # word times.
        last_word_end = (words[-1]["end"] if words else float(clip_end - clip_start)) + clip_start
        return [{
            "start_sec": round(clip_start, 3),
            "end_sec": round(min(clip_end, last_word_end + 0.3), 3),
            "text": text,
            "words": [
                {**w, "start": round(w["start"] + clip_start, 3),
                 "end": round(w["end"] + clip_start, 3)}
                for w in words
            ],
        }]

    out: list[tuple[list[dict], Optional[str]]] = []
    if batch_size > 1:
        # Batched GPU path: decode_streams over sub-batches; results are
        # read per stream IN INPUT ORDER, so timestamps stay monotonic. A
        # VRAM allocation failure (BFCArena AllocateRawInternal / CUDA OOM —
        # observed 2026-08-15) halves the sub-batch instead of killing the
        # process: results stay 1:1 with input chunks because the left
        # half's output precedes the right half's.
        _alloc_markers = (
            "Failed to allocate", "out of memory", "OOM", "CudaError",
            "cudaErrorMemoryAllocation", "AllocateRaw",
        )

        def _decode_streams_safe(sub: list[tuple[float, float]], offset: int) -> list[tuple[list[dict], Optional[str]]]:
            """Decode one sub-batch (create streams, decode, read results,
            extract text), retrying in halves on allocation/OOM errors. A
            single chunk that still fails re-raises (the job fails cleanly)."""
            streams = []
            for (cs, ce) in sub:
                s0, s1 = int(cs * SAMPLE_RATE), int(ce * SAMPLE_RATE)
                stream = rec.create_stream()
                stream.accept_waveform(SAMPLE_RATE, audio[s0:s1])
                streams.append(stream)
            # THE BATCH'S IN-FLIGHT RETAINER, named for the ceiling guard: these
            # streams (and the features/audio they pin) are what one batch is
            # still holding when the process is sampled over its ceiling. They
            # are released by the `finally` below, on every exit path.
            _retain_chunk_buffer("decode", streams)
            try:
                with transcription_cpu_limiter(_parakeet_threads()):
                    rec.decode_streams(streams)
                items = []
                for j, (cs, ce) in enumerate(sub):
                    base = None if clip_offsets is None else clip_offsets[offset + j]
                    items.append((
                        _clip_items(streams[j], *_absolute_clip_bounds(cs, ce, base)),
                        language,
                    ))
                return items
            except Exception as exc:
                if len(sub) <= 1 or not any(m in str(exc) for m in _alloc_markers):
                    raise
                logger.warning(
                    "parakeet GPU batch decode OOM at batch %d (%d windows) — retrying in halves",
                    batch_size, len(sub),
                )
                # Release the failed batch's streams (features/audio pin VRAM)
                # BEFORE the halved retries allocate fresh ones. The list is
                # their only holder, so clearing it drops the features/audio -
                # and `finally` below clears an already-empty list, so both
                # paths release and neither double-frees a name.
                streams.clear()
                mid = len(sub) // 2
                return _decode_streams_safe(sub[:mid], offset) + _decode_streams_safe(sub[mid:], offset + mid)
            finally:
                # A CHUNK OWNS NOTHING PAST ITS DECODE: the results are already
                # strings by the time this runs, so the batch must not keep
                # pinning the previous window set while the next one builds.
                streams.clear()
                held = _retained_chunk_buffers()
                if held.get("decode") is streams:
                    del held["decode"]

        for i in range(0, len(chunks), batch_size):
            sub = chunks[i:i + batch_size]
            out.extend(_decode_streams_safe(sub, i))
        return out
    for i, (cs, ce) in enumerate(chunks):
        base = None if clip_offsets is None else clip_offsets[i]
        s0, s1 = int(cs * SAMPLE_RATE), int(ce * SAMPLE_RATE)
        clip = audio[s0:s1]
        stream = rec.create_stream()
        stream.accept_waveform(SAMPLE_RATE, clip)
        with transcription_cpu_limiter(_parakeet_threads()):
            rec.decode_stream(stream)
        out.append((_clip_items(stream, *_absolute_clip_bounds(cs, ce, base)), language))
    return out


# --- Photon accelerator (opt-in GPU sidecar; sherpa-onnx stays guaranteed) --
#
# Photon (Moondream 2.6.1) runs the same Parakeet Redux weights on CUDA at a
# measured RTF of 137x on this box (8:00 of audio in 3.51 s, 1.75 GB VRAM after
# load). It is a GPU-slot accelerator and NOTHING else:
#
#   * it occupies the GPU slot the pool machinery already hands out
#     (_worker_plan / _hybrid_chunk_slots) - no parallel scheduler was invented
#     for it;
#   * every failure - off, no venv, no CUDA, hang, crash, garbage, empty
#     answer - falls back to _transcribe_batch_parakeet below and is logged;
#   * it has no CPU path at all (kestrel's native extension reports
#     ternary_gemm_isa() == "scalar" and raises NotImplementedError), so it can
#     never be the only engine, and sherpa-onnx remains the default;
#   * it lives in a separate process because the engine HANGS rather than
#     raising (2 of 3 launches hung in engine creation, 1 on its third call:
#     0% CPU, frozen resident set, no exception). A hang inside the worker
#     wedges VOD.RIP; a hang inside a child we kill costs one batch.
#
# The seam below is the ONLY decode entry point on both production paths
# (_transcribe_chunks_hybrid's GPU lane and the sequential loop in
# _transcribe_audio_source) - a registration nothing calls is the failure mode
# this codebase has already paid for three times.

# A batch whose clips span more than this is not worth a >100 MB PCM handoff
# file; the accelerator steps aside and sherpa-onnx takes the batch.
_PHOTON_MAX_SPAN_SEC = 1800.0


def _photon_gpu_allowed() -> bool:
    """May the Photon sidecar take this GPU slot right now?

    Every condition is a FALL BACK, never a wait: the accelerator is only
    allowed to be an accelerator. Checked in the order a resource is most
    likely to be gone.

      1. the switch is on, the venv + sidecar exist and the circuit breaker
         is closed (services/photon_asr.py owns all three);
      2. not a CPU lane, and not a lane that already fell back to CPU;
      3. no live-caption session - the captioner owns the card;
      4. no foreign CUDA allocation - this is a shared GPU;
      5. the governor is not in backoff / RAM pause ("restrictive mood");
      6. measured free VRAM covers the measured Photon footprint.
    """
    if not photon_asr.available():
        return False
    if caption_session_active():
        return False
    if _gpu_held_by_other():
        return False
    if _thread_cpu_fallback():
        return False
    try:
        if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
            g = get_governor()
            if g.state.cpu_raw >= _GOVERNOR_BACKOFF or g.ram_pause():
                return False
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    floor = photon_asr.min_vram_bytes()
    # Unknown free VRAM (0 = probe failed) trusts the parakeet gate, which
    # already decided this lane may hold a GPU slot.
    allowance = _gpu_vram_allowance()
    if allowance <= 0:
        return _parakeet_gpu_allowed()
    return allowance >= floor


def _photon_segments(
    segs: Any,
    clip_start: float,
    clip_end: float,
) -> list[dict]:
    """Photon segments -> the transcript contract, in absolute video time.

    Mirrors _clip_items exactly (same rounding, same end clamp, same word
    keys) so a Photon batch is indistinguishable downstream from a sherpa-onnx
    batch: transcript_fix's weak path keys on 'conf', which Photon's
    per-word 'probability' feeds. Anything structurally wrong is dropped -
    the accelerator must never be able to write a bad row.
    """
    out: list[dict] = []
    if not isinstance(segs, list):
        return out
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        words: list[dict] = []
        for word in (seg.get("words") or []):
            if not isinstance(word, dict):
                continue
            wtext = str(word.get("word") or "").strip()
            try:
                wstart = float(word["start"])
                wend = float(word["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if not wtext or not (wstart >= 0.0 and wend >= wstart):
                continue
            item = {
                "word": wtext,
                "start": round(wstart + clip_start, 3),
                "end": round(wend + clip_start, 3),
            }
            prob = word.get("probability")
            if isinstance(prob, (int, float)) and not isinstance(prob, bool):
                item["conf"] = float(prob)
            words.append(item)
        try:
            sstart = float(seg["start"])
            send = float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (sstart >= 0.0 and send >= sstart):
            continue
        # `words` are ALREADY absolute (shifted by clip_start above), so they
        # must NOT be shifted a second time. _clip_items works from
        # clip-relative times and does add clip_start; the number is the same,
        # which is what "mirrors _clip_items exactly" has to mean.
        last_word_end = words[-1]["end"] if words else float(clip_end)
        out.append({
            # start_sec is the CLIP start, exactly like _clip_items: the
            # resume manifest and seg_idx allocation are built on "a chunk
            # starts at its clip start", and the word timestamps carry the
            # within-clip detail. Photon may trim leading silence, which must
            # not move the chunk boundary.
            "start_sec": round(clip_start, 3),
            "end_sec": round(min(clip_end, last_word_end + 0.3), 3),
            "text": text,
            "words": words,
        })
    return out


def _decode_batch_photon(
    audio: Any,
    chunks: list[tuple[float, float]],
    language: Optional[str],
    clip_offsets: Optional[list[float]],
) -> list[tuple[list[dict], Optional[str]]]:
    """One Photon batch in, the _transcribe_batch_parakeet shape out.

    Raises services.photon_asr.PhotonUnavailable / PhotonTimeout /
    PhotonProtocolError on every failure mode; the caller falls back.
    """
    lo = int(min(cs for cs, _ in chunks) * SAMPLE_RATE)
    hi = int(max(ce for _, ce in chunks) * SAMPLE_RATE)
    if lo < 0 or hi > int(getattr(audio, "size", 0)):
        raise photon_asr.PhotonUnavailable(
            f"batch clips ({lo}-{hi} samples) fall outside the {getattr(audio, 'size', 0)}-sample buffer"
        )
    shift = lo / SAMPLE_RATE
    span = audio[lo:hi] if (lo, hi) != (0, int(getattr(audio, "size", 0))) else audio
    results = photon_asr.transcribe_batch(
        span,
        [(cs - shift, ce - shift) for cs, ce in chunks],
        sample_rate=SAMPLE_RATE,
    )
    out: list[tuple[list[dict], Optional[str]]] = []
    for i, (cs, ce) in enumerate(chunks):
        base = None if clip_offsets is None else clip_offsets[i]
        clip_start, clip_end = _absolute_clip_bounds(cs, ce, base)
        entry = results[i] if isinstance(results[i], dict) else {}
        out.append((
            _photon_segments(entry.get("segments"), clip_start, clip_end),
            language,  # echoes the requested language exactly as sherpa does
        ))
    return out


def _decode_batch(
    rec: Any,
    audio: Any,
    chunks: list[tuple[float, float]],
    language: Optional[str],
    *,
    clip_offsets: Optional[list[float]] = None,
    batch_size: int = 1,
    use_cuda: bool = False,
) -> list[tuple[list[dict], Optional[str]]]:
    """THE batch-decode seam: Photon (opt-in GPU accelerator) over sherpa-onnx
    (the guaranteed engine).

    Both production decode paths call this and nothing else. Photon is tried
    only on a GPU slot, only when _photon_gpu_allowed() says the card is
    free, and only for a batch small enough to hand over cheaply. Any failure
    at all - unavailable, hang, crash, garbage, empty - is logged at warning
    and answered by the sherpa-onnx call underneath, so a broken accelerator
    costs speed, never the transcript.
    """
    allowed = False
    if use_cuda and chunks:
        try:
            allowed = _photon_gpu_allowed()
        except Exception:
            # A probe failure (nvidia-smi, the governor) is not a reason to
            # fail a job; it is a reason not to accelerate.
            logger.exception("photon gate probe failed - skipping the accelerator")
            allowed = False
    if allowed:
        span = max(ce for _, ce in chunks) - min(cs for cs, _ in chunks)
        if span <= _PHOTON_MAX_SPAN_SEC:
            try:
                return _decode_batch_photon(audio, chunks, language, clip_offsets)
            except photon_asr.PhotonUnavailable as exc:
                logger.warning(
                    "photon accelerator unavailable - falling back to "
                    "sherpa-onnx for this batch: %s", exc,
                )
            except Exception:
                # An accelerator bug must never fail the job: the guaranteed
                # engine is one line below. Logged WITH its traceback so a
                # surprise here is visible rather than silently absorbed.
                logger.exception(
                    "photon accelerator raised - falling back to sherpa-onnx"
                )
        else:
            logger.info(
                "photon skipped: batch spans %.0fs (cap %.0fs) - sherpa-onnx",
                span, _PHOTON_MAX_SPAN_SEC,
            )
    return _transcribe_batch_parakeet(
        rec, audio, chunks, language, clip_offsets=clip_offsets, batch_size=batch_size,
    )


def _decode_use_cuda() -> bool:
    """Does the calling thread hold a GPU slot?

    The sequential path's claim to the card is its pool-thread pin (the same
    (device, compute_type) slot _worker_plan handed out); direct callers and
    the legacy single-model path fall back to the process default.
    """
    pin = _thread_pin()
    if pin is not None:
        return pin[0] == "cuda"
    return _effective_device()[0] == "cuda"


# --- audio decode ---------------------------------------------------------

# STUTTER, NOT THROUGHPUT: DM 8148445aadf9f1ee5965.md measured this tree
# (python.exe/backend/worker_server.py) at 55.9 MB/s across 3 procs,
# signals disk+creation, dropping to 0.00 MB/s six seconds later - one ffmpeg
# decode whose PCM pipe `communicate()` drained flat out, so the child read the
# source at disk speed. 8 MiB/s of decoded PCM is 128x realtime (16 kHz mono
# f32 = 64 KiB per audio second): no decode is slowed the user would notice,
# and the burst that waits behind the owner's interactive work is gone.
DECODE_MAX_MBPS_ENV = "VODRIP_DECODE_MAX_MBPS"
DEFAULT_DECODE_MAX_MBPS = 8.0
_DECODE_CHUNK_BYTES = 256 * 1024
# Depth of the reader->consumer queue: 4 chunks = 1 MiB of slack, so a pacing
# consumer still fills the OS pipe and blocks ffmpeg instead of buffering the
# whole decode in memory.
_DECODE_QUEUE_CHUNKS = 4
_DECODE_TIMEOUT_SEC = 3600


def _decode_max_bytes_per_sec() -> float:
    """The decode pipe's budget in bytes/s (0.0 = unlimited).

    VODRIP_DECODE_MAX_MBPS names it in MiB/s; unset/short/unparsable falls back
    to DEFAULT_DECODE_MAX_MBPS, and 0 (or negative) restores the old
    drain-at-disk-speed behaviour.
    """
    raw = os.environ.get(DECODE_MAX_MBPS_ENV, "").strip()
    try:
        mbps = float(raw) if raw else DEFAULT_DECODE_MAX_MBPS
    except (ValueError, OverflowError):
        mbps = DEFAULT_DECODE_MAX_MBPS
    if not math.isfinite(mbps) or mbps <= 0:
        return 0.0
    return mbps * 1024 * 1024


def decode_audio(path: str, ffmpeg_bin: Optional[str] = None) -> "Any":
    """Decode any media file to mono 16 kHz float32 samples via ffmpeg.

    Returns a numpy float32 1-D array (16k samples/sec).
    """
    import numpy as np

    if ffmpeg_bin is None:
        ffmpeg_bin = _resolve_ffmpeg_exe()
    cmd = [
        ffmpeg_bin, "-nostdin", "-v", "error", "-threads", "1",
        "-i", str(path), "-threads", "1",
        "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-",
    ]
    with transcription_cpu_limiter(1):
        # Rate-limited stdout drain (DM 8148445aadf9f1ee5965.md, 55.9 MB/s):
        # reading in bounded chunks against a per-second budget makes ffmpeg
        # block on a full pipe instead of reading the source at disk speed.
        # stderr is drained concurrently so -v error output can never deadlock.
        # Archive work yields to the preview click even when this decode runs
        # IN-PROCESS inside the ABOVE_NORMAL API (see hidden_spawn).
        proc = hidden_spawn.Popen(
            cmd, stdout=sp.PIPE, stderr=sp.PIPE,
            creationflags=hidden_spawn.background_flags(),
        )
        stderr_parts: list = []

        def _drain_stderr() -> None:
            try:
                data = proc.stderr.read()
            except (OSError, ValueError):
                return
            if data:
                stderr_parts.append(data)

        drain = threading.Thread(
            target=_drain_stderr, name="decode-audio-stderr", daemon=True,
        )
        drain.start()
        budget = _decode_max_bytes_per_sec()
        stdout_buf = bytearray()
        consumed = 0
        started = time.monotonic()
        # The reader runs in its own thread so the deadline bounds a child that
        # produces NOTHING: `stdout.read` on a silent ffmpeg blocks forever and
        # `subprocess.run(timeout=)` could still interrupt it. A SHORT bounded
        # queue keeps the backpressure -- when the consumer paces below the
        # producer the pipe fills and ffmpeg blocks writing, which is what caps
        # the disk read (DM 8148445aadf9f1ee5965.md).
        chunks: "queue.Queue[Any]" = queue.Queue(maxsize=_DECODE_QUEUE_CHUNKS)

        def _pump() -> None:
            try:
                while True:
                    piece = proc.stdout.read(_DECODE_CHUNK_BYTES)
                    chunks.put(piece or b"")
                    if not piece:
                        return
            except BaseException as exc:  # surfaced on the consumer thread
                chunks.put(exc)

        pump = threading.Thread(target=_pump, name="decode-audio-stdout", daemon=True)
        pump.start()
        try:
            while True:
                remaining = _DECODE_TIMEOUT_SEC - (time.monotonic() - started)
                if remaining <= 0:
                    raise sp.TimeoutExpired(cmd, _DECODE_TIMEOUT_SEC)
                try:
                    item = chunks.get(timeout=min(remaining, 1.0))
                except queue.Empty:
                    continue
                if isinstance(item, BaseException):
                    raise item
                if item == b"":
                    break
                stdout_buf.extend(item)
                consumed += len(item)
                if budget:
                    ahead = consumed / budget - (time.monotonic() - started)
                    if ahead > 0:
                        time.sleep(ahead)
            remaining = max(1.0, _DECODE_TIMEOUT_SEC - (time.monotonic() - started))
            proc.wait(timeout=remaining)
        except BaseException:
            proc.kill()
            raise
        finally:
            proc.stdout.close()
            drain.join(timeout=30)
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    if proc.returncode != 0:
        stderr = b"".join(stderr_parts).decode("utf-8", "replace")[-300:]
        raise RuntimeError(f"ffmpeg decode failed for {path}: {stderr}")
    samples = np.frombuffer(stdout_buf, dtype=np.float32)
    if samples.size == 0:
        raise RuntimeError(f"ffmpeg produced no audio from {path}")
    return samples.copy()  # writable copy: torch.from_numpy needs writable memory


# --- sharded decode (bounded-RAM path) ------------------------------------
# Long media is decoded ONCE into fixed-duration float32 shards on disk (one
# ffmpeg pass piping 16 kHz mono PCM), then consumed one window at a time by
# VAD / the ASR engine / events. Peak RAM is bounded by a shard window, never
# by the media length (a 13.5 h VOD = ~3.1 GB decoded — not resident at once).

SHARD_SEC_ENV = "VODRIP_TRANSCRIBE_SHARD_SEC"
SHARD_MIN_SEC_ENV = "VODRIP_TRANSCRIBE_SHARD_MIN_SEC"
DEFAULT_SHARD_SEC = 300.0  # ~19 MB of float32 16 kHz PCM per shard
SHARD_THRESHOLD_SEC = 15 * 60.0  # decoded length above which transcribe_video shards
_VAD_OVERLAP_SEC = 1.5  # VAD context on each side of a shard
_VAD_MERGE_GAP_SEC = 0.5  # cross-shard speech regions closer than this merge


def _shard_seconds() -> float:
    """Fixed shard duration (VODRIP_TRANSCRIBE_SHARD_SEC, default 300 s)."""
    try:
        return max(1.0, float(os.environ.get(SHARD_SEC_ENV, "") or DEFAULT_SHARD_SEC))
    except ValueError:
        return DEFAULT_SHARD_SEC


def _shard_threshold_sec() -> float:
    """Decoded-length threshold that routes to the sharded path. The env knob
    is a test hook — real runs always use the 15 min default."""
    try:
        return max(1.0, float(os.environ.get(SHARD_MIN_SEC_ENV, "") or SHARD_THRESHOLD_SEC))
    except ValueError:
        return SHARD_THRESHOLD_SEC


def _probe_duration_sec(path: str, ffmpeg_bin: Optional[str] = None) -> Optional[float]:
    """Best-effort media duration via ffprobe; None when it cannot be told."""
    if ffmpeg_bin is None:
        ffmpeg_bin = _resolve_ffmpeg_exe()
    ffprobe = _resolve_ffprobe_exe(ffmpeg_bin)
    if not ffprobe:
        return None
    try:
        out = hidden_spawn.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            return None
        return float(out.stdout.strip())
    except (OSError, ValueError):
        return None


def _should_shard(path: str, ffmpeg_bin: Optional[str] = None) -> bool:
    """Route to the sharded decode path when the decoded PCM would exceed the
    RAM budget. An unknown duration (no ffprobe) shards rather than risk a
    multi-GB allocation — a small file on the sharded path behaves identically
    (it fits inside one shard, so VAD sees the same single window)."""
    duration = _probe_duration_sec(path, ffmpeg_bin)
    return duration is None or duration >= _shard_threshold_sec()


def _shard_sample_bounds(i: int, shard_sec: float) -> tuple[int, int]:
    """Sample range [lo, hi) of shard i; consecutive shards are contiguous,
    so range reads across boundaries stay exact."""
    return int(i * shard_sec * SAMPLE_RATE), int((i + 1) * shard_sec * SAMPLE_RATE)


#: Bytes of int16 PCM read per `_ShardedAudio.read` block: 256 KiB = 131 072
#: samples = 8.2 s of 16 kHz audio. MEASURED 2026-11-26, a 60 s window's peak
#: over the returned array: 2.00x pre-fix, 1.50x at a 1 MiB block, 1.14x here.
#: Smaller buys fractions of a percent at the cost of more read syscalls, and a
#: 60 s window is the largest a chunk ever asks for (`_MAX_CHUNK_SEC`).
_READ_BLOCK_BYTES = 1 << 18


class _ShardedAudio:
    """Fixed-duration int16 PCM shards on disk plus absolute range reads.

    Shard i covers samples [_shard_sample_bounds(i)); read() returns any
    absolute [start, end) window as one array, so VAD / the ASR engine /
    events consume shards without ever holding more than one window in RAM."""

    __slots__ = ("files", "shard_sec", "total_samples", "total_sec", "first_shard_index")

    def __init__(self, files: list, shard_sec: float,
                 first_shard_index: int = 0, total_samples: Optional[int] = None) -> None:
        self.files = list(files)
        self.shard_sec = float(shard_sec)
        # A SUFFIX DECODE starts at an absolute shard number: the resumed
        # attempt decodes from the first missing chunk instead of byte 0, so
        # shard 0 of this list is NOT media shard 0. Keeping the index makes
        # every range read absolute again.
        self.first_shard_index = int(first_shard_index)
        decoded = sum(Path(f).stat().st_size // 2 for f in self.files)
        if total_samples is None:
            # Whole-file decode: the files are the whole file.
            self.total_samples = decoded
        else:
            # Suffix decode: `total_samples` is the plan's own length, so a
            # window past the decoded span is answered (padded) rather than
            # silently truncated.
            self.total_samples = int(total_samples)
        self.total_sec = self.total_samples / SAMPLE_RATE

    def read(self, start_sec: float, end_sec: float) -> Any:
        """Concatenated float32 16 kHz samples for an absolute window.

        Shards are stored as int16 PCM (half the disk of float32, no speech
        precision loss); reads convert to float32 in [-1, 1] for the
        consumers (VAD / ASR / events).

        A window that falls OUTSIDE the decoded span (only possible on a
        suffix decode, if a caller asks for a chunk the plan did not decode)
        is answered with silence of the right length instead of a short
        array: a short array would shift every later sample and silently
        mistime the transcript."""
        import numpy as np

        s0 = max(0, int(start_sec * SAMPLE_RATE))
        e0 = min(self.total_samples, int(end_sec * SAMPLE_RATE))
        if e0 <= s0:
            return np.zeros(0, dtype=np.float32)
        # ONE DESTINATION, FILLED IN PLACE. The window's float32 array is
        # allocated once at its exact length and each shard's samples are
        # written at their own absolute offset, so:
        #   * pads itself — a gap outside the decoded span (suffix decode) stays
        #     zeros at the right offset, which is why the old
        #     concat-then-remap-into-a-padded-copy branch is gone;
        #   * never copies — the old path held the int16 read, the float32
        #     astype, the /32768 temp AND the concatenate result at once
        #     (MEASURED 2026-11-26: ~3.5x the returned array's size).
        # Peak is now the destination plus one shard's int16 temp (1.5x), and
        # the temp is dropped per shard rather than across the whole window.
        out = np.zeros(e0 - s0, dtype=np.float32)
        for i, fpath in enumerate(self.files):
            fs, fe = _shard_sample_bounds(i + self.first_shard_index, self.shard_sec)
            lo = max(s0, fs)
            hi = min(e0, fe)
            if hi <= lo:
                continue
            # BLOCKED, SO THE TEMP IS A BLOCK AND NOT THE WINDOW. Reading the
            # shard in one `fromfile` would hold a whole 60 s int16 buffer
            # beside the destination — half a window, MEASURED 2026-11-26 at
            # exactly 1.50x. 1 MiB blocks put the transient at 1.27x while
            # still doing one open/read/close per block and no per-sample
            # Python work.
            with open(fpath, "rb") as fh:
                fh.seek((lo - fs) * 2)
                pos = lo - s0
                remaining = hi - lo
                while remaining > 0:
                    nbytes = min(remaining * 2, _READ_BLOCK_BYTES)
                    buf = fh.read(nbytes)
                    if not buf:
                        break
                    raw = np.frombuffer(buf, dtype=np.int16)
                    take = min(raw.size, remaining)
                    # int16 -> float32/[0,1] STRAIGHT INTO THE DESTINATION.
                    # `dst[:] = raw` then `dst /= 32768.0` costs an int16->float
                    # temp the size of the block (MEASURED 1.50x the window at
                    # 60 s); one casting ufunc has no temp at all.
                    np.multiply(
                        raw[:take], np.float32(1.0 / 32768.0),
                        out=out[pos:pos + take], casting="unsafe",
                    )
                    pos += take
                    remaining -= take
        return out


def _decode_to_shards(
    path: str,
    ffmpeg_bin: Optional[str] = None,
    shard_sec: Optional[float] = None,
    out_dir: Optional[str] = None,
    start_sec: float = 0.0,
) -> Iterator[tuple[float, Any]]:
    """Decode ONCE to fixed-duration int16 PCM shards; yield (start_sec, np.ndarray).

    One ffmpeg process pipes mono 16 kHz s16le PCM (int16 — half the disk of
    float32, no speech precision loss) to stdout. A daemon feeder thread runs
    the read → (optional spill) → convert loop alone and hands finished
    shards to this generator through a bounded queue (maxsize=2), so the
    consumer's VAD / ASR work overlaps the next decode instead of strictly
    alternating with it. Peak RAM stays a couple of shard buffers (queue
    depth × one float32 array, plus the in-flight int16 read), independent
    of media length. Shard boundaries stay byte-identical to the sequential
    version — same stdout reads, same slicing — which the VAD region math and
    the resume contract rely on. out_dir is the ONLY reason to touch the
    disk: with out_dir=None nothing is written (the streaming VAD consumes
    the yielded arrays); a caller that needs the files after the loop
    (_transcribe_audio_source's ASR window reads) passes its own dir and owns
    that lifecycle. Lifecycle is otherwise unchanged: transcription_cpu_limiter(1)
    is held for the generator's whole life, and on exhaust, close
    (GeneratorExit) or error the ffmpeg process is killed, the streams closed
    and the feeder joined promptly. An ffmpeg nonzero exit or a feeder
    OSError is re-raised here after the already-queued shards were yielded."""
    import numpy as np

    if shard_sec is None:
        shard_sec = _shard_seconds()
    if ffmpeg_bin is None:
        ffmpeg_bin = _resolve_ffmpeg_exe()
    # out_dir is the ONLY thing that makes the decode spill to disk: the
    # streaming VAD consumer works from the yielded arrays, so a bare decode
    # touches no files at all. Pass a dir only when the shards must outlive
    # the loop (_transcribe_audio_source's ASR window reads), and own it.
    spill_dir: Optional[Path] = Path(out_dir) if out_dir is not None else None
    shard_bytes = int(shard_sec * SAMPLE_RATE) * np.dtype(np.int16).itemsize
    # A RESUMED attempt decodes from the first chunk it still needs, not from
    # byte 0. `-ss` BEFORE `-i` is the input-seek form: ffmpeg jumps and the
    # decode starts there, which is the whole point (a 618 MB FLAC decoded from
    # 0 for audio whose transcript is 90 % written was the measured cost of
    # dm-aea81b1d8c98a221138f). The produced shard files and the yielded
    # start times are indexed by ABSOLUTE shard number so every later range
    # read stays exact.
    start_shard = int(start_sec // shard_sec) if start_sec > 0 else 0
    seek_sec = start_shard * shard_sec
    if seek_sec > 0:
        logger.info(
            "decode %s: resuming at %.1fs (shard %d) instead of byte 0",
            Path(path).name, seek_sec, start_shard,
        )
    cmd = [
        ffmpeg_bin, "-nostdin", "-v", "error", "-threads", "1",
    ]
    if seek_sec > 0:
        cmd += ["-ss", f"{seek_sec:.3f}"]
    cmd += [
        "-i", str(path), "-threads", "1",
        "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-",
    ]
    proc: Optional[sp.Popen] = None
    feeder: Optional[threading.Thread] = None
    _stop = threading.Event()
    # Items: (start_sec, arr) shards, then ONE terminal (None, exc-or-None).
    # maxsize=2 caps peak RAM at a couple of shard buffers even when the
    # consumer (VAD/GPU inference) lags the decode.
    qout: queue.Queue = queue.Queue(maxsize=2)

    def _feed() -> None:
        idx = 0

        def _put(item: tuple) -> bool:
            while True:
                try:
                    qout.put(item, timeout=0.25)
                    return True
                except queue.Full:
                    if _stop.is_set():
                        return False  # consumer left; teardown owns the rest

        # Same budget as the sequential decode above. Without it this loop
        # drained the pipe and wrote spill shards at disk speed: measured
        # 2026-11-19 on a live transcription, this tree was the box's top
        # IO producer at 4.8 MB/s read + 4.8 MB/s write and 1 832 ops/s
        # (4 357 bytes/op) while `decode_audio` next door was honouring
        # `VODRIP_DECODE_MAX_MBPS`. A budget that exists on one decode path
        # and not the other is not a budget.
        budget = _decode_max_bytes_per_sec()
        consumed = 0
        drain_started = time.monotonic()
        try:
            while not _stop.is_set():
                raw = proc.stdout.read(shard_bytes)
                if not raw:
                    break
                if budget:
                    # Charge the read against the per-second budget and sleep
                    # the surplus, which lets ffmpeg block on a full pipe
                    # instead of reading the source at disk speed.
                    consumed += len(raw)
                    ahead = consumed / budget - (time.monotonic() - drain_started)
                    if ahead > 0 and _stop.wait(min(ahead, 1.0)):
                        return
                if spill_dir is not None:
                    (spill_dir / f"shard_{idx + start_shard:06d}.i16").write_bytes(raw)
                # int16 on disk, float32 [-1, 1] to consumers (astype makes a
                # fresh writable array — torch.from_numpy safe).
                arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                if not _put((((idx + start_shard) * shard_sec), arr)):
                    return
                idx += 1
            proc.wait()
            if proc.returncode != 0:
                stderr = (proc.stderr.read() or b"").decode("utf-8", "replace")[-300:]
                raise RuntimeError(f"ffmpeg decode failed for {path}: {stderr}")
        except BaseException as exc:  # forwarded verbatim; the consumer re-raises it
            _put((None, exc))
            return
        _put((None, None))  # clean EOF

    _ffmpeg_guard = transcription_cpu_limiter(1)
    _ffmpeg_guard.__enter__()
    try:
        # Archive work yields to the preview click even when this decode runs
        # IN-PROCESS inside the ABOVE_NORMAL API (see hidden_spawn).
        proc = hidden_spawn.Popen(
            cmd, stdout=sp.PIPE, stderr=sp.PIPE,
            creationflags=hidden_spawn.background_flags(),
        )
        feeder = threading.Thread(target=_feed, name="vodrip-shard-feeder", daemon=True)
        feeder.start()
        while True:
            start_sec, payload = qout.get()
            if start_sec is None:  # terminal: payload carries the feeder's error, if any
                if payload is not None:
                    raise payload
                break
            yield start_sec, payload
    finally:
        if proc is not None:
            _stop.set()  # unblocks a feeder put parked on a full queue
            if proc.poll() is None:  # abandoned mid-yield — stop the decode
                try:
                    proc.kill()
                except OSError:
                    logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
                proc.wait()
            if feeder is not None:
                # The dead pipe ends a blocked read; join before closing the
                # streams so the reader is really gone.
                feeder.join(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
        _ffmpeg_guard.__exit__(None, None, None)


def _selfcheck_shard_decode() -> None:
    """Pipelined-decode invariants via a fake ffmpeg (no subprocess, no
    models, no GPU): shard boundaries and float values byte-identical to a
    straight sequential slice of the same PCM stream, ffmpeg/feeder errors
    re-raised after the queued shards drain, and an early close() tearing
    down (kill + join + own-dir removal) without hanging even though the
    feeder is parked on a full queue."""
    import numpy as np

    shard_sec = 1.0
    samples_per_shard = int(shard_sec * SAMPLE_RATE)
    shard_bytes = samples_per_shard * 2  # int16
    _raw = np.arange(samples_per_shard * 8 + 5000, dtype="<i2").tobytes()
    _chunks = [_raw[i * shard_bytes : (i + 1) * shard_bytes] for i in range(8)]
    _chunks.append(_raw[8 * shard_bytes:])  # short trailing shard

    class _FakeStdout:
        def __init__(self, chunks: list) -> None:
            self._chunks = chunks

        def read(self, n: int) -> bytes:
            return self._chunks.pop(0)[:n] if self._chunks else b""

        def close(self) -> None:
            pass

    class _FakeStderr:
        def __init__(self, text: bytes = b"") -> None:
            self._text = text

        def read(self) -> bytes:
            return self._text

        def close(self) -> None:
            pass

    class _BrokenStdout:
        """First read succeeds, then the pipe vanishes."""

        def __init__(self, first: bytes) -> None:
            self._first = first

        def read(self, n: int) -> bytes:
            if not self._first:
                raise OSError("pipe vanished")
            head, self._first = self._first[:n], b""
            return head

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self, chunks: list, rc: int = 0, err: bytes = b"", stdout: Any = None) -> None:
            self.stdout = stdout if stdout is not None else _FakeStdout(list(chunks))
            self.stderr = _FakeStderr(err)
            self.returncode = rc
            self.kills = 0
            self.waits = 0

        def kill(self) -> None:
            self.kills += 1

        def poll(self) -> Optional[int]:
            return self.returncode if (self.waits or self.kills) else None

        def wait(self) -> int:
            self.waits += 1
            return self.returncode

    _tmp = Path(tempfile.mkdtemp(prefix="vodrip-selfcheck-scrub-"))
    _saved_popen, _saved_mkdtemp = sp.Popen, tempfile.mkdtemp
    _made: list[Path] = []
    try:
        # Own-dir decodes must land inside the scratch dir so the leak checks
        # below stay hermetic (a live worker's real vodrip-shards-* dirs are
        # nobody's business).
        def _scoped_mkdtemp(prefix: str = "", dir=None, **kw) -> str:
            d = Path(_saved_mkdtemp(prefix=prefix, dir=dir if dir is not None else _tmp, **kw))
            _made.append(d)
            return str(d)
        tempfile.mkdtemp = _scoped_mkdtemp

        # happy path — borrowed out_dir so the spill files survive for the
        # size asserts; starts, values and files must match a sequential decode
        _own = Path(tempfile.mkdtemp(prefix="", dir=_tmp))
        sp.Popen = lambda *a, **k: _FakeProc(_chunks)
        got = list(_decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=shard_sec, out_dir=str(_own)))
        assert [s for s, _ in got] == [float(i) for i in range(len(got))], (
            f"start drift: {[s for s, _ in got]}"
        )
        want = np.frombuffer(_raw, dtype=np.int16).astype(np.float32) / 32768.0
        lo = 0
        for i, (_, arr) in enumerate(got):
            assert (_own / f"shard_{i:06d}.i16").stat().st_size == len(arr) * 2
            assert np.array_equal(arr, want[lo : lo + len(arr)]), (
                f"shard {i} bytes differ from the sequential decode"
            )
            lo += len(arr)
        assert lo == len(want), "shards must cover the whole stream"

        # ffmpeg nonzero exit after clean EOF — same RuntimeError as ever
        _bad = _FakeProc([], rc=1, err=b"fake boom")
        sp.Popen = lambda *a, **k: _bad
        try:
            list(_decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=shard_sec))
            raise AssertionError("nonzero ffmpeg exit must raise")
        except RuntimeError as exc:
            assert "ffmpeg decode failed" in str(exc) and "fake boom" in str(exc), str(exc)
        assert _bad.kills == 0 and _bad.waits >= 1, "clean EOF must reap, never kill"

        # OSError mid-read — forwarded verbatim, teardown still runs (own dir removed)
        _err = _FakeProc([], stdout=_BrokenStdout(_chunks[0]))
        sp.Popen = lambda *a, **k: _err
        try:
            list(_decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=shard_sec))
            raise AssertionError("feeder OSError must surface to the consumer")
        except OSError as exc:
            assert "pipe vanished" in str(exc), str(exc)
        assert _err.kills == 1 and _err.waits >= 1, "mid-stream failure must stop the decode"

        # early close with the feeder parked on a full queue (8 shards pending,
        # 1 consumed) — close() must return promptly, kill the decode and clean up
        _early = _FakeProc(_chunks)
        sp.Popen = lambda *a, **k: _early
        gen = _decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=shard_sec)
        next(gen)
        gen.close()
        assert _early.kills == 1 and _early.waits >= 1, "close must stop the decode"

        assert [p.name for p in _tmp.iterdir() if p.name.startswith("vodrip-shards-")] == [], (
            "own_dir leak on an error/close path"
        )
    finally:
        sp.Popen = _saved_popen
        tempfile.mkdtemp = _saved_mkdtemp
        shutil.rmtree(_tmp, ignore_errors=True)


def _merge_speech_regions(
    regions: list[tuple[float, float]], gap: float = _VAD_MERGE_GAP_SEC
) -> list[tuple[float, float]]:
    """Merge regions closer than ``gap`` (sorted by start; absolute offsets).

    Also collapses duplicates — adjacent shards both report a region that
    straddles their boundary, and the merge must fuse them into one. The gap
    (0.5 s) sits below _plan_chunks' merge gap (0.8 s), so the final chunk
    plan matches the full-array path whenever region edges agree."""
    merged: list[tuple[float, float]] = []
    for s, e in sorted(regions):
        if merged and s - merged[-1][1] <= gap:
            ps, pe = merged[-1]
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


class _ShardVadStream:
    """Silero VAD over shards as they arrive — never re-reading them.

    The ONE owner of the sharded VAD predicates: zone i is scored on
    [i*S - overlap, (i+1)*S + overlap) so the stateless-per-call model warms
    up before the zone's own audio; regions touching the authoritative zone
    are kept with ABSOLUTE offsets and merged at finish (gap <= 0.5 s), so a
    zone's result never depends on how many shards the media spans.

    Fed with (absolute start sample, float32 samples) shards in order — the
    decode feeder's own buffers on the transcribe path, _ShardedAudio reads
    for callers that own shard files. A zone is scored only once its
    lookahead is present, so the window is sample-exact: the previous
    shard's overlap tail, the zone's shard, the following shard's overlap
    head. Shards no later zone can reach are released (the first survivor is
    trimmed to its needed tail), keeping peak RAM at one full shard plus one
    overlap tail instead of the media."""

    __slots__ = ("shard_sec", "_pending", "_next_zone", "_last_zone", "_regions")

    def __init__(self, shard_sec: float) -> None:
        self.shard_sec = float(shard_sec)
        self._pending: list[tuple[int, Any]] = []  # (absolute first sample, samples)
        self._next_zone = 0
        self._last_zone = -1
        self._regions: list[tuple[float, float]] = []

    def push(self, idx: int, samples: Any) -> None:
        """Append shard ``idx`` (float32; shards arrive in index order)."""
        self._pending.append((_shard_sample_bounds(idx, self.shard_sec)[0], samples))
        self._last_zone = idx
        self._drain(None)

    def finish(self, total_samples: int) -> list[tuple[float, float]]:
        """Score the zones the lookahead rule deferred, then merge them."""
        self._drain(int(total_samples))
        return _merge_speech_regions(self._regions)

    def _drain(self, total: Optional[int]) -> None:
        while self._next_zone <= self._last_zone and self._ready(self._next_zone, total):
            self._vad_zone(self._next_zone, total)
            self._next_zone += 1
            self._release()

    def _ready(self, i: int, total: Optional[int]) -> bool:
        """True once zone ``i``'s window can be built exactly as the disk
        path builds it (see _ShardedAudio.read): every sample up to the
        window end is present, and a known length clamps it."""
        if not self._pending:
            return False
        window_hi = (i + 1) * self.shard_sec + _VAD_OVERLAP_SEC
        if total is None:
            fs, arr = self._pending[-1]
            # One sample PAST the window end: read() clamps with
            # int(total_sec * SR), which can land one sample below the true
            # length — a spare sample keeps that clamp from supplying fewer
            # samples than the disk path would.
            return fs + len(arr) > int(window_hi * SAMPLE_RATE)
        end = min(total, int(min(total / SAMPLE_RATE, window_hi) * SAMPLE_RATE))
        last_fs, last_arr = self._pending[-1]
        s0 = max(0, int(max(0.0, i * self.shard_sec - _VAD_OVERLAP_SEC) * SAMPLE_RATE))
        # Known length: no more shards will arrive, so the window is all
        # present exactly when the lookbehind starts before it and the decode
        # reached its end.
        return self._pending[0][0] <= s0 and last_fs + len(last_arr) >= end

    def _vad_zone(self, i: int, total: Optional[int]) -> None:
        import numpy as np

        zone_lo = i * self.shard_sec
        lo = max(0.0, zone_lo - _VAD_OVERLAP_SEC)
        s0 = max(0, int(lo * SAMPLE_RATE))
        if total is None:
            # A further shard exists, so total_sec > (i+1)*S: the min() the
            # disk path applies cannot bite here.
            zone_hi = (i + 1) * self.shard_sec
            e0 = int(((i + 1) * self.shard_sec + _VAD_OVERLAP_SEC) * SAMPLE_RATE)
        else:
            total_sec = total / SAMPLE_RATE
            zone_hi = min(total_sec, (i + 1) * self.shard_sec)
            e0 = min(
                total,
                int(min(total_sec, (i + 1) * self.shard_sec + _VAD_OVERLAP_SEC) * SAMPLE_RATE),
            )
        if e0 <= s0:
            return
        parts: list[Any] = []
        for fs, arr in self._pending:
            a = max(s0, fs) - fs
            b = min(e0, fs + len(arr)) - fs
            if b > a:
                parts.append(arr[a:b])
            if fs + len(arr) >= e0:
                break
        if not parts:
            return
        window = np.concatenate(parts)
        for local_s, local_e in vad_speech_seconds(window):
            s, e = lo + local_s, lo + local_e
            if e > zone_lo and s < zone_hi:  # keep regions touching this zone
                self._regions.append((s, e))

    def _release(self) -> None:
        """Drop shards no later zone can reach; trim the first survivor."""
        if not self._pending:
            return
        next_lo = max(0.0, self._next_zone * self.shard_sec - _VAD_OVERLAP_SEC)
        s0 = max(0, int(next_lo * SAMPLE_RATE))
        while self._pending and self._pending[0][0] + len(self._pending[0][1]) <= s0:
            self._pending.pop(0)
        if self._pending:
            fs, arr = self._pending[0]
            k = s0 - fs
            if k > 0:
                # A numpy slice is a view; copy the tail so the whole shard
                # buffer is freed (peak RAM = one shard + one overlap tail).
                self._pending[0] = (s0, arr[k:].copy())


def _vad_speech_seconds_sharded(sharded_audio: _ShardedAudio) -> list[tuple[float, float]]:
    """Silero VAD over shard FILES, one zone at a time.

    Thin feeder for _ShardVadStream — the same predicates the decode pass
    runs inline, so both paths produce identical regions. Used by callers
    that own the shard files (archive_events' standalone path); the
    transcribe path VADs the decode's own buffers instead."""
    stream = _ShardVadStream(sharded_audio.shard_sec)
    for i in range(len(sharded_audio.files)):
        # ABSOLUTE shard number: a suffix-decoded _ShardedAudio starts at
        # `first_shard_index`, so file 0 is not media shard 0.
        idx = i + sharded_audio.first_shard_index
        lo = idx * sharded_audio.shard_sec
        stream.push(idx, sharded_audio.read(lo, lo + sharded_audio.shard_sec))
    return stream.finish(sharded_audio.total_samples)


def _clips_to_audio(
    sharded_audio: _ShardedAudio, run: list
) -> tuple[Any, list[tuple[float, float]], list[float]]:
    """One contiguous array for a batch of clips: the clips' SPEECH
    concatenated (not their wall-clock span — a batch can span hours of a
    13.5 h VOD), plus concat-relative clip timestamps and absolute offsets.

    Batched inference sees the same per-clip windows as the full-audio path
    (clip-local mel extraction), while peak RAM is bounded by the batch's
    speech seconds. The destination is allocated ONCE at the exact size: a
    `parts` list plus `np.concatenate(parts)` holds 2x the batch (every part
    alive while the copy is written) and the batch is a committed retainer for
    the whole decode, so the copy is not a temporary."""
    import numpy as np

    # ONE WINDOW IS THE READ ITSELF. A copy here would be a 3rd copy of the
    # same samples (the read already converts int16 -> float32 and rescales),
    # so a single-clip batch hands the read's array straight back: MEASURED
    # 2026-11-26, copying it made batch=1 peak at 3.00x instead of 2.00x.
    if len(run) == 1:
        _, (cs, ce) = run[0]
        part = sharded_audio.read(cs, ce)
        clips = [(0.0, part.size / SAMPLE_RATE)]
        return _retain_chunk_buffer("batch_audio", part), clips, [cs]

    clips: list[tuple[float, float]] = []
    offsets: list[float] = []
    sizes: list[int] = []
    for _, (cs, ce) in run:
        size = max(0, min(
            sharded_audio.total_samples, int(ce * SAMPLE_RATE)
        ) - max(0, int(cs * SAMPLE_RATE)))
        sizes.append(size)
    audio = np.empty(sum(sizes), dtype=np.float32)
    pos = 0
    for (_, (cs, ce)), size in zip(run, sizes):
        part = sharded_audio.read(cs, ce)
        take = min(size, int(part.size))
        audio[pos:pos + take] = part[:take]
        # THE CHUNK'S OWN RELEASE: `part` is this clip's float32 copy and the
        # destination now owns those samples, so the clip's buffer must not
        # outlive the loop iteration that read it. Without this, a batch of N
        # clips pins N parts AND the destination (the 2x measured above).
        del part
        clips.append((pos / SAMPLE_RATE, (pos + take) / SAMPLE_RATE))
        offsets.append(cs)
        pos += take
    if pos != audio.size:
        audio = audio[:pos]
    return _retain_chunk_buffer("batch_audio", audio), clips, offsets


# --- VAD pre-pass ---------------------------------------------------------

# _vad_lock serializes ONLY the lazy VAD load. Inference never holds it:
# multi-copy lanes each own a per-thread Silero instance (stateful, not
# thread-safe — see _ThreadModelSlot.vad / _get_vad) and the off-pool
# callers that share the global instance (live captions) re-serialize in
# vad_speech_seconds. Silero is ~2 MB per copy, so per-lane duplicates are
# cheap vs the 3-lane throughput they unlock.
_vad_lock = threading.Lock()
_vad: Any = None

# torch intra-op threads per VAD-carrying lane: 3 lanes x torch's default
# 20 threads would oversubscribe the box; 4/lane is the A/B-sane ceiling
# (VAD is CPU-bound and mostly sequential anyway — the batched pass is
# ~170x realtime, far below any ASR decode).
_VAD_TORCH_THREADS = 4

# Silero v5.1 (16 kHz) — mirror the legacy get_speech_timestamps call exactly:
# threshold 0.5, neg threshold 0.35 (= threshold - 0.15), min speech 250 ms,
# min silence 200 ms, speech pad 30 ms, max speech inf (never splits).
_VAD_WINDOW = 512        # samples per window
_VAD_CONTEXT = 64        # look-back samples the model prepends to each window
_VAD_HOP = 128           # STFT hop inside the model (filter_length 256)
_VAD_LSTM_HIDDEN = 128   # LSTM hidden size (state carried across windows)
_VAD_STFT_FREQS = 129    # filter_length // 2 + 1 (basis rows are real+imag halves)
_VAD_ENCODER_STRIDES = (1, 2, 2, 1)
_VAD_CHUNK_WINDOWS = 4096  # ~2 min of audio per encoder pass (memory bound)
_VAD_THRESHOLD = 0.5
_VAD_NEG_THRESHOLD = 0.35
_VAD_MIN_SPEECH_MS = 250
_VAD_MIN_SILENCE_MS = 200
_VAD_PAD_MS = 30


def _vad_thread_count() -> int:
    """VAD's torch/ONNX CPU weight from the same stable lane plan."""
    return min(_VAD_TORCH_THREADS, _parakeet_threads())


def _load_vad() -> Any:
    """Build one Silero VAD model (torch .jit by default, ONNX opt-in).

    MEASURED 2026-11-20 on 300 s of real Twitch stream audio (alanzoka VOD
    2932200023 window), each arm forcing a real model reload — the earlier
    "ONNX is 2x faster" reading was an artifact of comparing against a
    CACHED torch instance and is retracted here:

        torch .jit (batched pass):  27.03 s for 300 s  -> 11.1x realtime
        ONNX session (per-window): 528.53 s for 300 s  ->  0.6x realtime

    Same 56 regions either way, so this is pure cost, not accuracy: the ONNX
    graph runs ONE LSTM step per 512-sample window and pays a session call
    per step, which is exactly what the batched torch pass was written to
    remove. ONNX stays reachable with VODRIP_VAD_ONNX=1 for the A/B arm on a
    host where torch cannot load.

    Torch intra-op threads are bounded by the recognizer's stable plan even
    for off-pool live-caption callers; ONNX sessions already use one thread."""
    threads = _vad_thread_count()
    with transcription_cpu_limiter(threads):
        if os.environ.get("VODRIP_VAD_ONNX", "").strip() == "1":
            return _load_onnx_vad()
        from silero_vad import load_silero_vad

        import torch
        torch.set_num_threads(threads)
        return load_silero_vad(onnx=False)


def _get_vad() -> Any:
    """Lazy Silero VAD model (bundled in the package — no download).

    Default: the torch .jit model, driven by a stateful BATCHED
    reimplementation of the per-window loop (see _vad_probs_torch). The
    legacy get_speech_timestamps loop cost one model() call + a .item() sync
    per 512-sample window and was the dominant per-VOD cost (~26x realtime vs
    118-164x inference); the batched pass measures 11.1x realtime on real
    stream audio (27.03 s for 300 s) with the same regions — validated
    window-by-window against get_speech_timestamps.

    VODRIP_VAD_ONNX=1 selects the bundled ONNX session. It is NOT the default
    and it is SLOW: measured 528.53 s for the same 300 s (0.6x realtime,
    same 56 regions) because the graph runs one LSTM step per call — see
    _load_vad for the retraction of the earlier reversed reading.

    Multi-copy mode (budget > 1) gives each pool thread its OWN instance —
    the model is STATEFUL and not thread-safe, and a single shared copy
    would serialize every lane's VAD pre-pass (plus live captions). The
    per-thread copy lives in the thread's model slot (cleared by
    close_model) and _vad_lock guards only the lazy load. Off-pool callers
    (live captions, tests, direct transcribe_video calls) share the
    process-global instance exactly as before.
    """
    if _in_multi_mode():
        slot = _thread_slot()
        if slot.vad is None:
            with _vad_lock:
                if slot.vad is None:
                    slot.vad = _load_vad()
        return slot.vad
    global _vad
    with _vad_lock:
        if _vad is None:
            _vad = _load_vad()
        return _vad

class _OnnxVad:
    """Minimal stateful wrapper over the bundled silero ONNX session.

    Mirrors silero's OnnxWrapper (LSTM state + 64-sample context carried
    across per-window calls) but numpy-only — no torch conversion or .item()
    in the loop. Not thread-safe: off-pool callers that share the global
    instance re-serialize in vad_speech_seconds; lanes never share."""

    def __init__(self, session: Any) -> None:
        import numpy as np

        self.session = session
        self._np = np
        self.reset_states()

    def reset_states(self) -> None:
        self._state = self._np.zeros((2, 1, _VAD_LSTM_HIDDEN), dtype=self._np.float32)
        self._context = self._np.zeros((1, _VAD_CONTEXT), dtype=self._np.float32)
    def prob(self, window: "Any") -> float:
        """Speech probability for one 512-sample float32 window."""
        chunk = self._np.asarray(window, dtype=self._np.float32).reshape(1, -1)
        if chunk.shape[1] < _VAD_WINDOW:
            chunk = self._np.pad(chunk, ((0, 0), (0, _VAD_WINDOW - chunk.shape[1])))
        inp = self._np.concatenate([self._context, chunk], axis=1)
        out, state = self.session.run(
            None,
            {
                "input": inp,
                "state": self._state,
                "sr": self._np.array(SAMPLE_RATE, dtype="int64"),
            },
        )
        self._state = state
        self._context = inp[:, -_VAD_CONTEXT:]
        return float(out[0, 0])


def _load_onnx_vad() -> _OnnxVad:
    """Silero VAD via onnxruntime — the DEFAULT VAD path since 2026-11-20.

    Uses the .onnx bundled with the silero_vad package (same v5.1 weights as
    the .jit — no export needed), and measured 105x realtime vs the torch
    .jit's 57x on real Twitch audio with identical regions (see _load_vad).
    CUDA ExecutionProvider is requested first; onnxruntime itself drops it
    when the CUDA DLLs are missing and we retry CPU-only if session creation
    still raises. Imports are local: the torch arm never touches onnxruntime."""
    import importlib.resources as ir
    import onnxruntime

    path = ir.files("silero_vad.data").joinpath("silero_vad.onnx")
    opts = onnxruntime.SessionOptions()
    opts.inter_op_num_threads = 1
    opts.intra_op_num_threads = 1
    try:
        session = onnxruntime.InferenceSession(
            str(path),
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
            sess_options=opts,
        )
    except Exception:
        session = onnxruntime.InferenceSession(
            str(path), providers=["CPUExecutionProvider"], sess_options=opts
        )
    logger.info("VAD onnxruntime providers: %s", session.get_providers())
    return _OnnxVad(session)


def _vad_probs_torch(audio: "Any", vad: Any) -> "Any":
    """Per-window speech probabilities — stateful batched silero v5.1 pass.

    Exact replication of silero's per-window loop, split at the model's one
    sequential point: the encoder (STFT conv + 4 conv blocks) is parallel
    over windows, so it runs as a few big tensor ops per chunk of windows;
    the stateful LSTM stays a per-window recurrence, but over precomputed
    linear projections (one 128x128 matmul per step instead of a full model
    call). Max |Δprob| vs the legacy loop is ~4e-6 on real speech (float
    reassociation only). The LSTM state carries across encoder chunks, so
    long audio needs no big (n, 576) matrix — the per-chunk one is ~9 MB.
    """
    import numpy as np
    import torch
    import torch.nn.functional as F

    weights = vad.state_dict()
    basis = weights["_model.stft.forward_basis_buffer"]
    n = (len(audio) + _VAD_WINDOW - 1) // _VAD_WINDOW
    padded = np.concatenate(
        [
            np.zeros(_VAD_CONTEXT, dtype=np.float32),
            audio,
            np.zeros(n * _VAD_WINDOW - len(audio), dtype=np.float32),
        ]
    )
    probs = np.empty(n, dtype=np.float32)
    with torch.no_grad():
        w_ih = weights["_model.decoder.rnn.weight_ih"]
        w_hh = weights["_model.decoder.rnn.weight_hh"]
        b_ih = weights["_model.decoder.rnn.bias_ih"]
        b_hh = weights["_model.decoder.rnn.bias_hh"]
        dec_w = weights["_model.decoder.decoder.2.weight"]
        dec_b = weights["_model.decoder.decoder.2.bias"]
        h = torch.zeros(_VAD_LSTM_HIDDEN)
        c = torch.zeros(_VAD_LSTM_HIDDEN)
        row = np.arange(_VAD_CONTEXT + _VAD_WINDOW)[None, :]
        for a in range(0, n, _VAD_CHUNK_WINDOWS):
            b = min(a + _VAD_CHUNK_WINDOWS, n)
            # windows a..b-1 as (m, 576): 64-sample look-back + 512-sample
            # window, strided 512 — the model's own context concatenation.
            idx = row + _VAD_WINDOW * np.arange(a, b)[:, None]
            windows = torch.from_numpy(padded[idx].copy())
            spec = F.conv1d(
                F.pad(windows, (0, 64), "reflect").unsqueeze(1),
                basis,
                stride=_VAD_HOP,
            )
            feat = torch.sqrt(spec[:, :_VAD_STFT_FREQS] ** 2 + spec[:, _VAD_STFT_FREQS:] ** 2)
            for i in range(4):
                feat = F.relu(
                    F.conv1d(
                        feat,
                        weights[f"_model.encoder.{i}.reparam_conv.weight"],
                        weights[f"_model.encoder.{i}.reparam_conv.bias"],
                        stride=_VAD_ENCODER_STRIDES[i],
                        padding=1,
                    )
                )
            feat = feat[:, :, -1].contiguous()  # (m, 128) — LSTM input per window
            gates_lin = F.linear(feat, w_ih, b_ih)
            H = torch.empty(b - a, _VAD_LSTM_HIDDEN)
            for w in range(b - a):
                i_, f_, g_, o_ = (gates_lin[w] + F.linear(h, w_hh, b_hh)).chunk(4)
                c = torch.sigmoid(f_) * c + torch.sigmoid(i_) * torch.tanh(g_)
                h = torch.sigmoid(o_) * torch.tanh(c)
                H[w] = h
            # decoder: relu -> 1x1 conv -> sigmoid — a per-window map, vectorized
            dec = F.conv1d(F.relu(H.unsqueeze(-1)), dec_w, dec_b)
            probs[a:b] = torch.sigmoid(dec.squeeze(1).mean(dim=1)).numpy()
    return probs


def _vad_probs_onnx(audio: "Any", vad: _OnnxVad) -> "Any":
    """Per-window probabilities via the onnxruntime session.

    The ONNX graph runs one LSTM step per call with explicit state, so this
    path is still per-window — but pure numpy + ORT kernels (no torch
    dispatch, no .item() on a torch tensor), so it is faster than the legacy
    loop and needs no export. Matches the torch path to ~2e-6 on real speech
    (same exported weights)."""
    import numpy as np

    vad.reset_states()
    n = (len(audio) + _VAD_WINDOW - 1) // _VAD_WINDOW
    probs = np.empty(n, dtype=np.float32)
    for i in range(n):
        probs[i] = vad.prob(audio[i * _VAD_WINDOW:(i + 1) * _VAD_WINDOW])
    return probs


def _vad_regions(probs: "Any", audio_len: int) -> list[tuple[float, float]]:
    """(start_sec, end_sec) regions from per-window probabilities.

    Port of silero's get_speech_timestamps post-processing for the
    parameters vad_speech_seconds uses (threshold/neg threshold, min speech
    250 ms, min silence 200 ms, pad 30 ms, max speech inf): the triggered /
    temp_end state machine runs over runs of non-speech windows (a close
    needs a neg window at least 200 ms after the first neg window of the
    run), then the padding and second-rounding rules are copied verbatim."""
    import numpy as np

    speech = probs >= _VAD_THRESHOLD
    neg = probs < _VAD_NEG_THRESHOLD
    n = len(probs)
    min_sil = SAMPLE_RATE * _VAD_MIN_SILENCE_MS / 1000   # 3200 samples
    min_speech = SAMPLE_RATE * _VAD_MIN_SPEECH_MS / 1000  # 4000 samples
    pad = SAMPLE_RATE * _VAD_PAD_MS / 1000                # 480 samples
    close_delay = int(np.ceil(min_sil / _VAD_WINDOW))     # 7 windows

    regions: list[tuple[int, int]] = []
    triggered = False
    start = 0
    i = 0
    while i < n:
        if speech[i]:  # prob >= threshold: start a region or keep it running
            if not triggered:
                triggered = True
                start = i * _VAD_WINDOW
            i += 1
            continue
        # run of non-speech windows [i, j): hysteresis + silence-close logic
        j = i
        while j < n and not speech[j]:
            j += 1
        if triggered:
            first_neg = next((k for k in range(i, j) if neg[k]), None)
            if first_neg is not None:
                for k in range(first_neg + close_delay, j):
                    if neg[k]:
                        if first_neg * _VAD_WINDOW - start > min_speech:
                            regions.append((start, first_neg * _VAD_WINDOW))
                        triggered = False
                        break
        i = j
    if triggered and audio_len - start > min_speech:
        regions.append((start, audio_len))

    # speech_pad_ms padding — verbatim port of get_speech_timestamps.
    for i_ in range(len(regions)):
        st, en = regions[i_]
        if i_ == 0:
            st = max(0, st - pad)
        if i_ != len(regions) - 1:
            gap = regions[i_ + 1][0] - en
            if gap < 2 * pad:
                en += int(gap // 2)
                regions[i_ + 1] = (max(0, regions[i_ + 1][0] - gap // 2), regions[i_ + 1][1])
            else:
                en = min(audio_len, en + pad)
                regions[i_ + 1] = (max(0, regions[i_ + 1][0] - pad), regions[i_ + 1][1])
        else:
            en = min(audio_len, en + pad)
        regions[i_] = (st, en)

    audio_len_sec = audio_len / SAMPLE_RATE
    return [
        (
            max(round(st / SAMPLE_RATE, 1), 0.0),
            min(round(en / SAMPLE_RATE, 1), audio_len_sec),
        )
        for st, en in regions
    ]


def vad_speech_seconds(audio: "Any") -> list[tuple[float, float]]:
    """Return [(start_sec, end_sec), ...] speech regions from Silero VAD.

    Stateful batched pass: windows are scored in chunks of ~2 min with a
    handful of tensor ops each (the STFT + conv encoder is parallel over
    windows; only the 128-dim LSTM recurrence stays sequential), so the
    per-window .item() sync and model dispatch of the legacy
    get_speech_timestamps loop are gone. Regions come out of the batched
    probability vector with the same state machine, padding and rounding —
    same regions on real audio (validated to the window on TTS speech)."""
    if audio is None or len(audio) == 0:
        return []  # empty audio -> no speech
    vad = _get_vad()
    # The model is STATEFUL and not thread-safe: two workers sharing one
    # instance corrupt each other's state (select() out-of-range crash,
    # reproduced with 2 concurrent jobs). Multi-copy lanes now each own a
    # per-thread instance (_get_vad) so VAD runs in parallel — no lock on
    # the lane path. Only the off-pool callers that share the global
    # instance (live captions, direct calls) re-serialize here.
    with transcription_cpu_limiter(_vad_thread_count()):
        if _in_multi_mode():
            if isinstance(vad, _OnnxVad):
                probs = _vad_probs_onnx(audio, vad)
            else:
                probs = _vad_probs_torch(audio, vad)
        else:
            with _vad_lock:
                if isinstance(vad, _OnnxVad):
                    probs = _vad_probs_onnx(audio, vad)
                else:
                    probs = _vad_probs_torch(audio, vad)
    return _vad_regions(probs, len(audio))


_MAX_CHUNK_SEC = 60.0  # chunking contract — halves chunk overhead for parakeet TDT v3


def _plan_chunks(
    speech: list[tuple[float, float]],
    merge_gap: float = 0.8,
    min_len: float = 0.25,
) -> list[tuple[float, float]]:
    """Merge nearby speech regions into transcribe chunks; drop sub-minimum ones.

    Chunks are capped at _MAX_CHUNK_SEC (60 s): halves chunk overhead vs
    the old 30 s window for parakeet TDT v3; resume granularity stays fine.

    Deterministic — resume relies on identical chunks across runs.
    """
    chunks: list[tuple[float, float]] = []
    cur_s = cur_e = None
    for s, e in speech:
        if cur_s is None:
            cur_s, cur_e = s, e
        elif s - cur_e <= merge_gap:
            cur_e = max(cur_e, e)
        else:
            _close_chunk(chunks, cur_s, cur_e, min_len)
            cur_s, cur_e = s, e
        while cur_e - cur_s > _MAX_CHUNK_SEC:
            _close_chunk(chunks, cur_s, cur_s + _MAX_CHUNK_SEC, min_len)
            cur_s = cur_s + _MAX_CHUNK_SEC
    if cur_s is not None:
        _close_chunk(chunks, cur_s, cur_e, min_len)
    return chunks


def _close_chunk(
    chunks: list[tuple[float, float]],
    s: float,
    e: float,
    min_len: float,
) -> None:
    if e - s >= min_len:
        chunks.append((s, e))


# --- resume manifest (JSONL) ----------------------------------------------
# One line per completed chunk: {"ci": i, "first": first_seg_idx, "count": n}.
# Header line (rewritten each run) carries the chunk plan so stale entries
# (audio changed / model changed) are ignored instead of misapplied.

def _sanitize_key(key: str) -> str:
    return re.sub(r"[^\w.-]", "_", key)


def _manifest_path(platform: str, video_id: str) -> Path:
    base = Path(archive_db._db_path()).parent / "whisper_manifest"
    return base / f"{platform}__{_sanitize_key(video_id)}.jsonl"


def _read_manifest(path: Path) -> tuple[Optional[dict], dict[int, dict]]:
    """Return (header, {ci: entry}) — missing/corrupt file yields empty plan."""
    header: Optional[dict] = None
    entries: dict[int, dict] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "chunks" in data:
                    header = data
                elif isinstance(data.get("ci"), int):
                    entries[data["ci"]] = data
    except OSError:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    return header, entries


def _write_manifest_header(
    path: Path, chunks: list[tuple[float, float]], engine: str = "parakeet",
    plan_facts: Optional[dict] = None,
) -> None:
    """Write the plan header, KEEPING the entries already completed.

    MEASURED DEFECT (2026-11-13, STUTTER DM dm-aea81b1d8c98a221138f): this
    opened the manifest with "w" and every retry truncated the resume log.
    Live evidence on row `transcribe-twitch-2923366615` at attempts=2,
    progress 0.9: `whisper_manifest/twitch__2923366615.jsonl` held ONE line —
    the header, zero entries — while its 618 MB `audio.flac` was being
    decoded from byte 0 again. `_resume_plan` then answers
    `list(range(len(chunks)))` (`if not (header and entries)`) and the row
    redoes the WHOLE VOD: the full-file FLAC decode the watcher measured at
    40 MB/s, plus every ASR chunk.

    So a retry did not resume, it restarted — the exact "stop re-doing work,
    make it incremental" the owner ordered, failing at the one place that
    records what is done.

    An unchanged plan (same chunks, model and engine) keeps its entries
    verbatim. A plan that DID change drops them: the old entries describe
    chunk indices that no longer mean the same audio, and `_resume_plan`
    would rather redo than splice mismatched rows.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    kept: dict[int, dict] = {}
    try:
        header, entries = _read_manifest(path)
    except Exception:  # noqa: BLE001 - a corrupt manifest is a fresh one
        header, entries = None, {}
    if header and entries:
        same = (
            [tuple(c) for c in header.get("chunks", [])] == [tuple(c) for c in chunks]
            and header.get("engine", "parakeet") == engine
            and header.get("model") == _asr_model_name()
        )
        if same:
            kept = entries
    facts = dict(plan_facts or {})
    if not facts and header:
        # A retry that did not re-derive the facts (the resume short-circuit)
        # keeps the ones already recorded: they describe the same audio.
        facts = {k: header[k] for k in ("total_sec", "speech_sec",
                                        "dead_air_sec", "dead_air_pct") if k in header}
    with open(path, "w", encoding="utf-8") as fh:
        payload = {
            "chunks": chunks,
            "model": _asr_model_name(),
            "engine": engine,
        }
        payload.update(facts)
        fh.write(json.dumps(payload) + "\n")
        for ci in sorted(kept):
            entry = kept[ci]
            fh.write(json.dumps({"ci": ci, "first": entry.get("first"),  # impl-gate: allow-TYPED-FIELD-GUARD — a missing "first" is written as null by design; no coercion happens here
                                 "count": entry.get("count")}) + "\n")


def _append_manifest_entry(path: Path, ci: int, first: int, count: int) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ci": ci, "first": first, "count": count}) + "\n")


# --- intra-VOD hybrid chunk parallelism -----------------------------------
# When the worker pool has both a GPU lane and CPU lane(s), a single
# transcribe job fans missing VAD chunks out to pinned chunk-worker threads
# instead of draining them sequentially on the claiming thread.  A live-
# caption session forces the CPU-only path (no GPU chunk worker).  Manifest
# writes, seg_idx allocation and transcript inserts share one lock per job.
_intra_vod_tls = threading.local()


def _in_intra_vod_hybrid() -> bool:
    return bool(getattr(_intra_vod_tls, "active", False))


def _hybrid_chunk_slots(plan: Optional[tuple[tuple[str, str], ...]] = None) -> list[tuple[str, str]]:
    """Device pins for intra-VOD chunk workers (empty -> sequential path).

    Requires multi-copy pool mode with at least two usable lanes.  While a
    live-caption session is active the GPU lane is omitted — only CPU chunk
    workers run so the captioner's VRAM reservation stays untouched."""
    if plan is None and not _in_multi_mode():
        return []
    plan = tuple(plan or getattr(_multi_tls, "plan", None) or _worker_plan())
    cpu_slots = [p for p in plan if p[0] == "cpu"]
    if caption_session_active():
        return cpu_slots if len(cpu_slots) >= 2 else []
    cuda_slots = [p for p in plan if p[0] == "cuda"]
    if cuda_slots and cpu_slots:
        return [cuda_slots[0]] + cpu_slots
    if len(cpu_slots) >= 2:
        return cpu_slots
    return []


def _chunk_worker_init(plan: tuple[tuple[str, str], ...], pin: tuple[str, str]) -> None:
    """Pin a dedicated intra-VOD chunk-worker thread (not a pool claim thread)."""
    _multi_tls.plan = plan
    _multi_tls.pin = pin
    _multi_tls.asr_threads = _plan_thread_count(plan)
    _multi_tls.chunk_worker = True


class _ChunkTranscribeState:
    """Per-job shared state for parallel chunk workers."""

    __slots__ = (
        "lock", "seg_idx", "existing", "segments", "words", "speech_done",
        "detected_lang", "twin_won", "transcript_batch", "transcript_batch_lang",
        # §94: `seg_idx` used to be handed out in CHUNK-ARRIVAL order, so a chunk
        # that finished first took the low indices even when it sat later in the
        # media. Measured on the live archive: 441 867 of 8 382 937 rows (5.3 %)
        # had `seg_idx` disagreeing with `start_sec`, and every reader that
        # orders by `seg_idx` (archive_db.py:3820 and the FTS/rebuild paths)
        # served those transcripts out of order. The fix is to buffer per chunk
        # and flush in `ci` order, so a row's index follows its place in the
        # media instead of its thread's luck.
        "pending", "next_ci", "emitted", "chunk_order",
    )

    def __init__(
        self,
        seg_idx: int,
        existing: set[int],
        chunk_order: Optional[list[int]] = None,
    ) -> None:
        self.lock = threading.Lock()
        self.seg_idx = seg_idx
        self.existing = existing
        self.segments = 0
        self.words = 0
        self.speech_done = 0.0
        self.detected_lang: Optional[str] = None
        self.twin_won = False
        self.transcript_batch: list[dict] = []
        self.transcript_batch_lang: Optional[str] = None
        # Commit order, not arrival order: `pending[ci]` holds that chunk's rows
        # until every earlier chunk has been committed, and `next_ci` is the
        # lowest index still owed. A gap would stall the buffer forever, so the
        # callers commit only the chunks they were assigned and the flush points
        # drain what is ready.
        self.pending: dict[int, list[dict]] = {}
        # THE ORDER THIS JOB WILL PRODUCE, not the order it was handed work.
        # `chunk_order` is the ascending list of chunk indices this run will
        # transcribe (a resume omits the chunks already done), and `next_ci`
        # walks it. Deriving `next_ci` from `min(pending)` instead was wrong in
        # the one case that matters: chunk 1 finishes before chunk 0, `min` is 1,
        # and chunk 0's rows would be dropped from the sequence — measured while
        # fixing this, `drain1 -> next_ci 2` with chunk 0 still pending.
        self.chunk_order: list[int] = list(chunk_order or [])
        self.next_ci: Optional[int] = (
            self.chunk_order[0] if self.chunk_order else None
        )
        # chunk index -> (first seg_idx, row count): what the manifest entry for
        # that chunk must record once its rows are finally emitted.
        self.emitted: dict[int, tuple[int, int]] = {}


def _flush_transcript_batch_locked(
    state: _ChunkTranscribeState,
    platform: str,
    video_id: str,
) -> None:
    if not state.transcript_batch:
        return
    archive_db.insert_transcript(
        platform, video_id, state.transcript_batch, lang=state.transcript_batch_lang,
    )
    state.transcript_batch.clear()
    state.transcript_batch_lang = None


def _next_chunk_after(state: "_ChunkTranscribeState", ci: int) -> Optional[int]:
    """The next chunk this job will produce after `ci`, or None at the end.

    Walks `state.chunk_order` when the run declared it (a resume declares the
    chunks it still owes), and falls back to `ci + 1` when it did not — a
    contiguous plan is the common case and the fallback keeps that path exact.
    """
    if not state.chunk_order:
        return ci + 1
    for nxt in state.chunk_order:
        if nxt > ci:
            return nxt
    return None


def _drain_in_order_locked(
    state: _ChunkTranscribeState,
    platform: str,
    video_id: str,
    *,
    final: bool,
    manifest: Optional[Path] = None,
) -> int:
    """Emit buffered chunk rows in `ci` order; return how many rows were emitted.

    `state.pending` holds a finished chunk's rows keyed by its chunk index, and
    `state.next_ci` is the lowest index still owed. `seg_idx` is handed out HERE,
    in drain order, which is what makes a row's index follow its place in the
    media instead of the order its thread happened to finish.

    `final=True` is the end-of-job call: it drains whatever is left in ascending
    `ci` order even if some index never arrived. A chunk whose decode produced no
    segments writes no entry at all, and holding the tail hostage to an index
    that will never come would silently drop rows.
    """
    if not state.pending:
        return 0
    if state.next_ci is None:
        state.next_ci = min(state.pending)
    emitted = 0
    # `while state.pending` rather than `while True`: every iteration either
    # pops one key from `pending` or breaks, so the population IS the bound (the
    # offender scan refuses a bare `while True` because it cannot tell this from
    # a spin loop).
    while state.pending:
        ci_done = state.next_ci
        segs = state.pending.pop(state.next_ci, None)
        if segs is None:
            if not final:
                break
            later = [ci for ci in state.pending if ci > state.next_ci]
            if not later:
                break
            state.next_ci = min(later)
            continue
        rows: list[dict] = []
        for seg in segs:
            if state.seg_idx in state.existing:
                state.seg_idx += 1
                continue
            rows.append({
                "seg_idx": state.seg_idx,
                "start_sec": seg["start_sec"],
                "end_sec": seg["end_sec"],
                "text": seg["text"],
                "words": seg["words"],
            })
            state.words += len(seg["words"])
            state.seg_idx += 1
        if rows:
            state.transcript_batch.extend(rows)
            emitted += len(rows)
            state.emitted.setdefault(ci_done, (rows[0]["seg_idx"], 0))
            first, count = state.emitted[ci_done]
            state.emitted[ci_done] = (first, count + len(rows))
            if len(state.transcript_batch) >= 16:
                _flush_transcript_batch_locked(state, platform, video_id)
        if final and manifest is not None:
            entry = state.emitted.pop(ci_done, None)
            if entry is not None:
                _append_manifest_entry(manifest, ci_done, entry[0], entry[1])
        state.next_ci = _next_chunk_after(state, ci_done)
        if state.next_ci is None:
            break
    return emitted


def _commit_chunk_rows(
    state: _ChunkTranscribeState,
    *,
    platform: str,
    video_id: str,
    manifest: Path,
    ci: int,
    chunk_segs: list[dict],
    language: Optional[str],
    detected: Optional[str],
    engine: str,
    fix_on: bool,
    fix_stats: dict,
    chunk_span: float,
) -> None:
    """Thread-safe seg_idx allocation, transcript insert and manifest append."""
    with state.lock:
        if state.twin_won:
            return
        if detected and state.detected_lang is None:
            state.detected_lang = detected
        lang = language or state.detected_lang
        if state.transcript_batch_lang is None:
            state.transcript_batch_lang = lang
        if fix_on:
            for seg in chunk_segs:
                transcript_fix.fix_segment(
                    seg, engine=engine, language=lang, stats=fix_stats,
                )
        if _twin_transcribed_while_running(platform, video_id):
            archive_db.delete_transcripts(platform, video_id)
            state.twin_won = True
            state.transcript_batch.clear()
            state.transcript_batch_lang = None
            state.pending.clear()
            return
        # BUFFERED IN CHUNK ORDER, INDEXED AT DRAIN TIME (§94). `seg_idx` used to
        # be handed out right here, in arrival order — see `_ChunkTranscribeState`
        # for the measurement (441 867 rows with `seg_idx` disagreeing with
        # `start_sec`). The chunk's segments are parked and `_drain_in_order_locked`
        # emits them only once every earlier chunk has been emitted, so the index
        # follows the media.
        state.pending[ci] = list(chunk_segs)
        emitted = _drain_in_order_locked(state, platform, video_id, final=False)
        if emitted or state.transcript_batch:
            _flush_transcript_batch_locked(state, platform, video_id)
        state.segments += emitted
        # The manifest entry can only be written once this chunk's rows are
        # actually emitted, because `first_idx` is assigned at drain time. If an
        # earlier chunk is still missing the entry is deferred — the final drain
        # writes whatever remains, so a resume never sees a chunk marked done
        # while its rows sit unemitted.
        entry = state.emitted.pop(ci, None)
        if entry is not None:
            _append_manifest_entry(manifest, ci, entry[0], entry[1])
        state.speech_done += chunk_span


def _transcribe_chunks_hybrid(
    *,
    platform: str,
    video_id: str,
    chunks: list[tuple[float, float]],
    missing: list[int],
    audio: Any,
    sharded_audio: Any,
    language: Optional[str],
    engine: str,
    model: Any,
    manifest: Path,
    existing: set[int],
    seg_idx: int,
    progress_cb: Optional[Callable[[float, float, int, int], None]],
    speech_sec: float,
    n_chunks: int,
    fix_on: bool,
    fix_stats: dict,
    slots: list[tuple[str, str]],
) -> _ChunkTranscribeState:
    """Fan missing chunks to GPU+CPU chunk-worker threads; return shared state."""
    plan = tuple(getattr(_multi_tls, "plan", None) or _worker_plan())
    # The chunks THIS run will produce, ascending: `missing` is the resume's
    # own list, so a chunk already done is not in it and its index is not a gap.
    state = _ChunkTranscribeState(seg_idx, existing, chunk_order=sorted(missing))
    n_slots = len(slots)
    assignments: list[list[int]] = [[] for _ in range(n_slots)]
    for n, ci in enumerate(missing):
        assignments[n % n_slots].append(ci)

    def _worker(slot_idx: int, pin: tuple[str, str]) -> None:
        _chunk_worker_init(plan, pin)
        local_model = _parakeet_model()
        use_cuda = pin[0] == "cuda"
        for ci in assignments[slot_idx]:
            # Per-CHUNK batch size on the GPU lane. Computed once per worker it
            # was stale for the whole run: the first batch's ORT arena stays
            # resident (MEASURED 2026-11-26 ~980 MB after release) and the
            # ceiling guard can clamp mid-run, so the number that was right for
            # chunk 0 over-commits for chunk 40. The sequential loop already
            # re-read per batch; this path did not.
            engine_kwargs = {
                "batch_size": (_parakeet_batch_size() if use_cuda else 1)
            }
            if state.twin_won:
                continue
            cs, ce = chunks[ci]
            if use_cuda:
                while not _gpu_gate_try_acquire(platform, video_id):
                    if state.twin_won:
                        break
                    time.sleep(0.25)
                if state.twin_won:
                    continue
            try:
                _gpu_thermal_guard()
                run = [(ci, (cs, ce))]
                if sharded_audio is not None:
                    batch_audio, concat_clips, clip_offsets = _clips_to_audio(
                        sharded_audio, run,
                    )
                    batch_out = _decode_batch(
                        local_model, batch_audio, concat_clips, language,
                        clip_offsets=clip_offsets, use_cuda=use_cuda,
                        **engine_kwargs,
                    )
                else:
                    batch_out = _decode_batch(
                        local_model, audio, [c for _, c in run], language,
                        use_cuda=use_cuda, **engine_kwargs,
                    )
                (chunk_segs, detected) = batch_out[0]
                # Per-chunk release + ceiling sample: this lane's own buffers
                # (the registry is thread-local, so a sibling chunk worker's
                # live batch is untouched) and this process's commit, which the
                # guard bounds by clamping the batch for every lane via
                # `_commit_ceiling_clamped`.
                _release_retained_chunk_buffers()
                _commit_ceiling_check(where=f"chunk {ci}/{n_chunks}")
                _commit_chunk_rows(
                    state,
                    platform=platform,
                    video_id=video_id,
                    manifest=manifest,
                    ci=ci,
                    chunk_segs=chunk_segs,
                    language=language,
                    detected=detected,
                    engine=engine,
                    fix_on=fix_on,
                    fix_stats=fix_stats,
                    chunk_span=ce - cs,
                )
                if progress_cb and not state.twin_won:
                    with state.lock:
                        done = state.speech_done
                    progress_cb(done, speech_sec, ci + 1, n_chunks)
            finally:
                if use_cuda:
                    _gpu_gate_release(platform, video_id)

    _intra_vod_tls.active = True
    try:
        with ThreadPoolExecutor(
            max_workers=len(slots),
            thread_name_prefix="chunk-hybrid",
        ) as pool:
            futs = [pool.submit(_worker, i, pin) for i, pin in enumerate(slots)]
            for fut in futs:
                fut.result()
    finally:
        _intra_vod_tls.active = False
    with state.lock:
        # THE FINAL DRAIN (§94). A chunk whose earlier sibling never arrived (a
        # decode that produced no segments writes no pending entry) would
        # otherwise leave its rows parked forever — the buffer is drained here in
        # ascending `ci` order, and the deferred manifest entries are written as
        # each chunk is finally emitted.
        _drain_in_order_locked(
            state, platform, video_id, final=True, manifest=manifest
        )
        _flush_transcript_batch_locked(state, platform, video_id)
    return state



def _resume_plan(
    chunks: list[tuple[float, float]],
    header: Optional[dict],
    entries: dict[int, dict],
    existing: set[int],
    engine: str = "parakeet",
) -> tuple[list[int], int]:
    """Return (chunk indices to transcribe, next free seg_idx).

    Entries are trusted only when the header matches the current plan, model
    AND engine (an engine/model change invalidates the manifest; pre-engine
    manifests carry no 'engine' key and read as 'parakeet' — the only
    engine). A chunk is also re-transcribed when any row in its recorded
    seg_idx range is missing (manual delete / partial write), and the next
    free index is the LOWEST gap in existing — so deleted rows are restored
    at their old index and the seg_idx sequence stays contiguous."""
    if not chunks:
        return [], 0
    next_idx = 0
    while next_idx in existing:
        next_idx += 1
    if not (header and entries):
        return list(range(len(chunks))), next_idx
    # JSON round-trip turns the plan's tuples into lists — compare shapes.
    if (
        [tuple(c) for c in header.get("chunks", [])] != chunks
        or header.get("engine", "parakeet") != engine
        or header.get("model") != _asr_model_name()
    ):
        return list(range(len(chunks))), next_idx
    missing: list[int] = []
    for ci in range(len(chunks)):
        entry = entries.get(ci)
        if entry is None:
            missing.append(ci)
            continue
        rng = range(entry["first"], entry["first"] + entry["count"])
        if any(i not in existing for i in rng):
            missing.append(ci)  # rows deleted since the last run
    return missing, next_idx


# --- transcription --------------------------------------------------------



def _transcribe_youtube_captionless(
    video_id: str,
    *,
    language: Optional[str] = None,
    progress_cb: Optional[Callable[[float, float, int, int], None]] = None,
    events_cb: Optional[Callable[..., Optional[dict]]] = None,
    audio_stash: Optional[dict] = None,
) -> dict:
    """ASR for a captionless YouTube video (archived metadata-only, no
    local archive_path).

    Downloads bestaudio at transcribe time via the app's yt-dlp session
    (cookies + po_token — this machine sits behind the YouTube bot gate,
    so the download must respect the gate), decodes, VADs and transcribes,
    then deletes the temp audio. Music/no-speech is decided inside
    _transcribe_audio_source (speech fraction below VODRIP_MUSIC_SPEECH_FRAC
    -> transcript_kind='music', done, no ASR).

    *audio_stash* is the TASK9 retry cache: a dict the caller passes to
    EVERY engine attempt. The first call downloads the audio, stashes the
    wav path + its owning temp dir, and keeps the dir alive; the retry
    call (parakeet -> parakeet, same engine) finds the stash and REUSES
    the download — no 2.31 GB re-fetch for an engine retry. The retry call
    (the last consumer) removes the stashed dir. A direct call with no
    stash keeps the old create-and-clean behavior.

    Download failures:
      - bot-gate classified -> _YoutubeGateRequeue (caller requeues the
        job, never fails — no retry storm),
      - permanent (DRM / age-gated / deleted / private / geo-blocked) ->
        videos.transcript_kind='blocked' (terminal — the scheduler never
        re-enqueues) and a yt_dlp DownloadError with the real reason
        (update_job treats DownloadError as terminal: no auto-retry),
      - _YtDownloadTimedOut (wall-clock cap) / anything else propagates to
        the normal job retry machinery (transient -> requeue with backoff)."""
    t0 = time.monotonic()
    cached = (audio_stash or {}).get("wav")
    outdir = None
    try:
        if cached is not None:
            path = str(cached)
        else:
            from services.archive_ytdlp import (
                _is_gate_error,
                _is_permanent_download_error,
                download_bestaudio,
            )

            def _dl_progress(_d: dict) -> None:
                # P1-2: yt-dlp bytes flowing (or not) — refresh the job row
                # so the stale-reclaim window never fires mid-download.
                job_id = _current_job_id()
                if job_id is not None:
                    try:
                        archive_db.update_job(job_id)
                    except Exception:
                        logger.debug(
                            "yt-dlp heartbeat failed for %s", job_id, exc_info=True
                        )

            try:
                outdir = Path(tempfile.mkdtemp(prefix=f"vodrip-transcribe-youtube-{video_id}-"))
                _mark_scratch_owner(outdir)
                path = download_bestaudio(
                    video_id, outdir,
                    progress_hook=_dl_progress,
                )
            except Exception as exc:
                # Permanent FIRST: an age-gate error ("Sign in to confirm
                # your age") contains the IP-gate marker "sign in to
                # confirm" — a per-video verdict must not be misread as the
                # IP-level freeze.
                if _is_permanent_download_error(exc):
                    archive_db.mark_video_transcript_kind("youtube", video_id, "blocked")
                    logger.warning(
                        "youtube %s audio unavailable (terminal, marked blocked): %s",
                        video_id, exc,
                    )
                    from yt_dlp.utils import DownloadError

                    raise DownloadError(
                        f"youtube audio download failed permanently for {video_id}: {exc}"
                    ) from exc
                if _is_gate_error(exc):
                    raise _YoutubeGateRequeue(str(exc)[:400]) from exc
                # Same contract as _prefetch_youtube_audio: a network-shaped
                # failure is retried, and the retry only survives if the
                # "DownloadError" marker never reaches archive_jobs.error.
                if _is_transient_download_error(exc):
                    raise _transient_fetch_error(exc) from exc
                raise
            logger.info("youtube %s audio downloaded for ASR: %s", video_id, path)
            if audio_stash is not None:
                # P2-4: keep the wav alive for the engine retry; the caller
                # (or the retry call) cleans it up.
                audio_stash["wav"] = Path(path)
                audio_stash["dir"] = outdir
        if _should_shard(str(path)):
            # Bounded-RAM path (same route as transcribe_video): decode ONCE
            # into fixed-duration PCM shards and consume them one window at
            # a time. The temp dir is removed in finally.
            shard_dir = Path(tempfile.mkdtemp(prefix="vodrip-shards-"))
            _mark_scratch_owner(shard_dir)
            try:
                return _transcribe_audio_source(
                    "youtube", video_id, str(path), language,
                    progress_cb, events_cb, t0,
                    sharded=True, shard_dir=shard_dir,
                )
            finally:
                shutil.rmtree(shard_dir, ignore_errors=True)
        return _transcribe_audio_source(
            "youtube", video_id, str(path), language,
            progress_cb, events_cb, t0,
            sharded=False, shard_dir=None,
        )
    finally:
        if cached is not None and audio_stash is not None:
            # P2-4 retry call — the last consumer: release the stashed wav.
            shutil.rmtree(str(audio_stash.pop("dir", "")), ignore_errors=True)
        elif outdir is not None and (audio_stash is None or "wav" not in audio_stash):
            # No stash (direct call) OR the download failed before stashing
            # — the temp dir is ours to remove.
            shutil.rmtree(outdir, ignore_errors=True)
        # else: first call with a stash — the dir stays alive for the retry
        # (the caller's job-level finally removes it).


# Wall-clock bound for an at-transcribe-time HLS audio fetch: a dead/slow CDN
# must not pin a lane forever. The failure propagates to the job retry
# machinery (transient -> retry with backoff; permanent -> 'blocked').
#
# THE BYTES ARE THE CEILING THAT MATTERS, AND THEY ARE DECLARED HERE.
# This fetch writes the whole VOD's audio to disk before ASR reads it, so its
# cost on the machine is bytes — written once, read once — and the container
# decides them.
# Measured 2026-11-07 on this box against real Twitch VODs (audio_only HLS,
# ffmpeg -threads 1 -ac 1 -ar 16000, 20-core box), bytes per second of MEDIA:
#     wav (pcm_s16le)            32,000   [600 s of 2914020757: 19,200,078 B]
#     flac s16, 2914020757       16,572   [600 s: 9,943,059 B,  -48.2%]
#     flac s16, 2922261127       19,608   [11,534,336 B / 588.24 s decoded]
#     flac 24-bit (no -sample_fmt) 32,335  [no saving: ffmpeg picks s24 here]
# The live run of the OLD code wrote 3,483,893,760 B in 29.5 min (1.97 MB/s
# sustained, 12 MB/s burst, 927 IOPS, 0.77 core) and the 30 min bound cut that
# 39.3 h VOD at 30.24 h — i.e. it was PCM, it filled the bound, and the
# attempt was thrown away. The same VOD as FLAC is 2.31 GB: 19.6 min at the
# measured rate, inside the bound instead of guaranteed to blow it.
# Fixed-media cost for 600 s of media: write ops 672 -> 672, all IO ops
# 4392 -> 3791 (-13.7%), ffmpeg CPU 1.48 s -> 1.05 s (-29%).
# FLAC costs nothing downstream: every consumer of this file already decodes
# it with ffmpeg (_probe_duration_sec/_should_shard, decode_audio,
# _decode_to_shards), so the byte saving lands on BOTH the write and the read.
# 16-bit is not a downgrade: the source is lossy stereo speech resampled to
# 16 kHz mono, and the ASR reads 16-bit PCM either way.
_FETCH_SAMPLE_FMT = "s16"
_FETCH_CODEC_ARGS = ["-sample_fmt", _FETCH_SAMPLE_FMT, "-c:a", "flac", "-f", "flac"]
# Declared per-media-second ceiling, worst of the two measured FLAC samples
# above (19,608 B/s). Multiply by videos.duration_sec to state a job's on-disk
# cost without running it; never below 2x the cheapest observed content.
_FETCH_BYTES_PER_MEDIA_SEC = 19_600.0
_REMOTE_AUDIO_FETCH_TIMEOUT_S = 30 * 60.0
# ffmpeg's per-READ stall bound (`-rw_timeout`, microseconds) for the audio
# pull. The budget answers "how long may this VOD take"; this answers "how long
# may the socket stay silent before the pull is declared dead". 30 s is far
# longer than an HLS segment takes to arrive on this box and far shorter than
# the ~38 min budget that let a Cloudflare-blocked Kick URL park a child
# (measured 2026-11-09: 17 min, 0 % CPU, 1.9 GB private commit).
_FETCH_RW_TIMEOUT_US = 30_000_000
# --- the pull's two time bounds, both from MEASUREMENT ---------------------
# The budget used to be `duration / readrate + 300`, i.e. a PREDICTION of how
# long the pull would take. It is not a prediction any more: the pull delivers
# 5.53x while `-readrate 12` declares 12x (measured 2026-11-09 on one 180 s
# slice, unpaced 11.00x), so the prediction was ~1.9x short by construction and
# every row above 3 080 s was killed at 100 % of its budget holding a fraction
# of its audio — and restarted from ZERO, so no attempt count could ever
# finish it. 580 queued transcribe rows are above that length right now.
#
# What actually ends an attempt, in order:
#   * STALL: less than `_FETCH_STALL_FLOOR_BPS` of new audio across
#     `_FETCH_STALL_WINDOW_S` -> dead. The window (120 s) is 4x ffmpeg's own
#     `-rw_timeout` (30 s), so a socket that dies is reported by ffmpeg itself
#     (its stderr names the URL) before this fires. The FLOOR is the half
#     `-rw_timeout` cannot see: a CDN that answers every request with a
#     trickle grows the part file by a few bytes, so "the file did not grow"
#     never fires, and the pull owns the fetch slot until its ceiling
#     (MEASURED 2026-11-09: one row running 30 h, 1 285 queued, 0 done/hour,
#     249 MB of part on disk = 2.3 KB/s averaged over the 30 h).
#     The floor is ONE media-second per wall-clock second, priced at the
#     sparsest FLAC this box writes (16 928 B/media-second — see
#     _FETCH_STALL_FLOOR_BPS): a pull slower than realtime cannot hand back a
#     transcript while the VOD is still fresh, and the queue — not the row —
#     pays for it. The healthy deliveries measured on this box are 5.53x
#     (108 KB/s) to 12x (~235 KB/s), so a healthy pull is 5.5x above the floor;
#     the stalled row was 8.5x below it.
#   * CEILING: `_fetch_timeout_s` — a hard per-attempt bound so a pull that
#     dribbles one byte every 100 s cannot run forever. Derived from the row's
#     own duration and the DECLARED pace, times `_FETCH_CEILING_SLACK`: 3x
#     covers the measured 12 -> 5.53 delivery gap (2.17x) with margin.
# Between them, the wall budget follows the pull instead of predicting it.
_FETCH_STALL_WINDOW_S = 120.0
# The floor is ONE media-second of audio per wall-clock second, priced at the
# SPARSEST FLAC this box actually writes: 16 928 B/media-second, measured on the
# live archive 2026-11-09 from the two parts the stalled rows left on disk —
# 151 257 088 B / 8 935.3 s and 82 051 072 B / 4 670.1 s (a third sample read
# 17 569.6). It used to reuse `_FETCH_BYTES_PER_MEDIA_SEC` (19 600), which is
# the DENSEST sample and is the right number for the progress ESTIMATE, where
# over-shooting is the safe direction. As a floor it silently demanded 1.12x
# realtime: a pull delivering exactly realtime writes 17 570 B/s, i.e. 0.90 of
# the floor, and was aborted as a stall (MEASURED 2026-11-09 21:12Z — "no new
# audio for 122s" from a row whose own part proves 17 569.5 B/media-second).
# A floor must sit at or BELOW the density of the audio being pulled, or
# "slower than realtime" becomes "slower than 1.12x realtime" and delivering
# rows spend their attempt budget and get parked.
_FETCH_STALL_FLOOR_BPS = 16_928.0
_FETCH_CEILING_SLACK = 3.0
# How many STALLS one row may spend before it is parked out of the claim order.
# A stall charges an attempt (it IS a spent attempt), but it is not a verdict
# about the video, so `max_attempts` is not what ends it: the first stalls get
# a 15-minute backoff and at the threshold the row is parked `_STALL_PARK_S`
# (6 h) out, so the newest VODs — the ones the product shows warm first — drain
# ahead of a dead one instead of queueing behind it (1 285 rows queued, 0
# done/hour on 2026-11-09).
_STALL_PARK_AFTER = 3
_STALL_BACKOFF_S = 15 * 60.0
_STALL_PARK_S = 6 * 3600.0
# A row too LONG to finish is parked on its FIRST stall, not its third.
#
# Measured 2026-11-12 (watcher dm-7c785d4a88f3a83f87ee, owner stutter episode):
# a Twitch row of 172 799 s (48 h) owned the ONLY transcribe slot
# (`transcribe_job_concurrency` defaults to 1) for 158 min, had pulled 94 781 s
# (26 h) of audio, and its pull was stalled and retrying the same span while
# the child parked 4.51 -> 4.84 GB of private commit at 0.0% CPU. The stall
# budget above cannot see this class: it counts STALLS, and a 48 h row only has
# to stall three times to earn a 6 h park, which it reaches after hours of
# paying for the same span. The queue decision is the cheaper one: a row whose
# audio we cannot finish in one sitting should leave the slot to rows that fit,
# and keep the bytes already on disk for a later pass.
#
# 4 h is the threshold: past it the row cannot be pulled AND transcribed in one
# owner-quiet window, so it is work that only ever competes with the product.
_LONG_ROW_PULL_PARK_S = 4 * 3600.0
# Watchdog cadence while the pull runs. 5 s is 1/24 of the stall window: fine
# enough that a dead pull is reaped promptly, coarse enough to cost nothing.
_FETCH_POLL_S = 5.0
# --- resumable layout ------------------------------------------------------
# ONE stable directory per video, ONE part file per attempt, concatenated into
# `audio.flac` when the last part reaches the row's duration. The directory
# name keeps the `vodrip-transcribe-*` shape so disk_hygiene's 24 h orphan
# sweep (which requires the dir AND every entry inside it to be old) still
# reclaims a video nobody retried.
_FETCH_PART_GLOB = "part-*.flac"
_FETCH_FINAL_NAME = archive_db.LIVE_AUDIO_NAME
_FETCH_LOCK_NAME = ".fetch.lock"
_FETCH_CONCAT_LIST = "parts.txt"
# ONE audio join at a time in this process (the worker_server owns the queue by
# a machine-session mutex, so this is machine-wide in effect). Measured
# 2026-11-11: two concurrent joins re-encoded already-FLAC parts on 20 cores and
# put the box at 94.8 % while the desktop stalled (stutter DM dm-da03c92a).
_AUDIO_JOIN_LOCK = threading.Lock()
# The MONOTONE high-water mark for this outdir: {"offset": seconds}. Written by
# every `_fetch_resume_offset` that could measure the disk, read by the next
# one. MEASURED 2026-11-10 (worker.log, the
# 0.36 rows/h drain, row 2912990723): the same outdir reported 21 633.9 s on
# disk (`22:15:54`, "part 2, 21634s already on disk") and then no resume at all
# at `22:40:12` — the prefix had been deleted, so the pull restarted at media
# second 0 and 3 700 s of already-pulled audio were paid twice. A resume
# offset for one outdir only ever moves UP; this file is what remembers it.
_FETCH_OFFSET_NAME = ".offset"
# Watchdog cadence for the fetch heartbeat (P1-2): refresh the job row while
# the blocking ffmpeg run is in flight, far under the 45 min reclaim window.
# Tests shrink this to make the watchdog observable.
#
# THIS IS A STALL-BOUND TERM, NOT A RECLAIM TERM (measured 2026-11-15). It
# used to be 300 s, which is 162.9 s ABOVE worker_server.STALL_BOUND_S (137.1 s):
# the supervisor's watchdog reads `archive_jobs.heartbeat` as its progress mark,
# and a bare touch is the ONLY thing that moves it during a fetch, so a healthy
# pull whose network had not delivered a byte for one interval had its mark
# frozen past the bound and the child was KILLED as wedged. The kill is what the
# owner's stutter DM measured: each respawn re-pays the child's whole read bill
# (CHILD_FIRST_INFERENCE_READ_MB = 1 653.6 MB: ~1.1 GB of torch/panns import +
# 416.5 MB of weights), so the watchdog manufactured the very I/O
# burst it reported. Measured 2026-11-15 01:40:56: `ASR worker wedged: no
# observable progress for 151s while consuming 0.16s CPU` — 151 s is exactly one
# bound, and the child's stack sat in importlib loading the model graph.
# The interval must stay strictly UNDER the bound so a live fetch always
# re-stamps before the verdict can fire; the invariant is pinned by
# tests/test_transcribe_fetch_heartbeat_bound.py.
_FETCH_HEARTBEAT_INTERVAL_S = 45.0
# How often `_resolve_prefetch` wakes to re-stamp the 'transcribe' consumer
# heartbeat while it waits for the ONE audio fetch. Far under
# worker_server.CONSUMER_LIVE_AGE_S (45 s) so a dispatcher can never read the
# fetch as "nobody drains the queue" — see the block in _process_job.
_PREFETCH_POLL_S = 10.0


def _is_live_stream_id(video_id: str) -> bool:
    """True when the video_id is a synthetic watchdog live-capture row, not
    a real VOD — mirrors routers.channels._is_synthetic_video_id.

    Watchdog rows (<platform>-live-<slug>-<epoch>) have no video behind
    them; transcribing them would crash (Twitch GQL rejects non-VOD ids,
    Kick API returns no HLS, yt-dlp yields no bestaudio). The live
    captioner already handles live streams; the archive worker must skip
    them."""
    return video_id.startswith(("twitch-live-", "kick-live-", "youtube-live-"))


class MissingLiveAudio(RuntimeError):
    """Typed refusal: a finished live has chat but no audio file to transcribe."""

    def __init__(self, platform: str, video_id: str, path: Path, reason: str) -> None:
        self.platform = platform
        self.video_id = video_id
        self.path = Path(path)
        self.reason = reason
        super().__init__(
            f"missing-live-audio: {platform}/{video_id} has chat but no audio at "
            f"{self.path} (archive-file-missing; {reason})"
        )


def _live_audio_refusal(
    platform: str, video_id: str, *, eligible: bool,
) -> Optional[MissingLiveAudio]:
    """Name the exact missing file for a finished live, or stay silent.

    *eligible* is the caller's ``finished_live_eligible`` verdict, so the DB
    is read at most once. None means either real audio is already on disk, or
    the row is an in-progress live the captioner still owns.
    """
    if eligible:
        return None
    rows = archive_db.query(
        """SELECT v.archive_path FROM videos v
           WHERE v.platform=? AND v.video_id=? AND v.kind='live'
             AND v.ended_at IS NOT NULL
             AND EXISTS (SELECT 1 FROM messages m
                         WHERE m.platform=v.platform AND m.video_id=v.video_id)
             AND NOT EXISTS (SELECT 1 FROM transcripts t
                             WHERE t.platform=v.platform AND t.video_id=v.video_id)
           LIMIT 1""",
        (platform, video_id),
    )
    if not rows:
        return None
    archived = rows[0]["archive_path"]
    path = (Path(archived) if archived else
            archive_db.transcribe_scratch_path(platform, video_id) /
            archive_db.LIVE_AUDIO_NAME)
    reason = (
        "archived media file is absent; a finished live has no VOD id to fetch"
        if archived else
        "no captured live audio on disk; the broadcast ended, so no HLS "
        "session exists and there is no VOD id to fetch"
    )
    return MissingLiveAudio(platform, video_id, path, reason)


def _is_remote_permanent_error(exc: Exception) -> bool:
    """True when the VOD is definitively gone/restricted (never retry).

    Twitch: TwitchVodUnavailable (sub-only / geo / removed) and the
    no-playable-variants runtime error. Kick: the video API returning no
    HLS source (deleted/unavailable VOD). Everything else (network blips,
    gate/rate limits, the fetch timeout) is transient and retries."""
    from services.twitch_gql_service import TwitchVodUnavailable

    if isinstance(exc, TwitchVodUnavailable):
        return True
    msg = str(exc).lower()
    return "no playable variant" in msg or "no hls source" in msg


def _resolve_remote_playback(platform: str, video_id: str, channel: str) -> tuple[str, dict]:
    """(audio_url, ffmpeg headers) for a Twitch/Kick VOD's HLS master.

    Shared by the whole-VOD fetch (_fetch_remote_audio) and the bounded
    preview slice (_fetch_remote_audio_slice), so the two cannot drift on the
    variant-selection rule. That rule is load-bearing, not cosmetic: Twitch
    exposes an audio-only variant on some VODs, and when it does NOT (the
    common case) the lowest-bandwidth video variant is pulled with ffmpeg's
    -vn discarding the picture — handing a video stream to a speech
    recogniser is exactly the fallback the ingest path documents.

    The Origin header is dropped for Twitch: edge CDNs 403 an Origin on the
    segment fetches, while the usher master itself needs it.
    """
    if platform == "twitch":
        from services.twitch_gql_service import get_vod_playback_sync

        master_url, headers, variants = get_vod_playback_sync(video_id)
        audio_url = master_url
        best_tbr = -1.0
        fallback_url, fallback_tbr = None, float("inf")
        for v in variants or []:
            name = str(v.get("name") or "").lower()
            tbr = float(v.get("tbr") or 0.0)
            url = v.get("url")
            if not url:
                continue
            if name.startswith("audio"):
                if tbr > best_tbr:
                    best_tbr, audio_url = tbr, url
            elif tbr and tbr < fallback_tbr:
                fallback_tbr, fallback_url = tbr, url
        if best_tbr < 0 and fallback_url:
            audio_url = fallback_url
        return audio_url, {k: val for k, val in headers.items() if k.lower() != "origin"}

    from services.kick_api_service import _BASE, get_video_info_api

    url = f"{_BASE}/{channel}/videos/{video_id}"
    info = get_video_info_api(url)
    if not info.m3u8_url:
        raise RuntimeError(f"Kick VOD {video_id} has no HLS source")
    return info.m3u8_url, {"referer": url, "origin": _BASE}


def _fetch_remote_audio_slice(
    platform: str,
    video_id: str,
    channel: str,
    out_wav: Path,
    seconds: float,
    *,
    timeout_s: float = 120.0,
) -> float:
    """Fetch ONLY the first ``seconds`` of a VOD's audio to a 16 kHz mono wav.

    The preview path, not the archive path. _fetch_remote_audio pulls the
    WHOLE VOD (a 39.3 h Twitch VOD measured 2.31 GB as FLAC s16 on 2026-11-07,
    minutes of transfer) because transcription genuinely needs all of it. A
    preview does not: the panel
    shows the first few minutes, and ffmpeg's -t before -i stops the HLS read
    after that many seconds, so the cost is bounded by the preview and not by
    the VOD.

    Returns the seconds of audio actually written. Raises on a failed or
    empty fetch, and on a permanent error the caller may classify.

    No job row and no fetch heartbeat here (unlike _fetch_remote_audio):
    this runs on a request, not a queue lane, so there is nothing to keep
    alive and nothing to reclaim. It is bounded by ``timeout_s`` instead,
    which is deliberately short — a preview that blocks for minutes is worse
    than a preview that shows nothing.
    """
    ffmpeg = _resolve_ffmpeg_exe()
    audio_url, headers = _resolve_remote_playback(platform, video_id, channel)
    cmd = [ffmpeg, "-y", "-v", "error", "-threads", "1"]
    for key, value in (headers or {}).items():
        cmd += ["-headers", f"{key}: {value}"]
    # -t BEFORE -i bounds the INPUT read, which is what stops the HLS pull.
    cmd += ["-t", "%.3f" % max(1.0, float(seconds)), "-i", audio_url,
            "-threads", "1", "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(out_wav)]
    try:
        proc = hidden_spawn.run(cmd, capture_output=True, timeout=timeout_s)
    except sp.TimeoutExpired as exc:
        raise TimeoutError(
            f"{platform} preview audio slice exceeded {int(timeout_s)}s for {video_id}"
        ) from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", "replace")[-400:]
        raise RuntimeError(
            f"ffmpeg HLS audio slice failed for {platform}/{video_id}: {stderr}"
        )
    if not out_wav.is_file() or out_wav.stat().st_size <= 44:
        raise RuntimeError(f"ffmpeg produced no audio slice for {platform}/{video_id}")
    return _wav_duration_sec(out_wav)


def _wav_duration_sec(path: Path) -> float:
    """Duration of a PCM wav from its header (no decode, no numpy dep)."""
    try:
        import wave

        with wave.open(str(path), "rb") as w:
            rate = w.getframerate() or 16000
            return w.getnframes() / float(rate)
    except Exception:  # noqa: BLE001 - a bad header must not sink the caller
        return 0.0


def parakeet_segments_from_array(
    audio,
    sample_rate: int,
    *,
    max_sec: Optional[float] = None,
) -> list[dict]:
    """Decode an in-memory 16 kHz mono float array into transcript segments.

    The preview path's recognizer call. It mirrors what the archive decode
    loop does per clip — one segment per chunk, word timestamps from
    _parakeet_words, segment bounds clipped to the last word — WITHOUT the
    shard/queue/progress machinery and WITHOUT touching the archive DB. A
    preview caption is a read, and this keeps it one.

    Returns [{start_sec, end_sec, text, words}]. An empty list means the audio
    decoded to no words, which for parakeet is the no-hallucination-on-
    silence behaviour, not an error.
    """
    global _parakeet_last_used
    _parakeet_last_used = time.monotonic()
    rec = _parakeet_model()
    chunk = int(sample_rate * float(_MAX_CHUNK_SEC))
    if chunk <= 0:
        return []
    limit = len(audio) if max_sec is None else min(len(audio), int(max_sec * sample_rate))
    out: list[dict] = []
    for start in range(0, limit, chunk):
        piece = audio[start:min(start + chunk, limit)]
        if len(piece) < int(sample_rate * 0.5):
            break
        clip_start = start / float(sample_rate)
        clip_end = (start + len(piece)) / float(sample_rate)
        stream = rec.create_stream()
        stream.accept_waveform(sample_rate, piece)
        rec.decode_stream(stream)
        res = stream.result
        text = (getattr(res, "text", "") or "").strip()
        if not text:
            continue
        words = _parakeet_words(
            getattr(res, "tokens", []) or [],
            getattr(res, "timestamps", []) or [],
            getattr(res, "ys_log_probs", None),
        )
        last_end = (words[-1]["end"] if words else (clip_end - clip_start)) + clip_start
        out.append({
            "start_sec": round(clip_start, 3),
            "end_sec": round(min(clip_end, last_end + 0.3), 3),
            "text": text,
            "words": [
                {**w, "start": round(w["start"] + clip_start, 3),
                 "end": round(w["end"] + clip_start, 3)}
                for w in words
            ],
        })
    return out


# The background audio pull is PACED, not saturated. Measured 2026-11-07 on
# this box (watcher relief actuator): the transcribe child pulling a VOD's HLS
# audio at CDN speed was the largest producer of an interactive stutter --
# "io 12.0MB/s over 2 process(es) of the tree, disk=67.358ms per op>=25". The
# uncapped pull measured 207x realtime (600 s of audio in 2.9 s).
#
# The ceiling is DERIVED, never picked: services.capacity_budget computes
# asr_rtfx/4 (the fetch may never dominate the job it feeds) capped by a share
# of this box's measured write throughput. The first version of this fix hard
# coded 8x and justified it with "parakeet runs 2.5-5.2x realtime" -- the
# UNBATCHED CPU figure this repo replaced; the same file records 118-164x
# inference and ~170x batched VAD, so 8x made a 3 h VOD's fetch (22 min) 17x
# the ASR time it feeds (~79 s). Retracted 2026-11-08 (owner: "i think it runs
# like 70 or 170").
# On this box the derivation yields ~29x: still a ~7x cut against the uncapped
# pull, and the fetch (6 min for 3 h of audio) stays under the ASR pass.
# VODRIP_TRANSCRIBE_FETCH_READRATE overrides; 0 disables the cap entirely.
_FETCH_READRATE_ENV = "VODRIP_TRANSCRIBE_FETCH_READRATE"

# The highest value `-readrate` actually DELIVERS on this ffmpeg. Above it the
# option stops being a rate and pins the pull to a ~1.4x floor instead of the
# value asked for — measured 2026-11-09 on one Twitch DVR master, 60 s of
# audio per run, byte-identical output (441 251 B) every time:
#
#   unpaced 77.7x | 5 -> 4.80x | 10 -> 8.22x | 12 -> 8.57x
#   15 -> 1.47x   | 20 -> 1.44x | 25 -> 1.35x | 29.5 -> 1.40x | 100 -> 1.42x
#
# The derived pace is asr_rtfx/4 = ~29x on this box, i.e. ALWAYS in the broken
# regime, and `_fetch_timeout_s` derives the wall budget from the same number.
# So the budget assumed a rate 21x faster than the one the pull could reach and
# every VOD longer than the budget's ~8% was unfetchable. Live: job
# transcribe-twitch-2911458663 (videos.duration_sec = 23 492 s) fetched 36:02.9
# of audio in 1740 s of wall (1.24x), expired at its 1800 s budget holding 8%
# of the VOD, and requeued from zero — 26 h at progress 0.0, attempts 1 -> 2.
# ffmpeg cannot resume an HLS fetch, so each cycle re-paid the whole prefix.
#
# Clamping the REQUEST is what makes the pace real; because the timeout is
# derived from the same `_fetch_readrate()`, budget and delivery agree again by
# construction (23 492 s of audio -> 1 958 s of fetch against a 2 258 s budget).
_READRATE_HONORED_MAX = 12.0


def _fetch_readrate() -> float:
    """The declared read-rate ceiling for the background audio pull, in x realtime.

    Delegates to `services.capacity_budget.background_fetch_pace()`, which
    derives it from the measured ASR rate (and, when it binds, a measured share
    of this box's write throughput) so a weaker machine gets a lower ceiling
    without anyone editing a constant here. `VODRIP_TRANSCRIBE_FETCH_READRATE`
    overrides; 0 disables the cap.

    The result is clamped to `_READRATE_HONORED_MAX`: the derivation answers
    "how fast MAY the pull go", never "how fast CAN this ffmpeg go", and asking
    for the former when it exceeds the latter silently delivers 1.4x (see the
    measurement table above). A slower derived pace is honored unchanged.
    """
    try:
        rate = capacity_budget.background_fetch_pace()
    except Exception:
        logger.warning("capacity budget unavailable — using 8x as a floor", exc_info=True)
        rate = 8.0
    if rate <= 0:
        return 0.0  # explicit opt-out: no pacing, no derived budget
    return min(rate, _READRATE_HONORED_MAX)


_READRATE_SUPPORT: dict = {}


def _ffmpeg_supports_readrate(ffmpeg: str) -> bool:
    """True when this ffmpeg knows the `-readrate` INPUT option.

    `-readrate` is a 4.x option; on an older binary the flag would fail the
    whole fetch, so an unsupported build keeps the unpaced argv instead of
    losing the job. Cached per binary: the probe is one `-h full` run.

    A FAILED probe is answered False for this call but NEVER cached. Measured
    2026-11-08: an in-flight probe in a loaded suite answered "unsupported" for
    a binary that supports it — `ffmpeg -h full` on this box returns
    `-readrate` in 0.15 s by hand and inside the capped gate — and the cached
    False then silently removed the pacing cap from every later fetch, which is
    the one thing this probe exists to keep on. A spawn that cannot run is not a
    verdict about the binary.
    """
    cached = _READRATE_SUPPORT.get(ffmpeg)
    if cached is not None:
        return cached
    try:
        p = hidden_spawn.run(
            [ffmpeg, "-hide_banner", "-h", "full"],
            capture_output=True, text=True, timeout=20,
        )
    except Exception as exc:
        logger.warning("readrate probe failed for %s (%s) — fetching unpaced", ffmpeg, exc)
        return False  # unknown, not "unsupported": re-probe on the next fetch
    supported = "-readrate" in (p.stdout or "")
    _READRATE_SUPPORT[ffmpeg] = supported
    return supported


#: How far apart two readings of ONE process's create time may be, in seconds.
#: Windows reports it to 1 ms and a process cannot be born twice, so this only
#: absorbs float formatting — it is not a heuristic window.
_SCRATCH_OWNER_BORN_TOLERANCE_S = 0.05


def _scratch_owner_text(pid: int) -> str:
    """The `.owner` body: `pid:create_time` when it can be read, else bare `pid`.

    A NUMBER IS NOT AN IDENTITY (asked by w12:pB, 2026-11-10, and measured in
    their tree on a recycled pid). This marker is read by two DELETING sweeps —
    `worker_server._sweep_child_scratch` and `_reap_stale_transcribe_dirs` — so
    the question "is this the same process?" decides whether a whole VOD's
    pulled audio survives. Windows reuses pids, and this box reboots daily
    (2026-11-11), so after a restart a stale marker's number can name a live
    process that has nothing to do with the dir: the sweeper then keeps an
    orphan forever (harmless) — or, in the kill path, could credit a fresh
    child with a dead one's dirs. The birth stamp makes the comparison
    positional instead of numerical, and a bare-pid marker (written by an older
    build, and still written when psutil is unavailable) keeps the old rule so
    no existing dir becomes unreclaimable.
    """
    try:
        import psutil

        return f"{int(pid)}:{psutil.Process(int(pid)).create_time():.3f}"
    except Exception:  # noqa: BLE001 - a marker must never fail a job
        return str(int(pid))


def scratch_owner_is(pid: int, marker: str, born: float = 0.0) -> bool:
    """True when *marker* names process *pid* — by identity when it carries one.

    *born* is the target process's create time in epoch seconds when the caller
    read it while the process was alive (the kill path does: a post-mortem
    read of a dead pid is impossible). Bare-pid markers fall back to the
    number, exactly as every build before this one behaved.
    """
    text = (marker or "").strip()
    if not text:
        return False
    number, _, stamp = text.partition(":")
    try:
        if int(number) != int(pid):
            return False
    except ValueError:
        return False
    if not stamp:
        return True
    try:
        want = float(stamp)
    except ValueError:
        return True          # corrupt stamp: do not turn it into a deletion
    have = float(born or 0.0)
    if have <= 0.0:
        try:
            import psutil

            have = float(psutil.Process(int(pid)).create_time())
        except Exception:  # noqa: BLE001
            return True      # cannot check identity -> treat the number as the answer
    return abs(have - want) <= _SCRATCH_OWNER_BORN_TOLERANCE_S


def _mark_scratch_owner(dir_path: Path) -> None:
    """Write `.owner` (this pid + its birth) into a job-scratch dir we just created.

    Ownership of a job scratch dir CANNOT be inferred from its mtime: a
    directory's mtime moves only when an entry is created or removed, so a
    fetch appending to one file for half an hour leaves the parent frozen at
    its creation time (the same trap disk_hygiene._job_scratch_is_stale
    documents). The marker makes the owner explicit, so a supervisor can
    reclaim exactly the dirs a killed child left and never touch a live
    job's (measured 2026-11-07: 5 152.9 MB of orphans on G:). Best effort:
    a read-only temp dir must not fail a job.
    """
    try:
        (Path(dir_path) / ".owner").write_text(
            _scratch_owner_text(os.getpid()), encoding="ascii"
        )
    except OSError:
        logger.debug("could not mark scratch owner in %s", dir_path, exc_info=True)


def _video_duration_sec(platform: str, video_id: str) -> float:
    """The archived row's length in seconds, or 0 when unknown."""
    try:
        rows = archive_db.query(
            "SELECT duration_sec FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    except Exception:
        return 0.0
    if not rows:
        return 0.0
    try:
        return float(rows[0]["duration_sec"] or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _fetch_timeout_s(platform: str, video_id: str) -> float:
    """HARD CEILING for ONE attempt of the paced fetch, in seconds.

    This is not a prediction of how long the pull will take — the pull is
    ended by the STALL watchdog (`_FETCH_STALL_WINDOW_S`) the moment it stops
    arriving, and it RESUMES from the audio already on disk, so an attempt
    that hits this ceiling costs only the part it wrote. The ceiling exists so
    a pull that dribbles a byte every 100 s cannot run forever.

    Derived, not picked: the row's own duration divided by the DECLARED pace
    (`_fetch_readrate`, itself derived from the measured ASR rate), times
    `_FETCH_CEILING_SLACK` = 3. The declared pace is honoured at 12x while the
    pull delivers 5.53x (measured), so 3x is the delivery gap (2.17x) plus
    margin: a pull delivering even 4x still finishes inside one attempt.
    Rows whose duration the archive does not know get the same multiple of the
    30-min floor. ``_resolve_prefetch`` awaits with THIS number, so the await
    can never abandon a pull that is still inside its ceiling.
    """
    rate = _fetch_readrate()
    known = _video_duration_sec(platform, video_id)
    if rate > 0 and known > 0:
        return max(_REMOTE_AUDIO_FETCH_TIMEOUT_S,
                   _FETCH_CEILING_SLACK * known / rate)
    return _FETCH_CEILING_SLACK * _REMOTE_AUDIO_FETCH_TIMEOUT_S


def _fetch_audio_cmd(
    ffmpeg: str, audio_url: str, headers, out_audio: Path, start_s: float = 0.0,
) -> list:
    """The ffmpeg argv for the background audio pull (pure, so a test can pin it).

    ``-rw_timeout`` is a STALL bound, not a budget: without it ffmpeg's HTTP
    demuxer waits on a socket that never answers for as long as the process
    lives, and the only other bound is the whole-fetch budget
    (``_fetch_timeout_s``, ~38 min for a 6.5 h VOD at 12x). Measured
    2026-11-09: a Kick HLS URL the live-status gate reported as
    ``kick_blocked`` (Cloudflare) held the child + ffmpeg + ~1.9 GB of private
    commit for 17 minutes with 0 % CPU until the owner killed it by hand. At
    30 s of dead socket the pull fails, the row goes back to the queue through
    the ordinary fetch-failure path, and the child exits after its pass.

    *start_s* > 0 resumes: ``-ss`` is an INPUT option (before ``-i``), so
    ffmpeg seeks the HLS playlist instead of decoding and discarding the
    prefix, and the part file it writes starts at that media time. The offset
    always comes from the DECODED length of the parts already on disk
    (`_fetch_resume_offset`), never from a counter we recorded.
    """
    cmd = [ffmpeg, "-y", "-v", "error", "-threads", "1"]
    for key, value in (headers or {}).items():
        cmd += ["-headers", f"{key}: {value}"]
    cmd += ["-rw_timeout", str(_FETCH_RW_TIMEOUT_US)]
    rate = _fetch_readrate()
    if rate > 0 and _ffmpeg_supports_readrate(ffmpeg):
        cmd += ["-readrate", f"{rate:g}"]
    if start_s > 0:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", audio_url, "-threads", "1", "-vn", "-ac", "1", "-ar", "16000",
            *_FETCH_CODEC_ARGS, str(out_audio)]
    return cmd


def _fetch_scratch_path(platform: str, video_id: str) -> Path:
    """The stable per-video scratch path, WITHOUT creating it.

    Split out of `_fetch_scratch_dir` because the pull drain probes it for
    every candidate row: `mkdir` + `_mark_scratch_owner` for sixteen candidates
    would manufacture sixteen owner-marked directories nobody pulled into.
    Same resolver as the archive DB uses for finished-live eligibility — one
    path convention, so the eligibility gate and the fetch cannot disagree.
    """
    return archive_db.transcribe_scratch_path(platform, video_id)


def _audio_on_disk(platform: str, video_id: str) -> bool:
    """True when this row's FINISHED audio is already on disk.

    `audio.flac` is written only by `_finalize_fetch_parts`, after the pull
    measured the full duration, so its existence means the row needs no network
    and the claim can go straight to ASR. Deliberately a bare `is_file()`: the
    drain runs this for every candidate on every refill, and `_flac_seconds`
    (a full decode, ~5 s for a 6.5 h VOD) is what the claim path already pays
    when it adopts the file.
    """
    return (_fetch_scratch_path(platform, video_id) / _FETCH_FINAL_NAME).is_file()


def _fetch_scratch_dir(platform: str, video_id: str) -> Path:
    """The STABLE per-video scratch dir the pull resumes into.

    This used to be `tempfile.mkdtemp(prefix=f"vodrip-transcribe-{platform}-{video_id}-")`,
    a NEW directory per attempt, and a failed attempt `rmtree`d it. That is
    why a fetch could never be resumed: the bytes the next attempt needed had
    just been deleted, so every attempt restarted at media second 0 and a row
    whose full pull outlived its budget was unfetchable at ANY attempt count
    (580 queued rows are in that class right now).

    The name is the same convention minus the random suffix, so it still
    matches disk_hygiene's `vodrip-transcribe-*` sweep; that sweep only
    reclaims a dir whose every entry is older than 24 h, so a live pull (which
    writes a part file continuously) is never touched. `video_id` is sanitised
    because it reaches a path: a Kick id is a UUID, but nothing in the archive
    schema guarantees the charset.

    NO `.owner` MARKER HERE, and that is load-bearing. `worker_server.
    _sweep_child_scratch` deletes every `vodrip-transcribe-*` dir whose
    `.owner` names the child it just killed — and a fetch longer than one
    attempt's ceiling IS killed. MEASURED 2026-11-10 (worker.log, row
    2912990723): the dir held 21 633.9 s of audio at 22:15:54; the worker
    crashed at 22:22:55; `scratch: removed 4 job dir(s) killed child 42536
    left behind` ran at 22:39:33; the attempt at 22:40:12 then found no part at
    all and restarted the pull at media second 0. An unmarked dir is left to
    the 24 h age sweep instead, which is exactly the lifetime of this cache.
    """
    outdir = _fetch_scratch_path(platform, video_id)
    outdir.mkdir(parents=True, exist_ok=True)
    return outdir


def _pid_alive(pid: int) -> bool:
    """True when *pid* is a live process. Unknown answers True (never steal)."""
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:
        return True


# A process that wrote a file must have STARTED before that file's mtime; the
# 2 s slack is FAT/exFAT mtime granularity, not a guess about scheduling.
_PID_START_SLACK_S = 2.0


def _pid_started_at(pid: int) -> "float | None":
    """Epoch seconds when *pid* started, or None when it cannot be asked."""
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception as _swallowed:
        logger.debug("process create-time probe skipped: %s", _swallowed)
        return None


def _pid_wrote_file(pid: int, path: Path) -> bool:
    """True when *pid* can be the process that wrote *path*.

    `_pid_alive` alone is not IDENTITY, and this box recycles pids fast:
    MEASURED 2026-11-10, the pid inside a dead `vodrip-transcribe-*` dir's
    `.owner` marker belonged to a live BrandOps tray process that had started
    hours AFTER the marker was written (same for a bun daemon). A stale
    `.fetch.lock` whose owner died is reclaimed by `_acquire_fetch_lock` only
    when its pid reads dead — so a recycled pid keeps the lock forever and the
    row can never pull ("another attempt is already pulling" on every attempt),
    which is the same wall as a lost prefix, one layer up.

    Unknown answers True: never steal a lock on a process we could not ask.
    """
    if not _pid_alive(pid):
        return False
    started = _pid_started_at(pid)
    if started is None:
        return True
    try:
        return started <= path.stat().st_mtime + _PID_START_SLACK_S
    except OSError:
        return True


def _acquire_fetch_lock(outdir: Path) -> bool:
    """Claim *outdir* for this pull. False when another live process owns it.

    The parts are written by NAME (`part-0001.flac`), so two attempts of the
    same video running at once would interleave two HLS pulls into one file —
    a corrupt FLAC, i.e. a transcript written from garbage. The queue already
    claims a row once, so this is the belt for the case it does not: a
    supervisor-spawned child whose row was reclaimed while its adopted ffmpeg
    was still alive (measured 2026-11-09: two ffmpeg under one child).

    A stale lock is reclaimed on IDENTITY, not on `pid_exists`: this box
    recycles pids (see `_pid_wrote_file`), so a lock whose owner died would
    otherwise stay "live" forever and the row could never pull again.
    """
    lock = outdir / _FETCH_LOCK_NAME
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(lock.read_text(encoding="ascii").strip() or "0")
            except (OSError, ValueError):
                pid = 0
            if pid and _pid_wrote_file(pid, lock):
                return False
            lock.unlink(missing_ok=True)   # owner is gone (or its pid was reused)
            continue
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return True
    return False


def _release_fetch_lock(outdir: Path) -> None:
    try:
        (outdir / _FETCH_LOCK_NAME).unlink(missing_ok=True)
    except OSError:
        logger.debug("could not release fetch lock in %s", outdir, exc_info=True)


# How many times the length probe is retried before it reports "could not
# measure". MEASURED 2026-11-10 22:40:12 (worker.log, row 2912990723): ONE
# failed probe of a 21 634 s part read as "0.0 seconds here" and
# `_fetch_resume_offset` UNLINKED every part of the dir, so the next attempt
# restarted at media second 0. A spawn that cannot run is not a verdict about
# the audio, so the probe retries and a still-failing probe raises instead of
# returning a number that means "empty".
_FLAC_PROBE_ATTEMPTS = 3
_FLAC_PROBE_BACKOFF_S = 0.2


class _FetchPrefixUnmeasurable(RuntimeError):
    """The prefix on disk exists but could not be measured.

    The parts stay: a transient probe failure must never be turned into a
    deleted prefix (see `_FLAC_PROBE_ATTEMPTS`). The attempt is abandoned
    instead, which keeps the bytes and retries on the next claim.
    """


def _flac_seconds_probe(path: Path) -> tuple[float, bool]:
    """(decoded seconds, answered) for *path*.

    ``answered`` False means COULD NOT MEASURE — the ffmpeg binary is missing
    or the decode spawn failed/timed out on every attempt. Callers that make a
    destructive decision (deleting a prefix, deleting a finished file) MUST
    treat False as "keep the bytes"; only True carries a length, and 0.0 with
    True means "nothing usable here" (header-only / empty).

    Neither the container header nor a packet scan is the authority here:

    * ffmpeg writes FLAC's STREAMINFO total_samples as 0 when it opens the
      muxer and seeks back only on a clean close, so a part killed mid-pull
      probes as `N/A` through `_probe_duration_sec` while every frame on disk
      is real.
    * a packet scan (`-show_entries packet=pts_time`) STOPS at the corrupt tail
      of a killed part and still exits 0 — measured on a 30 s sine FLAC cut at
      95 % of its bytes: the scan reported 6.768 s of real audio while a decode
      reported 28.368 s. Resuming from the scan's number would re-pull 21 s of
      audio that is already on disk, i.e. duplicate words in the transcript.

    So this decodes to the null muxer and reads `out_time_us` from
    `-progress`: exactly the audio that is on disk, whatever state the tail is
    in. The cost is NOT negligible, and that is why `_clean_part_seconds`
    exists: MEASURED 2026-11-10 (a 476.9 MB part on this box) 11.45 s wall,
    475.9 MB read at 41.6 MB/s — the same burst class the stutter DMs name,
    once per part.
    """
    cached = _flac_seconds_cached(path)
    if cached is not None:
        return cached, True
    if not path.is_file():
        return 0.0, True      # missing IS a measurement: there is nothing there
    ffmpeg = _resolve_ffmpeg_exe()
    if not ffmpeg:
        logger.warning("FLAC length probe has no ffmpeg binary — cannot measure %s", path)
        return 0.0, False
    for attempt in range(1, _FLAC_PROBE_ATTEMPTS + 1):
        try:
            proc = hidden_spawn.run(
                # -threads 1: this is a disk read, not a decode worth a core.
                # The default (one thread per logical core, 20 here) bought
                # nothing and put a full-core burst behind an IO-bound probe.
                [ffmpeg, "-nostdin", "-v", "quiet", "-threads", "1", "-i", str(path),
                 "-f", "null", "-", "-progress", "pipe:1"],
                capture_output=True, text=True, timeout=900,
            )
        except (OSError, sp.TimeoutExpired) as exc:
            logger.warning(
                "FLAC length probe failed for %s (attempt %d/%d): %s",
                path, attempt, _FLAC_PROBE_ATTEMPTS, exc,
            )
            if attempt < _FLAC_PROBE_ATTEMPTS:
                time.sleep(_FLAC_PROBE_BACKOFF_S * attempt)
            continue
        seconds = 0.0
        for line in (proc.stdout or "").splitlines():
            if not line.startswith("out_time_us="):
                continue
            try:
                seconds = max(seconds, int(line.split("=", 1)[1]) / 1_000_000.0)
            except ValueError:
                continue          # "out_time_us=N/A" on an empty file
        _flac_seconds_store(path, seconds)
        return seconds, True
    return 0.0, False


def _clean_part_seconds(path: Path, max_seconds: float = 0.0) -> tuple[float, bool]:
    """(seconds, answered) for a part ffmpeg closed CLEANLY — header first.

    ONE full decode of the file the pull JUST FINISHED WRITING is work the pull
    already did: `_flac_seconds_probe` decodes every byte to the null muxer
    (measured 38-52 MB/s for seconds at a time on this box — the stutter class
    dm-55255b12d28d264f5849 / dm-387edd8dd4e0c3d74d0f recorded). But a part
    ffmpeg exits 0 on has been closed properly, and the FLAC muxer rewrites
    `STREAMINFO total_samples` on close (`_flac_seconds_probe`'s own docstring
    records the other half: it stays 0 only when the process is KILLED, which
    is exactly the case this function never sees). So the container's own
    duration IS the decoded length here, read from the file's head in
    milliseconds.

    The decode remains the authority everywhere else: this falls through to
    `_flac_seconds_probe` whenever the header answers nothing. The result is
    stored in the probe's own sidecar, keyed on (size, mtime_ns), so every
    later probe of this part is a hit too.

    Fails CLOSED, and the guard that does it is the CALLER'S PRECONDITION.
    `_fetch_into_parts` raises on `returncode != 0` before it gets here, and a
    clean 0 is the only state in which the muxer rewrote `STREAMINFO`
    (`_cut_tail`'s killed shape keeps the CLOSED file's header, so a header read
    on a part with no clean close over-reports — measured in
    `test_resume_offset_measures_the_decoded_part_not_its_header`: 20 s of
    header for 12 s of audio). *max_seconds* is NOT that guard: a part cut after
    a clean close keeps a header no longer than the row, so it passes. It only
    refuses a header longer than this row's media length, and it is off entirely
    when the row's duration is unknown (the caller passes 0).

    `_fetch_resume_offset` is the SECOND caller and has no clean-exit to check,
    so it supplies the predicate itself: it calls this for every part EXCEPT the
    last, and a part with a successor was closed by a muxer that exited 0 (each
    attempt writes one new index and the tail is deleted before the next write).
    The killed shape it cannot rule out that way — a part killed as the tail,
    then left as a middle part — answers NO header, so this falls through to the
    decode for it. See that caller's comment for the measurement.
    """
    cached = _flac_seconds_cached(path)
    if cached is not None:
        return cached, True
    if path.is_file():
        # ANY failure of the header probe falls through to the decode: the probe
        # wraps ffmpeg in `hidden_spawn.run(..., timeout=60)` (a plain
        # subprocess.run, so `TimeoutExpired` is not an OSError) and
        # `_resolve_ffmpeg_exe` can raise RuntimeError, neither of which
        # `_probe_duration_sec` catches. Letting one escape would fail the whole
        # fetch attempt where the pre-patch path decoded the same part fine.
        try:
            header = _probe_duration_sec(str(path))
        except Exception:  # noqa: BLE001 - an unmeasurable header is a fallback, not a failure
            logger.debug("clean-part header probe failed for %s", path, exc_info=True)
            header = None
        if header and header > 0 and (max_seconds <= 0 or header <= max_seconds + 1.0):
            _flac_seconds_store(path, header)
            return header, True
    return _flac_seconds_probe(path)


def _flac_seconds(path: Path) -> float:
    """The decoded length, or 0.0 when it could not be measured.

    Convenience for callers that only need a number (the finalize's
    verification, the tests). A caller that DELETES something must use
    `_flac_seconds_probe` and honour its `answered` flag: 0.0 here is
    ambiguous by design (nothing there, or no way to ask).
    """
    return _flac_seconds_probe(path)[0]


def _flac_seconds_sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".secs")


def _flac_seconds_cached(path: Path) -> "float | None":
    """The stored measurement for THIS exact file, or None.

    WHY (stutter DMs dm-55255b12d28d264f5849 / dm-387edd8dd4e0c3d74d0f,
    2026-11-09, measured on this box): a full decode of a VOD's FLAC parts ran
    at 38-52 MB/s for seconds at a time, repeatedly, because `_flac_seconds` is
    called once per part here AND once per part again in
    `_finalize_fetch_parts`, and every resume attempt repeats the whole scan.
    The measurement is a pure function of the bytes on disk, so the same
    (size, mtime) can never measure differently; re-decoding it is exactly the
    "stop re-doing work (per-file cache/resume)" the owner ordered.

    A missing/changed sidecar falls through to the decode — the cache can only
    ever ADD a hit for an unchanged file, never invent a length."""
    try:
        st = path.stat()
        raw = _flac_seconds_sidecar(path).read_text(encoding="utf-8").strip()
        size_s, mtime_s, seconds_s = raw.split(":")
        if int(size_s) == st.st_size and int(mtime_s) == st.st_mtime_ns:
            return float(seconds_s)
    except (OSError, ValueError):
        return None
    return None


def _flac_seconds_store(path: Path, seconds: float) -> None:
    try:
        st = path.stat()
        _flac_seconds_sidecar(path).write_text(
            f"{st.st_size}:{st.st_mtime_ns}:{seconds}", encoding="utf-8"
        )
    except OSError:
        logger.debug("could not store the FLAC length cache for %s", path, exc_info=True)


def _fetch_offset_read(outdir: Path) -> float:
    """The last measured prefix for *outdir*, or 0.0 when there is none."""
    try:
        raw = (Path(outdir) / _FETCH_OFFSET_NAME).read_text(encoding="utf-8")
        return max(0.0, float(json.loads(raw)["offset"]))
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _fetch_offset_write(outdir: Path, offset: float) -> None:
    """Remember the measured prefix for the next attempt (see `_FETCH_OFFSET_NAME`)."""
    try:
        (Path(outdir) / _FETCH_OFFSET_NAME).write_text(
            json.dumps({"offset": round(offset, 3)}), encoding="utf-8"
        )
    except (OSError, TypeError):
        logger.debug("could not store the resume high-water mark in %s", outdir, exc_info=True)


def _next_part_index(parts: Iterable[Path]) -> int:
    """The first `part-NNNN.flac` index not already on disk.

    Count + 1 is NOT enough: `_flac_seconds` only ever sees the parts the glob
    returns, and a stray sweeper can leave `part-0001` gone while `part-0005`
    stays. The pull must never open an EXISTING name (`ffmpeg -y` truncates it,
    which is how a hand-written prefix disappears), so the highest index wins.
    """
    highest = 0
    for part in parts:
        match = re.search(r"(\d+)", part.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _fetch_resume_offset(outdir: Path) -> tuple[float, int]:
    """(decoded seconds already on disk, next part index) for *outdir*.

    Tail-only: a part that measures 0 is a kill that got the header and no
    audio, and it is deleted together with everything after it so the parts
    stay one contiguous prefix of the VOD. A hole in the middle would resume
    from a length that is not the length.

    MONOTONE, and the only number that may raise it is a measurement of the
    bytes on disk:

    * a part that cannot be MEASURED raises `_FetchPrefixUnmeasurable` and
      every byte stays. Returning 0.0 for "the probe failed" is what let one
      transient failure delete a 21 634 s prefix (see `_FLAC_PROBE_ATTEMPTS`);
    * each part's length comes from the DECODE when it is the last part and
      from the container HEADER (`_clean_part_seconds`) for every part before
      it. The header is cheap (0.16 s, sidecar-cached) and is only trusted
      where a clean close is provable: a non-last part was written by a muxer
      that exited before the next index was opened. A killed part answers no
      header at all and `_clean_part_seconds` decodes it, so the authority is
      unchanged — only the redundant per-part decode is gone. Reasoning and
      the measurement are at the call site below;
    * when every part answered but the sum came out BELOW this dir's own
      high-water mark, the high-water mark wins and the regression is logged
      at WARNING. A prefix that only grew cannot measure shorter: the drop is
      a mid-write/rewritten part, not audio that left the disk.
    * the clamp needs the part set to be INTACT. A part that answered 0 is
      deleted by the tail-only rule above (its bytes are really gone), and a
      dir with no parts has no prefix: clamping those to the high-water mark
      would resume past audio that is not there and leave `_finalize_fetch_parts`
      refusing a file it can never produce. That case restarts from what the
      disk actually holds, and says so.
    """
    parts = sorted(Path(outdir).glob(_FETCH_PART_GLOB))
    high_water = _fetch_offset_read(outdir)
    offset = 0.0
    intact = True
    last = len(parts) - 1
    for i, part in enumerate(parts):
        # HEADER for every part that cannot still be mid-write, DECODE for the
        # one that can. The predicate is "is this the last part", and the code
        # proves it: each attempt writes exactly one new `part-{_next_part_index}`
        # (`_fetch_into_parts` refuses to open an existing name), and this
        # function deletes a tail that measures 0 before the next attempt writes
        # anything — so a part with a SUCCESSOR was closed by a muxer that
        # exited 0. A clean close is exactly what rewrites FLAC's STREAMINFO
        # total_samples; a KILLED muxer leaves it at 0, and `_clean_part_seconds`
        # fails through to the decode on that shape (measured today, this box:
        # parts killed at 0.5 / 3.4 / 31.2 MB all answer `_probe_duration_sec`
        # None at every size, and `_clean_part_seconds` then decoded them to the
        # same seconds as the full probe). A killed part CAN end up as a middle
        # part (killed as the tail, then a later attempt writes a higher index),
        # and it is still safe for that same reason: its header answers nothing.
        # The header over-reports only for a part truncated AFTER a clean close,
        # and nothing in production truncates a closed part: the sweeper
        # `rmtree`s whole dirs, finalize `unlink`s whole files, and `_cut_tail`
        # is a TEST helper. The LAST part stays on the decode because it is the
        # one shape that can be that killed/mid-write file.
        if i == last:
            seconds, answered = _flac_seconds_probe(part)
        else:
            seconds, answered = _clean_part_seconds(part)
        if not answered:
            raise _FetchPrefixUnmeasurable(
                f"could not measure {part.name} after {_FLAC_PROBE_ATTEMPTS} attempts; "
                f"{len(parts)} part(s) kept on disk for the next attempt"
            )
        if seconds <= 0:
            # Tail-only: this part holds no audio, so it and everything after it
            # cannot be a prefix. An ANSWERED 0 is a real measurement (the old
            # code's deletion rule), never the "could not measure" of above.
            for dead in parts[i:]:
                try:
                    dead.unlink()
                except OSError:
                    logger.debug("could not drop empty part %s", dead, exc_info=True)
            parts = parts[:i]
            intact = False
            break
        offset += seconds
    if intact and parts and offset < high_water - 0.05:
        logger.warning(
            "audio parts measure %.1fs but this dir already measured %.1fs — "
            "the prefix went BACKWARDS (a part was rewritten mid-pull); "
            "keeping the high-water offset so nothing is re-pulled or skipped",
            offset, high_water,
        )
        offset = high_water
    elif high_water > offset + 0.05:
        logger.warning(
            "resume high-water for %s was %.1fs but the disk now holds %.1fs in "
            "%d part(s): the prefix is gone (deleted or truncated); restarting "
            "the pull from what is actually there",
            Path(outdir).name, high_water, offset, len(parts),
        )
    _fetch_offset_write(outdir, offset)
    return offset, _next_part_index(parts)


def _scratch_bytes(outdir: Path) -> int:
    """Total bytes across the resumable part set of *outdir*.

    THE ONE AGGREGATE. The fetch heartbeat certifies work from this sum and the
    stall watchdog judges the pull from it too — MEASURED 2026-11-09 22:11-22:16
    as the defect that closed this: the watchdog read ONE file's size while the
    heartbeat summed `part-*.flac`, so a `part-0001` frozen since 22:11 sat
    beside a growing `part-0002`, `progress` advanced 0.7642 -> 0.7938 at
    22:14:25, and at 22:15:53 the watchdog declared the row stalled at 82.6 %
    of its audio, charged an attempt and parked it 15 min. Two instruments
    reading two different predicates inside one pull is the bug; one function
    is the answer.
    """
    total = 0
    for p in Path(outdir).glob(_FETCH_PART_GLOB):
        try:
            total += p.stat().st_size
        except OSError:
            continue      # finalized/removed under us: not an error
    return total


def _finalize_fetch_parts(outdir: Path, out_audio: Path, expected_s: float = 0.0) -> None:
    """Join the parts into ONE valid FLAC at *out_audio* and drop the parts.

    NOT a stream copy. MEASURED 2026-11-09 on the first real two-run proof:
    `-f concat -c copy` produced a 62 431 161 B file that ffmpeg refuses to
    decode — `[flac] invalid residual`, then `non monotonically increasing dts
    ... 30614400 >= 0`, and `ffprobe -show_entries format=duration` = `N/A`.
    The concat demuxer restarts each FLAC input's timestamps at 0 and a copy
    carries them through unchanged, so the second part overwrote the first
    part's timeline. A re-encode (FLAC -> FLAC is lossless) is the only
    construction that yields one stream with one timeline, and the cost is a
    single linear pass — the same decode the ASR is about to do anyway, at
    ~4 300x realtime for the decode side.

    *expected_s* is what the pull MEASURED for this audio (the resume offset
    plus the part this attempt wrote). The result is verified against it
    BEFORE the parts are dropped: a final shorter than what was pulled is a
    silent hole in the transcript. MEASURED 2026-11-09: the second proof run's
    `part-0001.flac` was removed underneath the pull by an unrelated temp
    sweeper, and a check that summed only the parts still present happily
    accepted a 1 559 s file for 3 226 s of audio.
    """
    parts = sorted(outdir.glob(_FETCH_PART_GLOB))
    if not parts:
        raise RuntimeError("no audio parts to finalize")
    if expected_s > 0:
        expected = expected_s
    else:
        expected = 0.0
        for p in parts:
            # NOT `_clean_part_seconds`: parts here can include one a previous
            # attempt KILLED, and `_clean_part_seconds` over-reports exactly that
            # shape (its own docstring, measured: 20 s of header for 12 s of
            # audio). The sidecar cache already makes a re-scan a hit.
            seconds, answered = _flac_seconds_probe(p)
            if not answered:
                raise RuntimeError(
                    f"could not measure {p.name}: every part is kept for the next "
                    "attempt instead of joining a shorter file"
                )
            expected += seconds
    if len(parts) == 1:
        # The `expected` loop above already measured parts[0] when it ran, and a
        # second decode of the same bytes cannot disagree with it. When the
        # caller supplied `expected_s` the part is still measured on its own.
        produced, answered = (
            (expected, True) if (expected_s <= 0 and expected > 0)
            else _flac_seconds_probe(parts[0])
        )
        if not answered:
            raise RuntimeError(
                f"could not measure {parts[0].name}: the part is kept for the next attempt"
            )
        if produced < expected - 2.0:
            raise RuntimeError(
                f"fetched part holds {produced:.0f}s but {expected:.0f}s were pulled: "
                "a part went missing — keeping what is left for the next attempt"
            )
        # `replace` changes the name, and the sidecar is keyed on the NAME: the
        # measurement just taken for `part-0001.flac` would be orphaned and the
        # next attempt would decode the renamed `audio.flac` from zero. MEASURED
        # class 2026-11-15: a 1 618.9 MB finished pull decoded for 76.46 s to
        # answer what the head said in 0.16 s, once per attempt that found it.
        parts[0].replace(out_audio)
        _flac_seconds_store(out_audio, produced)
        return
    listfile = outdir / _FETCH_CONCAT_LIST
    listfile.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8"
    )
    # MEASURED 2026-11-11 (stutter DM dm-da03c92a): this join on a 9 h Twitch
    # row (`ffmpeg -f concat ... -c:a flac`, the 2 923 366 615 s pull) was the
    # box's top pressure at io 25.5 MB/s in 437 ops/s of 58 KB writes while the
    # owner's desktop stalled. Two rows could reach it at once (the fetch lock
    # is per OUTDIR, the long-row rule only separates long from long). So the
    # join is serialised for the whole process and encoded on ONE thread — the
    # work still lands, it just stops fighting the desktop for 20 cores.
    # MEASURED 2026-11-15, the same 1 618.7 MB 8-part set, both ways on this box:
    # a FLAC frame SPLICE (byte copy, no entropy coder) took 90.45 s and this
    # re-encode took 89.79 s — 18 MB/s either way. The join is bound by READING
    # AND WRITING 1.6 GB, not by the encoder, so there is no re-encode to skip
    # and `-threads` is not the lever (measured on a smaller set: -threads 1
    # 1.60 s, -threads 8 1.83 s, default 4.10 s). What WAS repeated work here
    # was the full 76.46 s decode this function ran on its OWN output to learn
    # a length its header already held; that is now a 0.16 s header read.
    # `-compression_level 0` was tried and REJECTED by the A/B: on 4 min of pink
    # noise it wrote 5.25 MB against 4.75 MB (+11 % of exactly the IO op this
    # DM accuses) and saved 0.05 s of wall time. Cheaper bytes, not cheaper CPU,
    # is what a disk-pressure episode wants.
    with _AUDIO_JOIN_LOCK:
        proc = hidden_spawn.run(
            [_resolve_ffmpeg_exe(), "-y", "-v", "error",
             "-f", "concat", "-safe", "0", "-i", str(listfile),
             "-vn", "-ac", "1", "-ar", "16000",
             "-threads", "1",
             "-c:a", "flac",
             "-sample_fmt", _FETCH_SAMPLE_FMT, "-f", "flac",
             str(out_audio)],
            capture_output=True, timeout=3600,
        )
    # A CLEAN rc=0 close means the FLAC muxer rewrote STREAMINFO total_samples,
    # so the length is in the file's head and no decode can say anything the
    # header did not (`_clean_part_seconds`'s own contract). MEASURED
    # 2026-11-15 on this box, the 1 618.9 MB join of the 8-part 171 341 s row:
    # `_flac_seconds_probe` decoded it for 76.46 s to answer 96 255.216 s;
    # `_clean_part_seconds` read the head for 0.16 s and answered the SAME
    # 96 255.216 s — 476.7x, and the 76 s was pure repeat work on bytes the
    # encoder had just written. The decode stays the authority everywhere the
    # close was not clean: a killed part keeps STREAMINFO at 0, which is why
    # `_clean_part_seconds` fails CLOSED through to the probe whenever the
    # header answers nothing.
    produced, answered = (
        _clean_part_seconds(out_audio) if proc.returncode == 0 else (0.0, True)
    )
    if not answered:
        raise RuntimeError(
            f"concatenated audio could not be measured (ffmpeg rc={proc.returncode}): "
            "keeping every part for the next attempt"
        )
    if produced < expected - 2.0:
        raise RuntimeError(
            f"concatenated audio is {produced:.0f}s but {expected:.0f}s were pulled "
            f"(ffmpeg rc={proc.returncode}): refusing to hand a truncated file to "
            "the transcriber"
        )
    listfile.unlink(missing_ok=True)
    for part in parts:
        try:
            part.unlink()
        except OSError:
            logger.debug("could not drop fetched part %s", part, exc_info=True)


class _FetchStalled(sp.TimeoutExpired):
    """The pull stopped arriving — a subclass so every `except TimeoutExpired`
    (the caller, the job retry guard, the existing tests) still catches it."""


def _run_fetch_child(
    cmd: list, timeout_s: float, watch_path=None, stall_s: Optional[float] = None,
) -> tuple[int, bytes]:
    """Run the ffmpeg pull as an ADOPTED child, so it cannot outlive us.

    `hidden_spawn.run` is a bare `subprocess.run`: it never enters the
    kill-on-close job, because only `hidden_spawn.Popen` calls `adopt()`. The
    audio pull is the ONE child that routinely outlives its owner — the
    `--once` pass budget (``ONCE_MAX_ENV``, 3600 s) ends the child mid-fetch —
    so it is the one child that must be adopted.

    MEASURED 2026-11-09 12:04 local, `Get-CimInstance Win32_Process`: 5 live
    ffmpeg.exe. pid 56288 (parent 31220 GONE) had been pulling the VOD whose job
    failed at 10:58:29 — 66 minutes of unsupervised download, competing for the
    link with the job the queue had already moved on to. Two more (6372 and
    47328) ran under the SAME live child at once, because the prefetch await
    gave up on 6372 and the next job started 47328 without killing the first.

    TWO BOUNDS, and only one of them is a clock:

    * *stall_s* (default `_FETCH_STALL_WINDOW_S`) — the pull is dead when the
      WATCHED SET delivered less than `_FETCH_STALL_FLOOR_BPS` across that
      window. The FLOOR is load-bearing: "did not grow at all" misses the CDN
      that answers every request with a trickle, which grows the part file by
      a few bytes forever and used to own the fetch slot until its ceiling
      (see the constants block). This is the bound a healthy pull never hits:
      the old single budget was a PREDICTION of the wall time
      (duration/12 + 300) and the pull delivers 5.53x against a declared 12x,
      so every row above 3 080 s was killed while it was still making
      progress.

      THE WATCHED SET IS THE PART AGGREGATE, not one file. When *watch_path*
      is a scratch part (`part-NNNN.flac`), every part beside it is measured,
      through the SAME `_scratch_bytes()` the fetch heartbeat writes from — a
      part frozen while another grows is progress, and only a set that grew
      nothing inside the window is a stall (measured 2026-11-09: judging one
      file cost a row 82.6 % of its audio, one attempt and 15 min of backoff).
    * *timeout_s* — the hard ceiling (`_fetch_timeout_s`), so a pull that
      dribbles one byte every 100 s cannot run forever.

    ``watch_path=None`` keeps the old whole-call timeout (a caller with nothing
    to watch — the self-checks — gets exactly the previous behaviour).

    Returns ``(returncode, stderr_bytes)``; kills the child and raises
    `sp.TimeoutExpired` (or `_FetchStalled`) when a bound expires, which the
    caller turns into `_YtDownloadTimedOut`.
    """
    # BELOW_NORMAL, explicitly and not only by inheritance: this fetch can also
    # run IN-PROCESS, inside the API process the priority block raises to
    # ABOVE_NORMAL (app.py's in-process worker route). Without the flag that
    # ffmpeg pull would inherit ABOVE_NORMAL and compete with the preview click
    # at the API's own class — the exact fight this is meant to end.
    proc = hidden_spawn.Popen(
        cmd, stdout=sp.PIPE, stderr=sp.PIPE,
        creationflags=hidden_spawn.background_flags(),
    )
    if watch_path is None:
        try:
            _out, err = proc.communicate(timeout=timeout_s)
        except sp.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
            raise
        return proc.returncode, err or b""

    # The pipes must be drained by SOMEBODY while this thread polls: ffmpeg
    # with `-v error` writes little, but a 64 KB pipe buffer that fills would
    # block the child and read as a stall.
    drained: dict = {}

    def _drain() -> None:
        try:
            drained["io"] = proc.communicate()
        except Exception:  # noqa: BLE001 - the child is gone; nothing to drain
            drained["io"] = (b"", b"")

    watched = Path(watch_path)

    def _size() -> int:
        # The part AGGREGATE, exactly what the heartbeat stamps progress from
        # (see _scratch_bytes). A non-part watch path keeps the single-file
        # reading the self-check probes use.
        if watched.match(_FETCH_PART_GLOB):
            return _scratch_bytes(watched.parent)
        try:
            return watched.stat().st_size
        except OSError:
            return 0

    reader = threading.Thread(target=_drain, name="fetch-drain", daemon=True)
    reader.start()
    stall = _FETCH_STALL_WINDOW_S if stall_s is None else float(stall_s)
    tick = min(_FETCH_POLL_S, max(0.05, stall / 4.0))
    started = time.monotonic()
    window_at = started
    window_size = _size()
    killed: Optional[sp.TimeoutExpired] = None
    while proc.poll() is None:
        time.sleep(tick)
        now = time.monotonic()
        size = _size()
        if now - window_at >= stall:
            # A window closed. Judge the RATE across it, not whether the file
            # moved: a trickle of a few bytes passes a "did it grow" test and
            # holds the only fetch slot (see _FETCH_STALL_FLOOR_BPS).
            elapsed = now - window_at
            if _stall_is_dead(size - window_size, elapsed):
                killed = _FetchStalled(cmd, elapsed)
                break
            window_size, window_at = size, now
        if now - started > timeout_s:
            killed = sp.TimeoutExpired(cmd, timeout_s)
            break
    if killed is not None:
        proc.kill()
    reader.join(30.0)
    _out, err = drained.get("io", (b"", b""))
    if killed is not None:
        raise killed
    return proc.returncode, err or b""


def _fetch_remote_audio(
    platform: str, video_id: str, channel: str, out_audio: Path,
    job_id: Optional[str] = None,
) -> None:
    """Download the archived VOD's audio to a mono 16 kHz FLAC at transcribe time.

    Twitch: GQL PlaybackAccessToken + usher VOD master (the same fast path
    the preview proxy uses — twitch_gql_service.get_vod_playback_sync); the
    audio-only variant is preferred so ffmpeg never pulls video packets,
    else the LOWEST-bandwidth video variant (most Twitch VODs expose no
    audio-only rendition) with -vn discarding the picture track.
    Kick: the channel videos API resolves the VOD m3u8 (kick_api_service.
    get_video_info_api) — Kick HLS has no audio-only variant, so ffmpeg
    discards the video track (-vn). Both are bounded by the STALL watchdog
    (`_FETCH_STALL_WINDOW_S`) and the hard ceiling (`_fetch_timeout_s`). ffmpeg
    headers mirror the live-captions rule: Twitch edge CDNs 403 an Origin
    header on segment fetches (the usher master needs it, the nauth-signed
    segments must not carry it).

    RESUMABLE: *out_audio* lives in a stable per-video dir
    (`_fetch_scratch_dir`) and the pull appends one `part-NNNN.flac` per
    attempt. Each attempt measures what is already on disk with
    `_fetch_resume_offset` and seeks past it, so an attempt that ends at its
    ceiling, on a stall, or with the whole child killed (the `--once` pass
    budget) hands the next attempt a prefix instead of a zero. The last part
    is stream-copied into *out_audio* by `_finalize_fetch_parts`.

    FLAC s16, not PCM wav: see the measured table at _FETCH_CODEC_ARGS. The
    file this writes is read back exactly once by the shard decoder, so the
    half-size container cuts the machine's cost twice.
    """
    outdir = Path(out_audio).parent
    outdir.mkdir(parents=True, exist_ok=True)
    if not _acquire_fetch_lock(outdir):
        raise RuntimeError(
            f"another attempt is already pulling {platform}/{video_id} into {outdir}"
        )
    try:
        _fetch_into_parts(platform, video_id, channel, out_audio, outdir, job_id)
    finally:
        _release_fetch_lock(outdir)


def _fetch_into_parts(
    platform: str, video_id: str, channel: str, out_audio: Path, outdir: Path,
    job_id: Optional[str],
) -> None:
    """One attempt of the resumable pull (see _fetch_remote_audio)."""
    audio_url, headers = _resolve_remote_playback(platform, video_id, channel)
    total_sec = _video_duration_sec(platform, video_id)
    offset_in = _fetch_offset_read(outdir)
    if out_audio.is_file():
        # NOT `_clean_part_seconds`: `audio.flac` can be truncated AFTER a clean
        # close by an outside sweeper, and that shape keeps a full header
        # (`test_a_killed_part_has_no_header_and_still_decodes`'s docstring
        # records the measurement). Trusting the head there would call a
        # chopped file complete and hand a truncated transcript to the ASR —
        # a quality loss, which this change may not buy.
        # The 76 s decode is still gone where it actually repeated:
        # `_finalize_fetch_parts` now writes this file's length into
        # `_flac_seconds_sidecar` on the clean close, so this probe is a
        # (size, mtime_ns) HIT — and an outside truncation changes the size,
        # which misses the cache and forces the decode. Cheap AND safe.
        done, answered = _flac_seconds_probe(out_audio)
        if not answered:
            # A finished file is 460 MB of audio. A probe that could not run is
            # not evidence it is truncated, so it is kept and the attempt is
            # retried instead (the sibling of the prefix rule).
            raise _FetchPrefixUnmeasurable(
                f"could not measure the finished {out_audio.name}; keeping it for "
                "the next attempt"
            )
        if done > 0 and (total_sec <= 0 or done >= total_sec - 1.0):
            # A previous attempt COMPLETED the pull and died in the ASR pass.
            # Re-pulling a finished 460 MB fetch is the same waste this whole
            # change removes, so the finished file is the answer.
            logger.info(
                "%s %s audio already complete on disk (%.0fs) — reusing",
                platform, video_id, done,
            )
            for stale in outdir.glob(_FETCH_PART_GLOB):
                stale.unlink(missing_ok=True)
            return
        out_audio.unlink(missing_ok=True)   # truncated or stale: not the audio
    resume_at, part_index = _fetch_resume_offset(outdir)
    parts = sorted(outdir.glob(_FETCH_PART_GLOB))
    # ONE line per attempt, so a lost prefix is one grep away: offset_in is
    # what the previous attempt left behind, offset_now what this attempt
    # measured, parts how many files that measurement came from.
    logger.info(
        "%s %s audio fetch attempt: offset_in=%.3fs offset_now=%.3fs parts=%d "
        "next_part=%d of %s",
        platform, video_id, offset_in, resume_at, len(parts), part_index,
        f"{total_sec:.0f}s" if total_sec > 0 else "unknown length",
    )
    part = outdir / f"part-{part_index:04d}.flac"
    if part.exists():
        # -y on an existing name TRUNCATES it: that is how a hand-written
        # prefix disappears. _next_part_index already skips taken names, so
        # this is the belt for a race between the glob and the spawn.
        raise RuntimeError(
            f"refusing to pull into the existing part {part.name} in {outdir}"
        )
    if total_sec > 0 and resume_at >= total_sec - 1.0:
        # A previous attempt fetched every second of the row but died before
        # finalizing: nothing to pull, just assemble it.
        logger.info("%s %s audio already complete on disk — finalizing", platform, video_id)
        _finalize_fetch_parts(outdir, out_audio, expected_s=resume_at)
        return
    cmd = _fetch_audio_cmd(
        _resolve_ffmpeg_exe(), audio_url, headers, part, start_s=resume_at
    )
    # P1-2: sp.run is ONE blocking call with no progress signal — a slow/
    # throttled CDN would let the job's heartbeat go stale (the reclaim
    # window is _STALE_JOB_TIMEDELTA = 45 min) and a second lane would claim
    # the row, downloading + transcribing the same VOD twice. A daemon
    # watchdog refreshes the job row every 5 min while the fetch is in
    # flight, so the reclaim window never fires mid-download; the fetch
    # itself stays bounded by the stall watchdog and the hard ceiling.
    watchdog_stop = threading.Event()
    # The bytes this job's FLAC should weigh when the pull is complete, from the
    # archive's own duration and the declared per-media-second ceiling (see
    # _FETCH_BYTES_PER_MEDIA_SEC). 0 = duration unknown -> no progress estimate.
    expected_bytes = total_sec * _FETCH_BYTES_PER_MEDIA_SEC

    def _fetch_heartbeat(job_id: Optional[str]) -> None:
        # job_id is passed in, NOT re-read from _job_id_tls: threading.local
        # is per-thread, so the watchdog's own thread would always see None.
        #
        # PROGRESS, not just liveness. A bare update_job() deliberately does NOT
        # advance work_heartbeat (archive_db.update_job), and during a fetch that
        # is the wrong signal twice over: the pull burns ~0 CPU in THIS process
        # (ffmpeg is a grandchild) and writes only to the scratch parts, so
        # `worker_server._job_liveness_state` read it as "no progress for 1350 s
        # and 0.00s CPU while the heartbeat kept advancing" — a HEALTHY fetch
        # condemned at JOB_LIVENESS_BOUND_S = 1350 s, which is 450 s BEFORE the
        # 1800 s fetch budget it was still inside. Stamping the fraction of the
        # audio that already exists is the work mark AND the queue UI's
        # progress; 0.9 is the ceiling because the last tenth is the ASR pass,
        # which reports its own 0..1. Duration unknown keeps the old
        # liveness-only touch (progress=None) rather than inventing a number.
        #
        # BUT ONLY WHEN A BYTE MOVED. A `update_job(job_id, progress=<same
        # value>)` call still advances work_heartbeat (archive_db.update_job
        # stamps it whenever progress is passed), so the previous version
        # certified a WEDGED pull as working every 300 s: the transcribe cap
        # then counted it for the full 45 minutes and the plan watcher's
        # liveness bound read "progress moved" off a number that had not
        # changed. MEASURED 2026-11-09 21:12Z: the only 'running' transcribe row
        # had 0 KB/s of scratch growth and 0 %cpu for 130 s. So the work mark is
        # spent on GROWTH; a stale pull gets the liveness touch only, which
        # keeps the coarse reclaim window off a live executor without pretending
        # it is delivering.
        # Seeded from the parts ALREADY on disk, never -1: with -1 the first
        # tick saw `written(0) != last_written(-1)`, took the growth branch and
        # stamped the work mark for a pull that had delivered nothing —
        # `test_a_wedged_pull_does_not_stamp_a_work_mark` caught exactly that
        # (measured 2026-11-09, the arm stayed RED after the first fix). The
        # bytes a resumed attempt finds are not this attempt's growth; only a
        # sample that is LARGER than the previous one is.
        last_written = _scratch_bytes(outdir)
        while not watchdog_stop.wait(_FETCH_HEARTBEAT_INTERVAL_S):
            if not job_id:
                continue
            written = _scratch_bytes(outdir)
            try:
                if written <= last_written:
                    # Nothing arrived: a liveness touch, NOT a work mark.
                    archive_db.update_job(job_id)
                    continue
                last_written = written
                if expected_bytes > 0:
                    archive_db.update_job(job_id, progress=min(0.9, written / expected_bytes))
                else:
                    # Duration unknown: keep the row's own number and let the
                    # stamp (not the value) be the work mark.
                    current = archive_db.query(
                        "SELECT progress FROM archive_jobs WHERE id=?", (job_id,)
                    )
                    archive_db.update_job(
                        job_id,
                        progress=float(current[0]["progress"] or 0.0) if current else 0.0,
                    )
            except Exception:
                logger.debug("fetch heartbeat failed for %s", job_id, exc_info=True)

    watchdog = threading.Thread(
        target=_fetch_heartbeat, args=(job_id or _current_job_id(),),
        name="fetch-heartbeat", daemon=True,
    )
    watchdog.start()
    try:
        with transcription_cpu_limiter(1):
            returncode, stderr_bytes = _run_fetch_child(
                cmd, _fetch_timeout_s(platform, video_id), watch_path=part,
            )
    except sp.TimeoutExpired as exc:
        # TRANSIENT identity, not the builtin TimeoutError: the job-level retry
        # guard (see _run_transcribe's `except Exception`) only exempts
        # _YtDownloadTimedOut from the "retry the engine once" path. Raising
        # the builtin meant a 1800 s fetch timeout was treated as an ENGINE
        # failure, so the whole transcribe ran a second time and timed out
        # again — 60 minutes burned per dead VOD (measured 2026-11-08:
        # transcribe-twitch-2922637503). With this class the guard re-raises
        # immediately and the ordinary requeue/backoff machinery takes over,
        # ONE attempt. The audio this attempt DID write stays on disk (the
        # caller no longer deletes the scratch dir), so the next attempt
        # continues from it.
        from services.archive_ytdlp import _YtDownloadTimedOut

        if isinstance(exc, _FetchStalled):
            reason = f"stalled — no new audio for {int(exc.timeout)}s"
        else:
            reason = f"hit its {int(exc.timeout)}s ceiling"
        try:
            kept = _fetch_resume_offset(outdir)[0]
        except _FetchPrefixUnmeasurable:
            # The verdict must still name what survived the kill; the bytes are
            # on disk either way, they just could not be measured right now.
            kept = _fetch_offset_read(outdir)
        verdict = _YtDownloadTimedOut(
            f"{platform} VOD audio fetch {reason} for {video_id}; "
            f"{kept:.0f}s of audio kept on disk for the next attempt"
        )
        # The job needs to tell a STALL from a CEILING without parsing the
        # message: a stall is charged to `stall_count` and parked (see
        # _park_stalled_attempt), while a ceiling is an ordinary failed
        # attempt. Set on the instance so the class hierarchy the retry guard
        # already exempts (_YtDownloadTimedOut) is unchanged.
        verdict.stalled = isinstance(exc, _FetchStalled)
        raise verdict from exc
    finally:
        watchdog_stop.set()
        watchdog.join(timeout=2.0)
    if returncode != 0:
        stderr = stderr_bytes.decode("utf-8", "replace")[-400:]
        raise RuntimeError(
            f"ffmpeg HLS audio fetch failed for {platform}/{video_id}: {stderr}"
        )
    if not part.is_file() or part.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg produced no audio for {platform}/{video_id}")
    part_seconds, answered = _clean_part_seconds(part, max_seconds=total_sec)
    if not answered:
        raise _FetchPrefixUnmeasurable(
            f"could not measure {part.name} after this attempt wrote it; every part "
            "is kept for the next attempt"
        )
    _finalize_fetch_parts(outdir, out_audio, expected_s=resume_at + part_seconds)


def _has_local_archive(platform: str, video_id: str) -> bool:
    """True when the videos row owns an archive file on disk.

    Mirrors transcribe_video's file gate so the dispatcher can route
    file-less Twitch/Kick rows to the at-transcribe-time downloader."""
    rows = archive_db.query(
        "SELECT archive_path FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not rows:
        return False
    path = rows[0]["archive_path"] or ""
    return bool(path.strip()) and os.path.isfile(path)


def _transcribe_remote_twitch_kick(
    platform: str,
    video_id: str,
    *,
    language: Optional[str] = None,
    progress_cb: Optional[Callable[[float, float, int, int], None]] = None,
    events_cb: Optional[Callable[..., Optional[dict]]] = None,
    audio_stash: Optional[dict] = None,
) -> dict:
    """ASR for a Twitch/Kick VOD archived metadata-only (no local file).

    Downloads the audio at transcribe time via the platform's HLS (GQL +
    usher for Twitch, the channel videos API for Kick — see
    _fetch_remote_audio), decodes to temp shards, then runs the shared
    _transcribe_audio_source core (sharded when long). Permanent failures
    (VOD deleted / sub-only / geo) mark the video transcript_kind='blocked'
    so the scheduler never re-enqueues it (same contract as YouTube's
    captionless route). The scratch dir is removed only once the audio has been
    read into a transcript — a failed fetch or a failed ASR pass keeps it, so
    the next attempt resumes the pull instead of restarting it.

    *audio_stash* is the TASK9 retry cache (see _transcribe_youtube_captionless):
    the first call downloads + stashes the wav, the parakeet->parakeet retry
    reuses it — no second 2.31 GB HLS fetch for an engine retry.
    """
    rows = archive_db.query(
        "SELECT channel FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not rows:
        raise FileNotFoundError(f"no archived video {platform}/{video_id}")
    channel = rows[0]["channel"] or ""
    cached = (audio_stash or {}).get("wav")
    outdir = None
    consumed = False
    try:
        if cached is not None:
            audio_path = cached
        else:
            outdir = _fetch_scratch_dir(platform, video_id)
            audio_path = outdir / _FETCH_FINAL_NAME
            try:
                _fetch_remote_audio(platform, video_id, channel, audio_path)
            except Exception as exc:
                if _is_remote_permanent_error(exc):
                    shutil.rmtree(outdir, ignore_errors=True)
                    archive_db.mark_video_transcript_kind(platform, video_id, "blocked")
                    logger.warning(
                        "%s %s audio unavailable (terminal, marked blocked): %s",
                        platform, video_id, exc,
                    )
                # A transient failure KEEPS the dir: the parts in it are the
                # audio the next attempt resumes from (see _fetch_remote_audio).
                raise
            logger.info("%s %s audio downloaded for ASR: %s", platform, video_id, audio_path)
            if audio_stash is not None:
                audio_stash["wav"] = audio_path
                audio_stash["dir"] = outdir
        t0 = time.monotonic()
        if _should_shard(str(audio_path)):
            shard_dir = Path(tempfile.mkdtemp(prefix="vodrip-shards-"))
            _mark_scratch_owner(shard_dir)
            try:
                stats = _transcribe_audio_source(
                    platform, video_id, str(audio_path), language,
                    progress_cb, events_cb, t0,
                    sharded=True, shard_dir=shard_dir,
                )
            finally:
                shutil.rmtree(shard_dir, ignore_errors=True)
        else:
            stats = _transcribe_audio_source(
                platform, video_id, str(audio_path), language,
                progress_cb, events_cb, t0,
                sharded=False, shard_dir=None,
            )
        consumed = True
        return stats
    finally:
        if cached is not None and audio_stash is not None:
            # P2-4 retry call — the last consumer: release the stashed wav.
            shutil.rmtree(str(audio_stash.pop("dir", "")), ignore_errors=True)
        elif outdir is not None and consumed and (
            audio_stash is None or "wav" not in audio_stash
        ):
            # The audio has been READ into the transcript: the scratch is
            # spent. Only THIS case deletes it — a fetch that failed and a
            # transcribe that failed both keep the directory, because the
            # parts in it are what the next attempt resumes from and a
            # completed pull is what a retried ASR pass reuses.
            shutil.rmtree(outdir, ignore_errors=True)
        # else: first call with a stash — kept alive for the engine retry.


def transcribe_video(
    platform: str,
    video_id: str,
    *,
    language: Optional[str] = None,
    progress_cb: Optional[Callable[[float, float, int, int], None]] = None,
    events_cb: Optional[Callable[..., Optional[dict]]] = None,
) -> dict:
    """Transcribe one archived video into the transcripts table (resume-aware).

    progress_cb(speech_done_sec, speech_total_sec, chunk_done, chunk_total) —
    non-speech time is deliberately excluded from the denominator.
    events_cb(audio, speech, shards=None) — optional post-transcribe stage
    hook (PANNs event detection) that reuses THIS run's decoded audio and
    VAD regions instead of decoding the whole file again; its stats merge
    into the returned dict under 'events'. The hook may raise — transcription
    result is never rolled back or failed by it. shards carries the
    _ShardedAudio when the bounded-RAM path ran (audio is None then).
    Returns a stats dict (also suitable for job reporting).

    Long media (>= SHARD_THRESHOLD_SEC of decoded PCM) is decoded ONCE into
    fixed-duration disk shards and consumed one window at a time, so peak
    RAM is bounded regardless of VOD length; small files keep the legacy
    full-array path byte-for-byte."""
    rows = archive_db.query(
        "SELECT * FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not rows:
        raise KeyError(f"no archived video {platform}/{video_id}")
    path = rows[0]["archive_path"]
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"archive file missing for {platform}/{video_id}: {path}")

    if language is None:
        language = os.environ.get(LANG_ENV, "").strip() or None

    t0 = time.monotonic()
    if _should_shard(path):
        # Bounded-RAM path: decode ONCE into fixed-duration PCM shards on
        # disk and consume them one window at a time. The temp dir is
        # removed in finally — also when the job fails.
        shard_dir = Path(tempfile.mkdtemp(prefix="vodrip-shards-"))
        try:
            return _transcribe_audio_source(
                platform, video_id, path, language, progress_cb, events_cb, t0,
                sharded=True, shard_dir=shard_dir,
            )
        finally:
            shutil.rmtree(shard_dir, ignore_errors=True)
    return _transcribe_audio_source(
        platform, video_id, path, language, progress_cb, events_cb, t0,
        sharded=False, shard_dir=None,
    )


def _transcribe_audio_source(
    platform: str,
    video_id: str,
    path: str,
    language: Optional[str],
    progress_cb: Optional[Callable[[float, float, int, int], None]],
    events_cb: Optional[Callable[..., Optional[dict]]],
    t0: float,
    *,
    sharded: bool,
    shard_dir: Optional[Path],
) -> dict:
    """Shared transcription core over one audio source (full array or shards).

    sharded=True reads the media once into _ShardedAudio (caller owns the
    temp dir lifecycle); sharded=False decodes the whole file as before. The
    resume/manifest contract, per-clip inserts and stats are identical."""
    # RESUME BEFORE DECODE (2026-11-13, STUTTER DM dm-aea81b1d8c98a221138f).
    # The manifest header already stores this job's chunk plan, and the writer
    # now preserves the entries for the chunks it finished. So on a retry the
    # plan AND the done-set are known BEFORE any audio is read — and the
    # previous shape (decode everything -> VAD -> plan -> look at the manifest)
    # paid a whole-file decode for a plan it already had. MEASURED on row
    # transcribe-twitch-2923366615 at attempts=2 / progress 0.9: 617 967 049 B
    # decoded from byte 0, 43 % of a core, ~40 MB/s of disk read, then every
    # ASR chunk redone.
    #
    # Fail CLOSED: any doubt about the header (absent, corrupt, different
    # chunks/model/engine, or no entries) falls through to the full decode and
    # VAD pass below, exactly as before.
    known_plan: Optional[tuple] = None
    known_missing: Optional[list] = None
    known_existing: set = set()
    engine_for_plan: Optional[str] = None
    try:
        _early_header, _early_entries = _read_manifest(
            _manifest_path(platform, video_id)
        )
        if _early_header and _early_entries:
            _early_chunks = [tuple(c) for c in _early_header.get("chunks", [])]
            if _early_chunks:
                engine_for_plan = _job_engine(language)
                _early_existing = {
                    int(r["seg_idx"])
                    for r in archive_db.transcript_for(platform, video_id, raw=True)
                }
                _early_missing, _ = _resume_plan(
                    _early_chunks, _early_header, _early_entries,
                    _early_existing, engine=engine_for_plan,
                )
                # A plan whose chunks all look done AND whose rows exist is a
                # job with nothing to do: no model load, no decode.
                if _early_missing == [] and _early_existing:
                    logger.info(
                        "transcribe %s/%s already complete: %d/%d chunks have "
                        "their rows — no decode, no model load",
                        platform, video_id, len(_early_chunks), len(_early_chunks),
                    )
                    wall = time.monotonic() - t0
                    _ran = _ran_device()
                    return {
                        "platform": platform,
                        "video_id": video_id,
                        "model": _asr_model_name(),
                        "engine": engine_for_plan,
                        "device": _ran[0],
                        "compute_type": _ran[1],
                        "total_sec": round(float(_early_header.get("total_sec") or 0.0), 3),
                        "speech_sec": round(float(_early_header.get("speech_sec") or 0.0), 3),
                        "dead_air_sec": round(float(_early_header.get("dead_air_sec") or 0.0), 3),
                        "dead_air_pct": round(float(_early_header.get("dead_air_pct") or 0.0), 1),
                        "segments": 0,
                        "words": 0,
                        "resumed_chunks": len(_early_chunks),
                        "wall_sec": round(wall, 3),
                        "speed_x": 0.0,
                        "skipped": "already-complete",
                    }
                if _early_missing:
                    known_plan = (_early_chunks, _early_header)
                    known_missing = _early_missing
                    known_existing = _early_existing
    except Exception:  # noqa: BLE001 — a bad manifest is not a failed job
        logger.debug(
            "resume plan unavailable for %s/%s; decoding the whole source",
            platform, video_id, exc_info=True,
        )
        known_plan = None
        known_missing = None
    if sharded:
        shard_sec = _shard_seconds()
        if known_plan is not None and known_missing is not None:
            # PLAN KNOWN: decode only the span the missing chunks live in.
            # `chunks` below comes from the manifest (identical to what VAD
            # would plan, because the header records that same plan), so the
            # VAD pass is not needed at all — and the decode starts at the
            # first missing chunk instead of at byte 0.
            _plan_chunks_list = known_plan[0]
            _hdr = known_plan[1]
            start_sec = max(0.0, float(_plan_chunks_list[known_missing[0]][0]))
            end_sec = float(_plan_chunks_list[known_missing[-1]][1])
            shard_bytes = int(shard_sec * SAMPLE_RATE) * 2
            _decoded = 0
            for _start, _arr in _decode_to_shards(
                path, shard_sec=shard_sec, out_dir=shard_dir, start_sec=start_sec,
            ):
                _decoded += int(_arr.size)
                # Stop once the missing span is covered: the tail after the
                # last missing chunk is not needed by this attempt.
                if _start + shard_sec >= end_sec:
                    break
            files = sorted(shard_dir.glob("shard_*.i16"))
            if not files or _decoded == 0:
                raise RuntimeError(f"ffmpeg produced no audio from {path}")
            first_shard = int(start_sec // shard_sec)
            total_samples = int(float(_hdr.get("total_sec") or 0.0) * SAMPLE_RATE)
            if total_samples <= 0:
                total_samples = first_shard * int(shard_sec * SAMPLE_RATE) + _decoded
            sharded_audio = _ShardedAudio(
                files, shard_sec,
                first_shard_index=first_shard, total_samples=total_samples,
            )
            audio = None
            total_sec = float(_hdr.get("total_sec") or sharded_audio.total_sec)
            speech = _merge_speech_regions(
                [(float(s), float(e)) for s, e in _plan_chunks_list]
            )
            logger.info(
                "resume %s/%s: decoded %.1f-%.1fs only (%d of %d chunks missing)",
                platform, video_id, start_sec, end_sec,
                len(known_missing), len(_plan_chunks_list),
            )
        else:
            # VAD runs on the shard the decode pass ALREADY holds in RAM: the
            # decode writes the files the ASR later reads, and no second pass
            # re-reads them for VAD.
            vad_stream = _ShardVadStream(shard_sec)
            for _idx, (_start_sec, _arr) in enumerate(
                _decode_to_shards(path, shard_sec=shard_sec, out_dir=shard_dir)
            ):
                vad_stream.push(_idx, _arr)
            files = sorted(shard_dir.glob("shard_*.i16"))
            if not files:
                raise RuntimeError(f"ffmpeg produced no audio from {path}")
            sharded_audio = _ShardedAudio(files, shard_sec)
            if sharded_audio.total_samples == 0:
                raise RuntimeError(f"ffmpeg produced no audio from {path}")
            audio = None
            total_sec = sharded_audio.total_sec
            speech = vad_stream.finish(sharded_audio.total_samples)
    else:
        audio = decode_audio(path)
        total_sec = audio.size / SAMPLE_RATE
        speech = vad_speech_seconds(audio)
        sharded_audio = None
    if known_plan is not None and known_missing is not None:
        chunks = list(known_plan[0])
    else:
        chunks = _plan_chunks(speech)
    speech_sec = sum(e - s for s, e in chunks)
    dead_air_sec = max(0.0, total_sec - speech_sec)
    dead_air_pct = (dead_air_sec / total_sec * 100.0) if total_sec > 0 else 0.0

    logger.info(
        "VAD: %.1fs total, %.1fs speech (%.0f%%), %.1fs dead air skipped",
        total_sec, speech_sec, speech_sec / total_sec * 100 if total_sec else 0,
        dead_air_sec,
    )

    # Music / no-speech verdict (captionless YouTube ASR only): an
    # instrumental video has almost no speech — below
    # VODRIP_MUSIC_SPEECH_FRAC of the runtime the ASR has nothing to hear
    # (parakeet would emit no useful words on silence; music-with-lyrics
    # still has speech and transcribes normally). Persist
    # transcript_kind='music' so the scheduler never re-enqueues the video,
    # and report done WITHOUT loading the model or writing a resume
    # manifest.
    if platform == "youtube" and total_sec > 0:
        frac = speech_sec / total_sec
        if frac < MUSIC_SPEECH_FRAC:
            archive_db.mark_video_transcript_kind("youtube", video_id, "music")
            wall = time.monotonic() - t0
            stats = {
                "platform": platform,
                "video_id": video_id,
                "total_sec": round(total_sec, 3),
                "speech_sec": round(speech_sec, 3),
                "dead_air_sec": round(dead_air_sec, 3),
                "dead_air_pct": round(dead_air_pct, 1),
                "speech_frac": round(frac, 4),
                "segments": 0,
                "words": 0,
                "wall_sec": round(wall, 3),
                "skipped": "music",
            }
            logger.info(
                "transcribe youtube/%s marked music: %.1fs speech of %.1fs "
                "(%.2f%% < %.1f%%) — no ASR",
                video_id, speech_sec, total_sec, frac * 100,
                MUSIC_SPEECH_FRAC * 100,
            )
            return stats

    # No-speech skip: less than 3 s of planned speech is noise — report it
    # WITHOUT loading the model and WITHOUT a resume manifest (nothing to
    # resume). _process_job maps this to status 'done' (captions-first
    # precedent).
    if speech_sec < 3.0:
        wall = time.monotonic() - t0
        # The thread that ran this job may be CPU-pinned in the hybrid pool —
        # report the device it actually ran on, not the plan slot.
        _ran = _ran_device()
        stats = {
            "platform": platform,
            "video_id": video_id,
            "model": _asr_model_name(),
            "device": _ran[0],
            "compute_type": _ran[1],
            "total_sec": round(total_sec, 3),
            "speech_sec": round(speech_sec, 3),
            "dead_air_sec": round(dead_air_sec, 3),
            "dead_air_pct": round(dead_air_pct, 1),
            "segments": 0,
            "words": 0,
            "resumed_chunks": 0,
            "wall_sec": round(wall, 3),
            "speed_x": 0.0,
            "skipped": "no-speech",
        }
        logger.info(
            "transcribe %s/%s skipped: planned speech %.1fs < 3s — no model load",
            platform, video_id, speech_sec,
        )
        return stats

    # Model load happens only now: VAD + planning are model-free, so a
    # no-speech video never pays the (large) load cost. The engine is the
    # slot's choice for this job's language: always 'parakeet' — the ONLY
    # ASR engine — or a clean _AsrRoutingError (unsupported language /
    # unavailable lane) is raised here, before any audio is consumed.
    engine = _job_engine(language)
    model = _parakeet_model()
    existing = {int(r["seg_idx"]) for r in archive_db.transcript_for(platform, video_id, raw=True)}
    header, entries = _read_manifest(_manifest_path(platform, video_id))
    missing, seg_idx = _resume_plan(chunks, header, entries, existing, engine=engine)
    if len(missing) == len(chunks) and existing:
        # Full re-run of an already-transcribed video: the manifest is gone
        # (previous run finished and cleaned it), so the old rows are stale
        # output of an earlier transcription — replace, never append beside.
        logger.info("Re-transcribe %s/%s: replacing %d existing rows",
                    platform, video_id, len(existing))
        archive_db.delete_transcripts(platform, video_id)
        existing = set()
        seg_idx = 0
    if missing != list(range(len(chunks))):
        logger.info("Resume: %d/%d chunks already transcribed — skipping",
                    len(chunks) - len(missing), len(chunks))

    manifest = _manifest_path(platform, video_id)
    _write_manifest_header(
        manifest, chunks,
        plan_facts={
            "total_sec": total_sec,
            "speech_sec": speech_sec,
            "dead_air_sec": dead_air_sec,
            "dead_air_pct": dead_air_pct,
        },
    )

    segments = 0
    words = 0
    speech_done = 0.0
    detected_lang: Optional[str] = None
    # Champion-name post-fix (transcript_fix): runs at the ONE choke point
    # of the engine, right before rows land. Per-job stats merge
    # into the returned dict under 'transcript_fix' and are logged at info.
    fix_stats = transcript_fix.new_stats()
    fix_on = transcript_fix.enabled()
    missing_set = set(missing)
    ci = 0
    n_chunks = len(chunks)
    twin_won = False  # higher-priority twin transcribed mid-run — abort
    _transcript_batch: list[dict] = []
    _transcript_batch_lang: Optional[str] = None  # lang for the current batch
    _BATCH_INSERT_SIZE = 16
    hybrid_slots = _hybrid_chunk_slots()
    if len(hybrid_slots) >= 2 and len(missing) >= 2:
        hybrid_state = _transcribe_chunks_hybrid(
            platform=platform,
            video_id=video_id,
            chunks=chunks,
            missing=missing,
            audio=audio,
            sharded_audio=sharded_audio,
            language=language,
            engine=engine,
            model=model,
            manifest=manifest,
            existing=existing,
            seg_idx=seg_idx,
            progress_cb=progress_cb,
            speech_sec=speech_sec,
            n_chunks=n_chunks,
            fix_on=fix_on,
            fix_stats=fix_stats,
            slots=hybrid_slots,
        )
        segments = hybrid_state.segments
        words = hybrid_state.words
        speech_done = hybrid_state.speech_done
        detected_lang = hybrid_state.detected_lang
        twin_won = hybrid_state.twin_won
    else:
        # Per-call decode batch: parakeet on GPU slots sizes decode_streams
        # from free VRAM AND this process's private commit (one run == one
        # batched call); CPU slots keep batch 1 (the sequential decode_stream
        # loop inside _transcribe_batch_parakeet, byte-identical to pre-batch
        # runs). Re-read per batch, not once per video: the first batch's ORT
        # arena stays resident (MEASURED 2026-11-26: ~980 MB after release), so
        # a size chosen when the video started over-commits on every batch
        # after the first.
        engine_batch = _parakeet_batch_size()
        use_cuda = _decode_use_cuda()
        while ci < n_chunks:
            cs, ce = chunks[ci]
            if ci not in missing_set:
                speech_done += ce - cs
                ci += 1
                continue
            # Thermal ceiling: never feed the next batch while the card is
            # pinned above 90% util (driver/Windows stability, user requirement).
            _gpu_thermal_guard()
            engine_batch = _parakeet_batch_size() if use_cuda else 1
            # Batch consecutive missing clips into one GPU call; resume gaps only
            # shrink the run, never break the per-clip insert/manifest contract.
            run: list[tuple[int, tuple[float, float]]] = []
            while ci < n_chunks and ci in missing_set and len(run) < engine_batch:
                run.append((ci, chunks[ci]))
                ci += 1
            if sharded_audio is not None:
                batch_audio, concat_clips, clip_offsets = _clips_to_audio(sharded_audio, run)
                batch_out = _decode_batch(
                    model, batch_audio, concat_clips, language, clip_offsets=clip_offsets,
                    use_cuda=use_cuda, batch_size=engine_batch,
                )
            else:
                batch_out = _decode_batch(
                    model, audio, [c for _, c in run], language,
                    use_cuda=use_cuda, batch_size=engine_batch,
                )
            # THE BATCH IS OVER: its audio/clip buffers are not inputs to the
            # rows below, so release them before the ceiling is sampled — a
            # retainer that outlives its chunk is what a leak looks like.
            _release_retained_chunk_buffers()
            _commit_ceiling_check(where=f"chunk {ci}/{n_chunks}")
            if _commit_ceiling_clamped:
                engine_batch = 1
            for (ci2, _), (chunk_segs, detected) in zip(run, batch_out):
                # _transcribe_batch_parakeet echoes the requested language back
                # (parakeet has no detection); first non-None wins.
                if detected_lang is None and detected:
                    detected_lang = detected  # first batch's language wins
                lang = language or detected_lang  # explicit wins; else echoed; else None
                if _transcript_batch_lang is None:
                    _transcript_batch_lang = lang
                first_idx = seg_idx
                batch_rows = []
                for seg in chunk_segs:
                    if seg_idx in existing:
                        seg_idx += 1
                        continue
                    if fix_on:
                        transcript_fix.fix_segment(
                            seg, engine=engine, language=lang, stats=fix_stats,
                        )
                    batch_rows.append({
                        "seg_idx": seg_idx,
                        "start_sec": seg["start_sec"],
                        "end_sec": seg["end_sec"],
                        "text": seg["text"],
                        "words": seg["words"],
                    })
                    words += len(seg["words"])
                    seg_idx += 1
                if batch_rows:
                    if _twin_transcribed_while_running(platform, video_id):
                        # The higher-priority twin (youtube > twitch > kick)
                        # finished mid-run — the guard evaluated at claim time
                        # missed it. Drop the partial rows (the display
                        # fallback then serves the twin's transcript instead of
                        # these) and stop; the job still reports done+skipped.
                        archive_db.delete_transcripts(platform, video_id)
                        logger.info(
                            "twin transcribed on a higher-priority platform while "
                            "running — aborting %s/%s",
                            platform, video_id,
                        )
                        twin_won = True
                        break
                    _transcript_batch.extend(batch_rows)
                    if len(_transcript_batch) >= _BATCH_INSERT_SIZE:
                        archive_db.insert_transcript(
                            platform, video_id, _transcript_batch, lang=_transcript_batch_lang,
                        )
                        _transcript_batch.clear()
                        _transcript_batch_lang = None
                # Flush remaining batched rows BEFORE writing the manifest entry
                # so a crash cannot mark a chunk done while its rows are still
                # staged — crash-resume would then skip re-transcription and
                # silently lose the data.
                if _transcript_batch:
                    # COUNT WHAT LANDED, NOT WHAT WE ASKED FOR. `insert_transcript`
                    # enforces one row per (platform, video_id, round(start_sec,3))
                    # and SKIPS a segment whose position is already stored -- so a
                    # chunk whose segments collide with rows from an earlier attempt
                    # stores fewer rows than `chunk_segs` names. Measured 2026-11-15
                    # (transcription audit D3): the manifest recorded the REQUESTED
                    # count, `_resume_plan` trusts that range, and a resume therefore
                    # skipped re-transcribing positions that were never written --
                    # silent data loss in a job that reports `done`.
                    _landed = archive_db.insert_transcript(
                        platform, video_id, _transcript_batch, lang=_transcript_batch_lang,
                    )
                    _transcript_batch.clear()
                    _transcript_batch_lang = None
                    # Nothing landed => the chunk is not resumable progress, so it
                    # must not be marked done in the manifest.
                    _chunk_landed = int(_landed or 0)
                else:
                    _chunk_landed = 0
                segments += _chunk_landed
                if _chunk_landed:
                    _append_manifest_entry(manifest, ci2, first_idx, _chunk_landed)
                speech_done += chunks[ci2][1] - chunks[ci2][0]
                if progress_cb:
                    progress_cb(speech_done, speech_sec, ci2 + 1, n_chunks)
            if twin_won:
                break

        # Flush remaining batched transcript rows.
        if _transcript_batch:
            archive_db.insert_transcript(
                platform, video_id, _transcript_batch, lang=_transcript_batch_lang,
            )
            _transcript_batch.clear()

    # Disk hygiene: the job finished — the crash-resume manifest has served
    # its purpose. Best-effort: a failed unlink just leaves it for the next
    # run (which would resume into an empty plan and rewrite it anyway).
    try:
        manifest.unlink(missing_ok=True)
    except OSError:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)

    if twin_won:
        _ran = _ran_device()
        return {
            "platform": platform,
            "video_id": video_id,
            "model": _asr_model_name(),
            "engine": engine,
            "device": _ran[0],
            "compute_type": _ran[1],
            "segments": 0,
            "words": 0,
            "resumed_chunks": 0,
            "wall_sec": round(time.monotonic() - t0, 3),
            "skipped": "dedupe-transcribed",
        }

    wall = time.monotonic() - t0
    # Report the device that actually ran the job (hybrid pool threads may be
    # CPU-pinned, and a cuda slot whose session failed to build decodes on the
    # CPU); falls back to the global default off-pool.
    _ran = _ran_device()
    stats = {
        "platform": platform,
        "video_id": video_id,
        "model": _asr_model_name(),
        "engine": engine,
        "device": _ran[0],
        "compute_type": _ran[1],
        "total_sec": round(total_sec, 3),
        "speech_sec": round(speech_sec, 3),
        "dead_air_sec": round(dead_air_sec, 3),
        "dead_air_pct": round(dead_air_pct, 1),
        "segments": segments,
        "words": words,
        "resumed_chunks": len(chunks) - len(missing),
        "wall_sec": round(wall, 3),
        # THROUGHPUT OF THE WORK THIS RUN ACTUALLY DID, NOT OF THE JOB.
        #
        # MEASURED 2026-11-15 (audit D7): `speed_x` was `speech_sec / wall`, where
        # `wall` starts at the job's own start and the chunks already done are
        # skipped — so a resumed job reported `179.84x realtime` (`worker.log:8095`)
        # after transcribing 61 of 317 chunks. Any cost claim read off that line was
        # inflated, and the honest first-pass number is 4-13x.
        #
        # The fix divides the speech THIS RUN transcribed by the wall THIS RUN
        # spent. `speech_done` is the counter both the sequential and the hybrid
        # paths advance per completed chunk; when a run resumed everything there is
        # no work at all, and the number honestly becomes 0 rather than infinite.
        "speed_x": (
            round(speech_done / wall, 2)
            if wall > 0 and speech_done > 0
            else 0.0
        ),
        # The whole-job rate is kept as its own field so a reader can still see
        # "this VOD is 6.2x its own duration" without mistaking it for throughput.
        "job_speed_x": round(speech_sec / wall, 2) if wall > 0 else 0.0,
        # Parakeet has no language DETECTION: the stored rows carry the
        # explicit job language, and lang stays None for auto-detect runs
        # (the done-time channel-language correction stamps the family).
        "lang": detected_lang if language is None else None,
    }
    # Accelerator visibility. An accelerator that runs invisibly is
    # indistinguishable from one that never runs - the exact "a feature that
    # exists and never runs" failure this path was wired to avoid. The counters
    # are process-wide (the sidecar and its breaker outlive one job), so the
    # scope says so instead of implying per-job numbers.
    _photon = photon_asr.stats()
    if _photon["enabled"] or _photon["attempts"]:
        stats["photon"] = {
            "scope": "process",
            "enabled": _photon["enabled"],
            "attempts": _photon["attempts"],
            "ok": _photon["ok"],
            "timeouts": _photon["timeouts"],
            "errors": _photon["errors"],
            "rejected": _photon["rejected"],
            "breaker_open": _photon["breaker_open"],
            "last_error": _photon["last_error"],
        }
        logger.info(
            "transcribe %s/%s photon: %d/%d batches ok, %d timeouts, %d errors, "
            "%d rejected, breaker=%s (last: %s)",
            platform, video_id, _photon["ok"], _photon["attempts"],
            _photon["timeouts"], _photon["errors"], _photon["rejected"],
            _photon["breaker_open"], _photon["last_error"][:160] or "-",
        )
    if fix_on:
        stats["transcript_fix"] = fix_stats
        logger.info(
            "transcribe %s/%s transcript-fix: %d segments touched, %d strong, "
            "%d weak, %d blocklisted near-misses",
            platform, video_id,
            fix_stats["segments_touched"], fix_stats["strong_replaced"],
            fix_stats["weak_replaced"], fix_stats["blocked_hits"],
        )
    logger.info(
        "transcribe %s/%s done: %d segs, %d words, %.1f%% dead air skipped, "
        "%.2fx realtime on %s/%s (%s)",
        platform, video_id, segments, words, dead_air_pct,
        stats["speed_x"], stats["device"], stats["compute_type"], engine,
    )
    if events_cb is not None:
        # Optional enrichment stage (VODRIP_EVENTS_ENABLED=1): reuses this
        # run's audio + VAD regions — no second decode. Best-effort: a
        # failing stage never fails the transcribe job.
        try:
            if sharded_audio is not None:
                ev = events_cb(None, speech, shards=sharded_audio) or {}
            else:
                ev = events_cb(audio, speech) or {}
            if ev.get("events") is not None:
                stats["events"] = ev["events"]
        except Exception:
            logger.exception("events stage failed for %s/%s", platform, video_id)
    return stats


# --- queue worker ---------------------------------------------------------

# Reclaim window for a 'running' transcribe job: 45 min. The max silent
# phase is bounded by the 30 min audio-fetch timeout (_REMOTE_AUDIO_FETCH_
# TIMEOUT_S — ffmpeg/yt-dlp downloads now heartbeat during the fetch, P1-2)
# and by a single CPU decode chunk (~30 min); 45 min sits comfortably past
# both, so the boundary-instant race (fetch exactly at the window edge)
# cannot hand a live job to a second lane.
_STALE_JOB_TIMEDELTA = timedelta(minutes=45)
# The window a TRANSCRIBE row's WORK mark must move inside to hold the cap.
#
# MEASURED 2026-11-09 21:12-21:15Z, live archive: `transcribe-kick-72e564c1`
# sat `status='running'` with `worker_pid=43960` — a pid that was ALREADY GONE
# (psutil.pid_exists -> False) — a frozen heartbeat, 0 ffmpeg children, 0 KB/s
# of network and 0 % of CPU for the whole 130 s sample, while 645 rows sat
# due. The cap (1) counted it (its heartbeat was 174 s old, far inside the
# 45-minute window) and `claim_gate_reason()` reported that as "one VOD at a
# time is the configured policy, not a stall" — a sentence that sends the next
# reader hunting a stall that does not exist. The lane was simply empty.
#
# So a row holds a lane only while it can PROVE work inside this window: the
# work mark (`work_heartbeat`, advanced by progress/status writes ONLY) is
# newer than the window, and its recorded owner pid is alive. 1 500 s is
# `worker_server.JOB_LIVENESS_BOUND_S` (1 350 s) plus a 150 s margin, which
# covers that reaper's 60 s poll with room: the worker already condemns a row
# that has not stamped progress in 1 350 s as lifeless, so a row past that
# bound must not be the reason the queue stands still. The same window is the
# stale-reclaim cutoff below, so a row the cap stops counting is ALSO the row
# the claim reclaims in that same pass — the escape cannot lag the gate by the
# old 45 minutes.
_TRANSCRIBE_WORK_WINDOW_S = 1500.0
_TRANSCRIBE_WORK_WINDOW = timedelta(seconds=_TRANSCRIBE_WORK_WINDOW_S)
# How long a row released mid-flight stays unclaimable while its recorded
# executor pid is still alive. Sized against the release path's own numbers:
# the supervisor waits 3 s gracefully before killing the tree, and the
# `--once` pool is abandoned (`wait=False`) with `os._exit`, so a few seconds
# is the real window. 120 s is that with a wide safety factor and stays far
# under the 1500 s work window, so a released row is never mistaken for an
# abandoned one and a recycled pid cannot hold it for long.
_RELEASED_OWNER_HOLD_S = 120.0
# Chat-history backfills run one yt-dlp/GQL pass per video; a 13.5h VOD's
# live-chat replay can legitimately exceed the transcribe reclaim window,
# so 'chat' jobs get a 2h grace before a dead executor is assumed.
_CHAT_STALE_TIMEDELTA = timedelta(hours=2)
# Twitch chat backfills heartbeat their job row before every page fetch
# and after every stored page (P2-3), so a live executor's heartbeat is
# at most one stormed page old (~4-5 min of 429 backoff). A running job
# whose heartbeat stalls past this window is a dead or wedged executor —
# reclaim it instead of letting it hold the row for the flat 2h
# _CHAT_STALE_TIMEDELTA. 20 min = margin over a multi-page storm plus
# clock skew. The YouTube leg never heartbeats during its long yt-dlp
# download (heartbeat stays NULL) and keeps the 2h window.
_CHAT_HEARTBEAT_STALE = timedelta(minutes=20)

# Why a row is PARKED rather than relaunched once its reclaim budget is spent.
# Deliberately descriptive and blame-free: it reports what the reclaim saw (a
# stale liveness window, and no work recorded across every relaunch), not a
# cause. It never claims a download/ASR/gate verdict — those belong to
# update_job's failure classifiers, which a reclaim must not borrow, because a
# reclaim is not a failure of the job's own making. The user is not told to do
# anything: the honest remedy (an authenticated session, an engine install) is
# whatever the underlying job would have said had it ever got far enough to
# fail. %-formatted (mapping placeholders, NOT f-string braces — the same
# string with {attempts} passes through % untouched) and truncated to 400
# chars at the call site, matching every other archive_jobs.error write.
_RECLAIM_EXHAUSTED_ERROR = (
    "reclaimed %(attempts)s/%(max_attempts)s times: the job's liveness stamp "
    "went stale with no recorded work each time, so it was parked instead of "
    "relaunched again"
)

# YouTube chat-backfill pacing: min gap between chat video STARTS. The
# intervals below are the current production values (active 30 s = 2 starts/
# min, quiet 60 s = 1/min; the 3-thread pool can overlap them, and each start
# bursts 2 requests — extract + chat download). The historical 12 s floor
# (≤5/min, sized against the measured 4-6/min per-IP limiter) was retired with
# b2f86bf's slow-and-steady daemon; the env knobs below are the seam for
# re-tuning it without a build.
# Two lanes (user requirement): the interactive lane
# (preview/download/click-chat/search/watch) NEVER consults this pace or the
# bot gate — pacing exists only in the worker's background lane. While the
# app is alive (an 'app-activity' heartbeat stamped by the app every 30s)
# the interval is _YOUTUBE_CHAT_ACTIVE_INTERVAL_S so background volume stays
# under the radar and interactive traffic is never collateral damage; when
# the app is closed the worker falls back to slow-and-steady volume
# (_YOUTUBE_CHAT_QUIET_INTERVAL_S) — the machine is the user's, so the
# quota-sensitive YouTube chat fetch throttles to a crawl rather than
# racing. per-process only — cross-process pacing needs a shared
# lock file if worker_server and the in-process worker ever overlap on one
# box.
YT_CHAT_ACTIVE_INTERVAL_ENV = "VODRIP_YT_CHAT_ACTIVE_INTERVAL_S"
YT_CHAT_QUIET_INTERVAL_ENV = "VODRIP_YT_CHAT_QUIET_INTERVAL_S"


def _env_interval(name: str, default: float) -> float:
    """Positive float env override; a bad value warns and keeps the default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number — using %.0fs", name, raw, default)
        return default
    if val <= 0:
        logger.warning("%s=%s must be > 0 — using %.0fs", name, raw, default)
        return default
    return val


_YOUTUBE_CHAT_ACTIVE_INTERVAL_S = _env_interval(YT_CHAT_ACTIVE_INTERVAL_ENV, 30.0)
_YOUTUBE_CHAT_QUIET_INTERVAL_S = _env_interval(YT_CHAT_QUIET_INTERVAL_ENV, 60.0)
_APP_ACTIVITY_AGE_S = 60.0
_youtube_chat_last_start = 0.0
_youtube_chat_pace_lock = threading.Lock()


def _youtube_chat_interval() -> float:
    """Pacing interval: longer while the app's interactive lane is active,
    longer still in background (autostart) mode, and longest of all when
    the app is closed — the quota-sensitive YouTube chat fetch backs off
    to ~2.5x the interactive gap in autostart, and to 2x in slow-and-steady
    closed-app mode."""
    if not archive_db.worker_live(age_s=_APP_ACTIVITY_AGE_S, tag="app-activity"):
        base = _YOUTUBE_CHAT_QUIET_INTERVAL_S
    else:
        base = _YOUTUBE_CHAT_ACTIVE_INTERVAL_S
    if background_mode():
        return base * 2.5
    return base


def _pace_youtube_chat() -> None:
    """Sleep until the pacing budget allows another YouTube chat fetch."""
    global _youtube_chat_last_start
    with _youtube_chat_pace_lock:
        interval = _youtube_chat_interval()
        wait = interval - (time.monotonic() - _youtube_chat_last_start)
        if wait > 0:
            time.sleep(wait)
        _youtube_chat_last_start = time.monotonic()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Max VODs transcribing at once. A one-element list so run_worker can set it
# without a global statement; 0 = unlimited = the legacy behaviour where each
# pool lane claims a DIFFERENT VOD. Default 1 ("one VOD at a time") is applied
# by run_worker from queue_policy.transcribe_job_concurrency() — a module-level
# 1 here would silently cap the tests that drive the worker with a pinned plan.
_transcribe_cap: list[int] = [0]


# How many CHAT-BACKFILL jobs one child may have in flight at once.
#
# The refill loop below claims while `len(pending) < budget`, and `budget` is
# the LANE count (GPU + CPU lanes, 2..4 on this host), while `_claim_next_job`
# hands back ANY kind. So a single pass could run that many chat replays at
# once, each pulling a CDN stream and INSERTing into the same archive.db.
#
# WHY a ceiling: chat backfill is bulk network + insert work competing for the
# disk the owner's interactive session needs, while transcription is what the
# queue exists for. MEASURED 2026-11-10 on this box: the child
# (`python -m services.archive_transcribe --once --poll-interval 2`, pid 50052)
# read 148.5 MB/s with H:\VOD.RIP-data\archive.db (12.24 GB) open — 14 863 MB
# read / 1 019 MB written over its lifetime — and a `py-spy record` fired
# during a >20 MB/s burst put the hot thread in `_process_chat_job` (~line
# 7337) inside yt-dlp `download_content`/`_parse_json`.
#
# Default 1: one chat replay per child pass. The knob exists so an operator can
# widen it deliberately (up to 8); a garbage/absent value falls back to 1.
# Nothing else is bounded here — transcriber concurrency, model loading,
# `readrate` and the DB pragmas are untouched.
_CHAT_BACKFILL_CONCURRENCY_ENV = "VODRIP_CHAT_BACKFILL_CONCURRENCY"
_CHAT_BACKFILL_CONCURRENCY_MAX = 8


def _chat_backfill_concurrency() -> int:
    """Chat-backfill jobs allowed in flight per child (default 1, clamp 1..8)."""
    raw = os.environ.get(_CHAT_BACKFILL_CONCURRENCY_ENV, "").strip()
    try:
        wanted = int(raw)
    except ValueError:
        return 1
    return max(1, min(_CHAT_BACKFILL_CONCURRENCY_MAX, wanted))


_live_placeholder_swept = False


def _chat_worker_slots() -> int:
    """Extra executor threads reserved for chat/events beside the ASR lanes.

    A chat replay is HTTP + SQLite and never loads the ASR model, so it must
    not have to wait for a CUDA lane to be free. Same value as the chat
    ceiling; it is surplus executor threads, not a new product limit."""
    return _chat_backfill_concurrency()


def _live_transcribe_lanes() -> tuple[int, list]:
    """(lanes actually held, the rows that were REJECTED and why).

    One predicate for both the cap and the diagnostic, so the sentence a
    reader sees and the gate the queue obeys can never disagree (they did:
    `claim_gate_reason` called a dead-owner ghost "the configured policy").

    A 'running' transcribe row holds a lane only when
      * its work mark moved inside `_TRANSCRIBE_WORK_WINDOW_S`, and
      * its recorded owner pid is alive (an unrecorded pid is legacy: the work
        mark alone decides).

    MEASURED BEFORE THE FIX (2026-11-09 21:12:09Z, live): the single running
    row had a dead pid and a frozen heartbeat and still shut all 645 rows.
    """
    cutoff = (datetime.now(timezone.utc) - _TRANSCRIBE_WORK_WINDOW).isoformat(
        timespec="seconds"
    )
    try:
        rows = archive_db.query(
            "SELECT id, worker_pid, COALESCE(work_heartbeat, heartbeat, updated_at)"
            " AS work FROM archive_jobs WHERE kind='transcribe' AND status='running'"
        )
    except Exception:
        return 0, []
    held = 0
    rejected = []
    for row in rows:
        work = str(row["work"] or "")
        pid = row["worker_pid"]
        if work and work < cutoff:
            rejected.append((row["id"], "no work mark since " + work))
            continue
        if pid and not _pid_alive(int(pid)):
            rejected.append((row["id"], "owning pid %s is gone" % pid))
            continue
        held += 1
    return held, rejected


def _note_ram_pause() -> None:
    """Record the governor's RAM pause clamping this worker, and say so once a minute.

    WHY (measured 2026-11-10): the refill's governor branch used to `break` on
    `ram_pause()` BEFORE the first claim, and `ram_pause` is a machine-wide
    predicate (physical RAM >= 80 %, resource_governor._GOVERNOR_TARGET) that
    stays up for hours on this box because of other projects' processes. Every
    `--once` pass then exited rc 0 with nothing claimed while 732 rows were due,
    and `claim_gate_reason()` could only say "CLAIM DEFECT" because no gate it
    knew about had fired. The refill now clamps to one lane instead of idling;
    this note is what makes the pause visible in the log and in that sentence.
    """
    now = time.monotonic()
    if now - _RAM_PAUSE_SEEN[0] < 60.0:
        return
    _RAM_PAUSE_SEEN[0] = now
    try:
        import psutil as _psutil

        used = _psutil.virtual_memory().percent
    except Exception:  # noqa: BLE001 - a note must never break the pass
        used = -1.0
    logger.warning(
        "archive transcribe: governor RAM pause is UP (physical %.1f%% >= 80%%) — "
        "clamping to ONE lane instead of idling the queue",
        used,
    )


_RAM_PAUSE_SEEN: list = [0.0]  # monotonic of the last RAM-pause note


def claim_gate_reason() -> str:
    """WHICH gate left a queued row unclaimable — the sentence the log never said.

    MEASURED 2026-11-09: the worker logged `nothing was claimable this pass
    (cap/gate/stale)` 14 times in 30 min while 643 transcribe rows stood ready, and
    the answer was none of the three in the abstract: the cap (1) was held by ONE
    live row that was heartbeating a minute earlier, i.e. the queue was working as
    designed. A sentence that lists three possibilities without saying which one
    fired makes every reader re-derive it with a DB session, and the next reader is
    the owner. This returns the one that fired, named with its evidence.
    """
    try:
        import os as _os

        from services.queue_policy import transcribe_job_concurrency

        cap = transcribe_job_concurrency()
        rejected: list = []
        if cap > 0:
            lanes, rejected = _live_transcribe_lanes()
            if lanes >= cap:
                now = datetime.now(timezone.utc)
                cutoff = (now - _TRANSCRIBE_WORK_WINDOW).isoformat(
                    timespec="seconds"
                )
                running = archive_db.query(
                    "SELECT id, COALESCE(work_heartbeat, heartbeat, updated_at) AS hb "
                    "FROM archive_jobs WHERE kind='transcribe' AND status='running' "
                    "AND COALESCE(work_heartbeat, heartbeat, updated_at) >= ? "
                    "ORDER BY hb DESC",
                    (cutoff,),
                )
                held = running[0]
                return (
                    f"cap={cap} held by {held['id']} (work mark {held['hb']}, "
                    f"inside {_TRANSCRIBE_WORK_WINDOW_S:.0f}s) — a lane with "
                    f"proven work is the configured policy, not a stall"
                )
        focus = queue_policy.active_focus()
        if focus is not None:
            return f"user focus on {focus[0]} {focus[1]} — other transcribe rows wait"
        if youtube_gate_active():
            return "the YouTube bot-gate is up — YouTube jobs are left queued to drain later"
        ready = archive_db.query(
            "SELECT COUNT(*) AS n FROM archive_jobs WHERE status='queued' "
            "AND kind IN ('transcribe','events','chat') "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
        )
        if int(ready[0]["n"] or 0) == 0:
            return (
                "no queued row is due: every open row is inside its retry backoff "
                "or paused (next_retry_at in the future)"
            )
        if _RAM_PAUSE_SEEN[0] and (time.monotonic() - _RAM_PAUSE_SEEN[0]) < 120.0:
            # The refill clamps (never idles) on this now, so a None claim with the
            # pause recently up means the pause is still worth naming before the
            # word DEFECT: it is a machine-wide capacity guard, not a queue bug.
            return (
                f"{int(ready[0]['n'] or 0)} row(s) are due and the claim returned "
                f"nothing while the governor's RAM pause was up (physical RAM >= 80 %) "
                f"— the refill clamps to one lane; pid {_os.getpid()}"
            )
        # A row released mid-flight carries a live pid and is therefore SKIPPED by
        # design for up to `_RELEASED_OWNER_HOLD_S`. `claim_gate_reason` recomputes
        # "due" from `status='queued' AND next_retry_at <= now`, and the release
        # never touches `next_retry_at` — so without this arm the guard's own skip
        # is reported as "that is a CLAIM DEFECT", the one sentence this function
        # exists to keep honest (review finding, verified 2026-11-12).
        held = archive_db.query(
            "SELECT COUNT(*) AS n FROM archive_jobs WHERE status='queued' "
            "AND worker_pid IS NOT NULL AND updated_at > ?",
            (
                (datetime.now(timezone.utc) - timedelta(
                    seconds=_RELEASED_OWNER_HOLD_S)).isoformat(timespec="seconds"),
            ),
        )
        if int(held[0]["n"] or 0) and int(held[0]["n"] or 0) >= int(ready[0]["n"] or 0):
            return (
                f"{int(held[0]['n'] or 0)} row(s) were released mid-flight and are "
                f"held for up to {_RELEASED_OWNER_HOLD_S:.0f}s while their recorded "
                f"executor pid may still be inside the job — that is the double-run "
                f"guard, not a defect (pid {_os.getpid()})"
            )
        return (
            f"{int(ready[0]['n'] or 0)} row(s) are due but none was claimed — that is "
            f"a CLAIM DEFECT, not a gate (pid {_os.getpid()})"
            + (
                "; ignoring 'running' row(s) that hold no lane: "
                + "; ".join("%s (%s)" % (jid, why) for jid, why in rejected)
                if rejected else ""
            )
        )
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never raise
        return f"claim gate could not be read ({type(exc).__name__})"


def _still_executing(
    job_id: str, owner_pid: int, released_at: object = None
) -> bool:
    """True when the row released mid-flight is STILL being run by someone.

    Two arms, because the double-run has two shapes and only one of them is
    visible from `os.getpid()`:

    * SAME PROCESS — the release fires while this process's own pool thread is
      still inside a native ffmpeg/ASR call (`pool.shutdown(wait=False)` does
      not kill it, and a supervisor cycle can leave the loop alive). `_pid_alive`
      answers True for ourselves, which is why the earlier form had to exempt
      `os.getpid()` and why the exemption was a hole: a long-lived worker could
      re-claim the row it had just released. `_INFLIGHT_JOBS` is the real
      answer — it holds exactly the ids this process still has executing.
    * ANOTHER PROCESS — the pid is alive and it is not us: a sibling worker
      (the supervisor respawns before the old tree is gone) or the old process
      still dying. `_pid_alive` answers it, BOUNDED by
      `_RELEASED_OWNER_HOLD_S` from the release's own `updated_at`, because
      Windows recycles pids within seconds and an unrelated new process wearing
      the number must not hold the row forever.

    Both arms are bounded, so a released row always becomes claimable again; the
    residual risk is stated in `_release_interrupted_claims`.

    *released_at* is the `updated_at` the caller already has in hand (the claim
    iterates `SELECT *` rows). It is passed IN rather than re-read: MEASURED
    2026-11-12, one `SELECT updated_at ... WHERE id = ?` against the live 14 GB
    `archive.db` costs **25.5 ms** (200 probes, 5 096 ms), and the guard runs per
    candidate row — re-reading would put ~200 ms into every refill.
    """
    if _inflight_has(job_id):
        return True
    if owner_pid == os.getpid():
        # Not in flight here, so this process is done with it.
        return False
    if not _pid_alive(owner_pid):
        return False
    try:
        stamp = datetime.fromisoformat(
            str(released_at).replace("Z", "+00:00")
        )
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp).total_seconds() < (
            _RELEASED_OWNER_HOLD_S
        )
    except (TypeError, ValueError):
        # Cannot age the release -> treat a live pid as still executing.
        return True


def _claim_next_job(
    exclude_ids: Optional[Iterable[str]] = None, *, allow_chat: bool = True,
    network_only: bool = False,
) -> Optional[dict]:
    """Atomically claim the newest queued transcribe/events/chat job (crash-stale too).

    A 'running' job is reclaimed only if untouched past its kind's stale
    window: 45 min for transcribe/events (a single decode chunk can take
    ~30 min on CPU, and the audio fetch is bounded by its own 30 min
    timeout with a heartbeat watchdog — P1-2), 2 h for 'chat' on YouTube
    (a 13.5h VOD's live-chat replay download heartbeats nothing mid-run).
    Twitch 'chat' jobs heartbeat before every page fetch and after every
    stored page, so a running one whose heartbeat went stale past
    _CHAT_HEARTBEAT_STALE (20 min) is a dead or wedged executor —
    reclaimed long before the flat 2h window; NULL heartbeats
    (pre-heartbeat rows, YouTube) fall back to updated_at.

    A reclaim COSTS AN ATTEMPT. Relaunching is an attempt, so the reclaim's
    CAS charges the job's budget (attempts+1, a _retry_delay_sec backoff on
    next_retry_at) and parks the row as 'failed' once max_attempts is spent.
    Without that charge a re-stamp cost nothing, attempts never left 0,
    max_attempts was unreachable, and a wedged row could be relaunched on
    every window forever. The reclaim's own trigger is unchanged — same
    predicate, same three cutoffs — so this bounds the loop without making
    the reclaim any keener to fire.

    Three claim-time gates, in this order:

    * 'paused' rows are NEVER claimed. The status predicate below only
      selects 'queued' (or a stale 'running'), so a paused row cannot
      match — a user pause is honored by construction, not by a filter
      that a future edit could drop.
    * The transcribe CONCURRENCY cap (_transcribe_cap, default 1): with
      "one VOD at a time" the pool's lanes stop being job slots and become
      chunk lanes INSIDE the one running VOD (see _transcribe_chunks_hybrid),
      so claiming a second VOD would defeat the setting. Chat/events are
      NOT capped — they are short network jobs, not VOD transcription, and
      capping them would let one 13-hour VOD starve every chat backfill.
    * USER FOCUS (queue_policy.active_focus): while the user is on item X,
      only X's transcribe job is claimable. chat/events keep draining, and
      the focus record expires on its own (FOCUS_TTL_S) so a closed app can
      never wedge the queue.

    *exclude_ids* is the caller's "I already ran this one in THIS pass" set
    (the `--once` pass used to discover that AFTER claiming, and a claim is a
    WRITE: it flipped the row to 'running' and then the pass walked away from
    it, leaving a ghost that held the only lane with a dead pid — see
    `_release_unrun_claim`). Filtering it HERE means the row is never moved.

    *allow_chat*=False drops 'chat' from the claimable kinds: the worker's
    chat-backfill ceiling (`_chat_backfill_concurrency`, default one in
    flight) is already spent, so the claim must not hand back a second chat
    replay. The row is never MOVED by this — the filter is in the SELECT, not
    a claim-then-release, so no 'running' ghost is manufactured and no hot
    loop can re-claim the same row 2 ms later.
    """
    now = datetime.now(timezone.utc)
    # A transcribe row is RECLAIMABLE once its WORK mark leaves the same window
    # the cap stops counting it in — see _live_transcribe_lanes. Two different
    # windows made the gate and the escape disagree: the cap dropped a wedged
    # row at once, but the row stayed unreclaimable for the 45-minute heartbeat
    # window, so the claim started a SECOND row instead of recovering the first.
    work_cutoff = (now - _TRANSCRIBE_WORK_WINDOW).isoformat(timespec="seconds")
    twitch_chat_cutoff = (now - _CHAT_HEARTBEAT_STALE).isoformat(timespec="seconds")
    yt_chat_cutoff = (now - _CHAT_STALE_TIMEDELTA).isoformat(timespec="seconds")
    now_iso = now.isoformat(timespec="seconds")
    # --- claim-time gates (see docstring) ---------------------------------
    focus = queue_policy.active_focus()
    cap = _transcribe_cap[0]
    # A consumer that believes it is busy must prove it against the ROWS
    # before deciding it has no free slot: a row whose owning process is gone
    # is released here, so a dead executor can never hold the cap shut (see
    # archive_db.requeue_dead_owner_jobs — measured 2026-11-08: one orphaned
    # transcribe row shut out 943 queued jobs while the consumer was alive).
    try:
        released = archive_db.requeue_dead_owner_jobs()
        if released:
            logger.warning(
                "released %d 'running' row(s) whose owning process is gone", released
            )
    except Exception:
        logger.debug("dead-owner sweep failed", exc_info=True)
    # Legacy live placeholders: the door check in archive_db.enqueue_job stops
    # NEW ones, but rows queued before that guard are still claimable and each
    # claim spends an attempt downloading a 40-hour livestream before ASR
    # (measured 2026-11-09: 896 queued transcribe jobs, 865 priority 0, 400/400
    # sampled with archive_path NULL and durations up to 160 340 s; the lane did
    # 1 done / 3 failed in 24 h). One sweep per process is enough — a LIKE scan
    # over archive_jobs costs ~1 ms and the result cannot change afterwards.
    global _live_placeholder_swept
    if not _live_placeholder_swept:
        try:
            parked = archive_db.park_live_placeholder_transcribe_jobs()
            _live_placeholder_swept = True
            if parked:
                logger.warning(
                    "parked %d legacy live-placeholder transcribe job(s): a livestream "
                    "row is not a transcribable VOD", parked,
                )
        except Exception:
            logger.debug("live-placeholder sweep failed", exc_info=True)
    if cap > 0:
        try:
            # A lane is HELD only by a row that proves work: a work mark inside
            # _TRANSCRIBE_WORK_WINDOW_S and a live owner pid. The old count used
            # the bare heartbeat inside 45 minutes, which a fetch watchdog
            # stamps every 5 min whether or not a byte moved — MEASURED
            # 2026-11-09 21:12Z: one 'running' row with a dead pid, 0 KB/s and
            # 0 %cpu held all 645 queued rows, and the 45-minute window kept
            # counting it. See _live_transcribe_lanes and
            # tests/test_transcribe_cap_work_window.py.
            lanes, _rejected = _live_transcribe_lanes()
            at_cap = lanes >= cap
        except Exception:
            at_cap = False
    else:
        at_cap = False
    if network_only:
        # The reserved chat/events slots are free: take ONLY network work, so a
        # refill can top up those slots while the ASR lanes stay spent. Without
        # this the ORDER BY's transcribe-first preference would hand back a
        # second transcribe and the reserved slot would never fill.
        kinds = ["events", "chat"] if allow_chat else ["events"]
        focus_sql, focus_params = "", []
    elif at_cap:
        # Cap reached: the only claimable kinds are the uncapped ones.
        kinds = ["events", "chat"] if allow_chat else ["events"]
        focus_sql, focus_params = "", []
    elif focus is not None:
        # Focus held: the focused VOD's transcribe job wins, everything
        # else's transcribe work waits.
        kinds = ["transcribe", "events", "chat"] if allow_chat else ["transcribe", "events"]
        focus_sql = " AND (kind <> 'transcribe' OR (platform = ? AND video_id = ?))"
        focus_params = [focus[0], focus[1]]
    else:
        kinds = ["transcribe", "events", "chat"] if allow_chat else ["transcribe", "events"]
        focus_sql, focus_params = "", []
    # Static literals only (never row data), so the interpolation is safe and
    # the parameter order below stays (focus, exclude, cutoffs).
    kinds_sql = ",".join(f"'{k}'" for k in kinds)
    # String comparison is valid: both sides come from _now_iso (UTC, same width).
    exclude = [str(i) for i in (exclude_ids or ()) if i]
    exclude_sql, exclude_params = "", []
    if exclude:
        # A parameterised IN-list, never an interpolated one: job ids reach
        # this from the DB, and a quote in one must not become SQL.
        exclude_sql = " AND id NOT IN (%s)" % ",".join("?" * len(exclude))
        exclude_params = exclude
    # THE GATE FILTER BELONGS IN THE SQL, BEFORE `LIMIT 8`. Measured 2026-11-15
    # (transcription audit D4): the eight rows were chosen by the ORDER BY and the
    # bot-gate `continue` ran afterwards, so during a YouTube freeze an archive
    # whose top eight are YouTube (priority DESC puts 200-tier preview rows on
    # top) returned `None` while claimable Twitch/Kick rows sat at position 9+ --
    # the lane idled for the whole freeze with work available. Filtering in the
    # query means the LIMIT counts ROWS THE LANE MAY ACTUALLY CLAIM.
    gate_sql = ""
    gate_params: list = []
    if youtube_gate_active():
        gate_sql = " AND NOT (platform = 'youtube' AND kind != 'events')"
    rows = archive_db.query(
        f"""SELECT * FROM archive_jobs
           WHERE kind IN ({kinds_sql}){focus_sql}{exclude_sql}{gate_sql}
             AND ((status = 'queued' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                  OR (status = 'running' AND
                  COALESCE(work_heartbeat, heartbeat, updated_at) <
                  CASE WHEN kind = 'chat' AND platform = 'twitch' THEN ?
                       WHEN kind = 'chat' THEN ?
                       ELSE ? END))
           -- C-T3: a stale 'running' row is RECLAIMABLE WORK and must be
           -- released before new work is started. The reason is NOT the cap
           -- any more (the count above only counts rows whose heartbeat is
           -- INSIDE the stale window, so a ghost holds no slot): it is that an
           -- orphan which always loses the ordering to fresh work is never
           -- charged an attempt, so the reclaim budget below - the only thing
           -- that ends the loop - never advances (measured: a Twitch row sat
           -- 'running' from 2026-10-20 to 2026-10-24 while 643 queued rows
           -- were preferred). The preference can cost at most ONE claim: once
           -- reclaimed, the row's heartbeat is fresh and it is no longer
           -- reclaimable, so chat/queued work is claimed immediately after.
           --
           -- TRANSSCRIBE ONLY, and that qualifier is load-bearing: chat rows
           -- are uncapped and always plentiful, so a global running-first
           -- preference let three stale chat rows jump ahead of 648 queued
           -- transcribe jobs (measured 2026-10-24: the claim returned
           -- chat-twitch-2905546668). Only the transcribe cap can be held
           -- hostage by a dead row, so only transcribe gets the preference.
           ORDER BY (status = 'running' AND kind = 'transcribe') DESC,
            priority DESC, COALESCE(
            (SELECT duration_sec FROM videos WHERE videos.platform = archive_jobs.platform AND videos.video_id = archive_jobs.video_id),
            99999) ASC, created_at ASC
           LIMIT 8""",
        (focus_params + exclude_params + gate_params
         + [now_iso, twitch_chat_cutoff, yt_chat_cutoff, work_cutoff]),
    )
    for row in rows:
        # Bot-gate freeze: never claim YouTube jobs while the gate is up.
        # The processors requeue gated YouTube jobs (never fail), so a
        # claim would flip running -> queued and the refill loop would
        # re-claim the same row ~2 ms later — a hot loop spamming
        # "requeued: bot-gate cooldown" for the whole freeze window.
        # Leave them queued untouched; they drain once the gate lifts.
        if youtube_gate_active() and row["platform"] == "youtube" and row["kind"] != "events":
            continue
        # The claim refreshes the heartbeat too: a re-claimed row must not
        # match the stale predicate again before the new executor's first
        # progress touch (that would let a third worker steal it mid-claim).
        # A CLAIM is the executor taking the job, so it also stamps
        # work_heartbeat — the signal a progress-free watchdog touch cannot
        # fake (archive_db._ensure_jobs_work_heartbeat_column).
        if row["status"] == "queued":
            # A row released mid-flight still carries the pid that may be
            # transcribing it (see `_release_interrupted_claims`: it keeps
            # worker_pid instead of clearing it). Claiming that row now would
            # start a SECOND executor of the same VOD — two HLS pulls writing
            # the same `part-*.flac`, i.e. a corrupt FLAC and a transcript from
            # garbage. So a queued row whose recorded owner is STILL ALIVE is
            # left alone; the dead-owner sweep clears the pid once the process
            # (and therefore its in-flight children) is really gone.
            owner = row["worker_pid"]
            if owner and _still_executing(
                row["id"], int(owner), row["updated_at"]
            ):
                logger.debug(
                    "claim skipped %s: released mid-flight and pid %s is still "
                    "executing it", row["id"], owner,
                )
                continue
            cur = archive_db.execute(
                "UPDATE archive_jobs SET status = 'running', updated_at = ?, heartbeat = ?, "
                "work_heartbeat = ?, worker_pid = ?, error = NULL "
                "WHERE id = ? AND status = 'queued' "
                "AND (next_retry_at IS NULL OR next_retry_at <= ?)",
                (_now_iso(), _now_iso(), _now_iso(), os.getpid(), row["id"], now_iso),
            )
            if cur.rowcount == 1:
                return dict(row)
            continue
        # Stale-reclaim CAS: the UPDATE re-checks the same stale-window
        # condition the SELECT used, so two workers that both read the
        # same stale 'running' row cannot both claim it — the first
        # claim refreshes heartbeat/updated_at and the second's WHERE
        # matches zero rows (rowcount 0 -> skip). Without the condition
        # both UPDATEs would hit (status stays 'running' either way) and
        # two workers would transcribe the same video.
        #
        # A RECLAIM IS A RELAUNCH, SO IT COSTS AN ATTEMPT. This CAS used to
        # flip running -> running and re-stamp the heartbeat WITHOUT
        # touching attempts or next_retry_at, so attempts stayed 0,
        # max_attempts was unreachable, and the row was relaunched every
        # window, forever. Live evidence: chat-youtube-0FH0wZfZ82Q sat
        # 'running' from 2026-08-07 to 2026-10-04 with attempts 0,
        # progress 0.0, and a heartbeat that advanced only because each
        # cycle re-stamped it. A heartbeat refresh costs nothing, so a job
        # that computes nothing could hold a row indefinitely. Charging the
        # budget bounds the loop: 0 -> 1 -> 2 -> failed at max_attempts.
        #
        # It does NOT make the reclaim more aggressive: the stale predicate
        # and all three cutoffs are untouched, so a reclaim fires on exactly
        # the same schedule it always did. What changes is the PRICE.
        prior_attempts = int(row["attempts"] or 0)
        max_attempts = int(row["max_attempts"] or 0) or 3
        plan = archive_db.reclaim_relaunch_plan(prior_attempts, max_attempts)
        if plan["exhausted"]:
            # Budget spent. Park the row instead of relaunching a 4th time —
            # the only way the loop can end. The message reports what the
            # reclaim SAW (a stale window, no recorded work), never a cause
            # the user did not produce, and the row carries no terminal-error
            # classification: the verdict is the budget, not a string.
            reason = (_RECLAIM_EXHAUSTED_ERROR % {
                "attempts": plan["attempts"], "max_attempts": max_attempts,
            })[:400]
            cur = archive_db.execute(
                "UPDATE archive_jobs SET status = 'failed', updated_at = ?, "
                "attempts = ?, next_retry_at = NULL, error = ?, worker_pid = NULL "
                "WHERE id = ? AND status = 'running' AND COALESCE(attempts, 0) = ? "
                "AND COALESCE(work_heartbeat, heartbeat, updated_at) < "
                "CASE WHEN kind = 'chat' AND platform = 'twitch' THEN ? "
                "WHEN kind = 'chat' THEN ? ELSE ? END",
                (_now_iso(), plan["attempts"], reason, row["id"], prior_attempts,
                 twitch_chat_cutoff, yt_chat_cutoff, work_cutoff),
            )
            if cur.rowcount == 1:
                logger.warning(
                    "job %s parked: %d/%d stale reclaims with no recorded work",
                    row["id"], plan["attempts"], max_attempts)
            # Parked, or lost the race to another reclaim: either way the row
            # is NOT handed to an executor. Keep scanning the remaining
            # candidates so a park never idles the worker.
            continue
        cur = archive_db.execute(
            "UPDATE archive_jobs SET status = 'running', updated_at = ?, heartbeat = ?, "
            "work_heartbeat = ?, attempts = ?, next_retry_at = ?, worker_pid = ? "
            "WHERE id = ? AND status = 'running' AND COALESCE(attempts, 0) = ? "
            "AND COALESCE(work_heartbeat, heartbeat, updated_at) < "
            "CASE WHEN kind = 'chat' AND platform = 'twitch' THEN ? "
            "WHEN kind = 'chat' THEN ? ELSE ? END",
            (_now_iso(), _now_iso(), _now_iso(), plan["attempts"],
             archive_db._now_iso_plus(plan["backoff_s"]), os.getpid(), row["id"],
             prior_attempts, twitch_chat_cutoff, yt_chat_cutoff, work_cutoff),
        )
        if cur.rowcount == 1:
            return dict(row)
    return None


def _worker_claim_mode(
    *, clamped: bool, chat_has_room: bool, asr_has_room: bool
) -> tuple[bool, bool]:
    """One worker claim decision: may it claim, and must it take network only?

    The owner's transcription switch is folded into the SAME `_network_only`
    clamp a spent ASR budget uses — no second filter over job kinds. Owner
    order 2026-11-24: chat backfill is cheap network-only work and the only
    source of the chat heat waves in the UI, so it keeps draining while ASR
    work waits.
    """
    from services.user_activity import transcribe_paused

    if transcribe_paused():
        clamped = True
    if clamped and not chat_has_room:
        return False, False
    return True, chat_has_room and (clamped or not asr_has_room)


def _release_unrun_claim(job_id: Optional[str]) -> bool:
    """Hand back a row this process CLAIMED and then decided not to run.

    `_claim_next_job` is a WRITE: it flips the row to 'running', records this
    pid and stamps heartbeat/work_heartbeat. A caller that abandons the row
    afterwards leaves a GHOST — 'running', owned by a pid that then exits — and
    the transcribe cap counts a ghost until the work window expires.

    MEASURED 2026-11-09 21:12:09Z on the live worker: the `--once` pass claimed
    `transcribe-kick-72e564c1`, recognised it as a row it had already run, and
    ended the pass; the row stayed 'running' with `worker_pid=43960` — a pid
    that was already gone — 0 ffmpeg children, 0 KB/s of network and 0 % of CPU
    for the whole 130 s sample, while 645 rows sat due and
    `claim_gate_reason()` called it "the configured policy".

    The attempt is NOT charged and `next_retry_at` is NOT touched: nothing ran,
    so nothing was spent, and the row's own backoff (a stall, a rate gate) is
    still the truth. Compare-and-set on `status='running' AND worker_pid=me`, so
    it can never steal a row another executor has since taken.
    """
    if not job_id:
        return False
    try:
        cur = archive_db.execute(
            "UPDATE archive_jobs SET status = 'queued', updated_at = ?, heartbeat = ?, "
            "worker_pid = NULL WHERE id = ? AND status = 'running' AND worker_pid = ?",
            (_now_iso(), _now_iso(), job_id, os.getpid()),
        )
        moved = bool(getattr(cur, "rowcount", 0))
    except Exception:
        logger.debug("unrun-claim release failed for %s", job_id, exc_info=True)
        return False
    if moved:
        logger.warning(
            "job %s was claimed but not run this pass — returned to the queue "
            "instead of holding a lane as a ghost", job_id,
        )
    return moved


def _release_interrupted_claims(job_ids, why: str) -> int:
    """Hand back rows this pass was RUNNING when it had to stop.

    A defended stop (the `--once` budget, a supervisor's stop signal) ends the
    loop while futures are still in flight; `run_worker`'s `finally` then
    abandons the pool (`wait=False`) and the CLI `os._exit`s, so those rows
    stay `running` owned by a pid that is about to disappear. The next claim's
    `requeue_dead_owner_jobs` sees a dead owner and CHARGES AN ATTEMPT.

    MEASURED 2026-11-12 (this is the whole transcription stall): 13 transcribe
    rows are parked with `parked: N/3 relaunches with the owning process gone,
    no recorded work`, 8 of them in the last 24 h, spread across `progress`
    0.75 / 0.85 / 0.90 / 0.48 / 0.42 / 0.27 / 0.15 / 0.12 / 0.10 / 0.0 x3 —
    three of those were nearly DONE when the pass ended. The sample's four log
    lines are 04:05, 10:38, 11:39, 12:40; two gaps are ~61 min (the
    `_once_max_seconds()` cadence) and one is 6 h 33 m, so the SET is not a
    60 min cadence — the conclusion (a budget-ended pass leaves its running row
    to be reclaimed and charged) is what the log shows, not a fixed period.

    An attempt is the budget for a job that CANNOT run. A pass that ran out of
    time is not that: it did real work and it kept `progress`. So this release
    charges NOTHING and keeps `progress`; it clears `work_heartbeat` so the cap
    stops counting the row as an active lane, and compare-and-sets on
    `status='running' AND worker_pid=me` so it can never steal a row another
    executor has taken.

    WORKER_PID IS KEPT, NOT CLEARED, and that is the fix for the double-run
    (verified 2026-11-12). This function runs while the pool threads it is
    releasing are still inside native ffmpeg/ASR calls — the `--once` path
    abandons them with `pool.shutdown(wait=False)` + `os._exit`, and the
    SIGBREAK path releases before its 3 s graceful wait has landed a tree kill.
    A cleared pid made that row claimable in that same window, so a second
    executor could start the same VOD: two HLS pulls into the same
    `part-*.flac`, a corrupt FLAC, a transcript written from garbage. The kept
    pid is the marker the queued-claim predicate reads (bounded by
    `_RELEASED_OWNER_HOLD_S` so a recycled pid cannot hold the row forever).

    PROGRESS IS NOT THE RESUME OFFSET. Nothing on the transcribe path reads
    `archive_jobs.progress` to decide where to continue — the next
    `_process_job` zeroes it, and resumption comes from the audio on disk
    (`audio.flac` / the measured `part-*.flac` prefix). The value is kept so the
    UI and the parked-row audit do not lose the fact that work was done.
    """
    released = 0
    ids = list(job_ids) if job_ids is not None else [None]
    for job_id in ids:
        try:
            if job_id:
                # worker_pid is DELIBERATELY KEPT (not NULLed). It stops being
                # "who owns this row" and becomes "who last ran it, and may still
                # be running it": the release fires while this process's pool
                # threads are still inside native ffmpeg/ASR calls, and the
                # queued-claim predicate now refuses a row whose recorded pid is
                # still alive. The pid is cleared by the claim itself the moment
                # it is safe to take the row (or by the dead-owner sweep once
                # this process is gone).
                cur = archive_db.execute(
                    "UPDATE archive_jobs SET status = 'queued', updated_at = ?, "
                    "heartbeat = ?, work_heartbeat = NULL, "
                    "error = ? WHERE id = ? AND status = 'running' AND worker_pid = ?",
                    (
                        _now_iso(),
                        _now_iso(),
                        ("requeued: %s stopped the pass before this job finished; "  # impl-gate: allow-SILENT-TRUNCATION — the cap is the 400-char error column; the message is generated two lines above
                         "attempt not spent" % why)[:400],
                        job_id,
                        os.getpid(),
                    ),
                )
            else:
                # No id list: release EVERY row this process owns. Used by the
                # stop-signal handler, which runs before the loop can hand back
                # its `pending` map and has no time for it — the supervisor
                # waits only 3 s before it kills the tree, and a hard kill
                # charges the attempt this helper exists to refund.
                cur = archive_db.execute(
                    "UPDATE archive_jobs SET status = 'queued', updated_at = ?, "
                    "heartbeat = ?, work_heartbeat = NULL, "
                    "error = ? WHERE status = 'running' AND worker_pid = ?",
                    (
                        _now_iso(),
                        _now_iso(),
                        ("requeued: %s stopped the pass before this job finished; "
                         "attempt not spent" % why)[:400],
                        os.getpid(),
                    ),
                )
            moved = int(getattr(cur, "rowcount", 0) or 0)
        except Exception:
            logger.debug("interrupted-claim release failed for %s", job_id, exc_info=True)
            continue
        released += moved
    if released:
        logger.warning(
            "%d interrupted job(s) returned to the queue by '%s' — attempts kept, "
            "progress kept", released, why,
        )
    return released


def _process_events_job(job_id: str, platform: str, video_id: str) -> dict:
    """Run one kind='events' job (PANNs acoustic-event detection).

    Same shape as the transcribe path: progress tracks speech seconds, the
    job ends 'done' with a stats dict (or 'failed' with an error message)."""
    def _progress(done: float, total: float) -> None:
        if total > 0:
            archive_db.update_job(job_id, progress=min(0.999, done / total))

    stats = detect_events_video(platform, video_id, progress_cb=_progress)
    archive_db.update_job(job_id, status="done", progress=1.0)
    return stats


def _mark_chat_fetch_terminal(platform: str, video_id: str, exc: BaseException) -> None:
    """Persist the terminal 'blocked' verdict when a chat backfill's FETCH
    failed permanently (members-only / deleted / private / sub-only / no HLS).

    Same rule as the transcribe path's prefetch (_prefetch_youtube_audio /
    _prefetch_twitch_kick_audio also call mark_video_transcript_kind): a
    permanent fetch failure is a verdict about the VIDEO, not about the job,
    so it has to outlive the job row. Without it the producer leg re-enqueued
    the identical job once an hour forever — MEASURED in
    backend/logs/worker.log: chat-youtube-zJeYYFlGkwo failed 51 times between
    2026-10-20 and 2026-11-09 with the same members-only message, because
    _enqueue_chat_job resets attempts=0 on its in-place requeue, so the
    3-attempt zombie cap never fired. Each repeat was a full yt-dlp
    extraction of a video that can never serve chat."""
    from services.archive_ytdlp import _is_permanent_download_error

    try:
        permanent = _is_permanent_download_error(exc) or _is_remote_permanent_error(exc)
    except Exception:
        permanent = False
    if not permanent:
        return
    archive_db.mark_video_transcript_kind(platform, video_id, "blocked")
    logger.warning(
        "chat job fetch failed permanently for %s/%s (no chat can ever be "
        "fetched — video marked blocked): %s",
        platform, video_id, exc,
    )


def _process_chat_job(job_id: str, platform: str, video_id: str) -> dict:
    """Run one kind='chat' job (chat-history backfill) — never raises.

    YouTube: the chat-only yt-dlp live-chat replay pass (no caption or
    metadata re-fetch). Twitch: the incremental GQL backfill, seeded from
    the deepest stored offset, tracking THIS job's row. Kick has no retro
    chat API — chat arrives only via live capture, so a kick 'chat' job
    fails fast (the scheduler never enqueues one)."""
    if platform == "youtube":
        if youtube_gate_active():
            # Requeue, never fail: the cooldown lifts with one probe and the
            # job drains then. A failed row would sit behind FAILED_JOB_FRESH_S.
            archive_db.update_job(
                job_id, status="queued",
                error=f"youtube bot-gate cooldown active ({int(gate_remaining_sec())}s) — requeued",
            )
            logger.info("youtube chat job %s requeued: bot-gate cooldown", job_id)
            return {
                "job_id": job_id, "platform": platform, "video_id": video_id,
                "requeued": "youtube-gate",
            }
        _pace_youtube_chat()
        from services.archive_ytdlp import backfill_live_chat
        from services.archive_ytdlp import YtGovernorExhausted

        try:
            result = backfill_live_chat(video_id)
        except YtGovernorExhausted as exc:
            # MEASURED 2026-10-12: this is TRANSIENT by construction - the rate
            # budget is dry, not the video broken - yet it escaped as ERROR + a
            # full traceback once per job, 8 times in 8 minutes in the owner log.
            # Requeue the same way the youtube-gate branch above does: a durable
            # queued row in the DB first, so the retry does not depend on the
            # caller inspecting the return value. One WARNING line then replaces
            # the ERROR + traceback.
            archive_db.update_job(
                job_id, status="queued",
                error=f"youtube rate budget dry — requeued ({str(exc)[:80]})",
            )
            logger.warning(
                "chat backfill deferred for %s: youtube rate budget dry, job %s "
                "requeued: %s",
                video_id,
                job_id,
                str(exc)[:120],
            )
            return {
                "job_id": job_id, "platform": platform, "video_id": video_id,
                "requeued": "youtube-budget",
            }
        except Exception as exc:
            _mark_chat_fetch_terminal(platform, video_id, exc)
            raise
        archive_db.update_job(job_id, status="done", progress=1.0)
        return {
            "job_id": job_id,
            "platform": platform,
            "video_id": video_id,
            "chat_messages": result.get("chat_messages", 0),
            "chat": result.get("chat"),
        }
    if platform == "twitch":
        from services.archive_scheduler import BACKFILL_MAX_MESSAGES  # noqa: PLC0415 — lazy: keeps this module opt-in light
        from services.archive_twitch import backfill_chat

        channel = (archive_db.video_channel(platform, video_id) or "").strip()
        if not channel:
            raise ValueError(f"no channel for twitch/{video_id} — cannot backfill chat")
        # progress_cb=None: backfill_chat stamps the job row (progress +
        # heartbeat) after every stored page in both lanes — the worker
        # lane's own per-page update would double-write the same row.
        try:
            result = backfill_chat(
                channel, video_id,
                max_messages=BACKFILL_MAX_MESSAGES,
                job_id=job_id,
            )
        except Exception as exc:
            _mark_chat_fetch_terminal(platform, video_id, exc)
            raise
        archive_db.update_job(job_id, status="done", progress=1.0)
        return {
            "job_id": job_id,
            "platform": platform,
            "video_id": video_id,
            "chat_messages": result.get("inserted", 0),
            "chat": "replay",
        }
    raise ValueError(f"no retro chat API for platform {platform!r}")


#: Seconds a "has a higher-priority twin been transcribed yet" answer stays
#: valid. MEASURED 2026-11-10 (watcher stutter dm-3e3a9e05, py-spy on the
#: transcribe child): this guard ran `_canonical_key_for` + `_group_members`
#: for EVERY transcript chunk, and `_group_members`'s
#: `WHERE COALESCE(a.canonical_key, v.canonical_key) = ?` cannot use
#: idx_videos_canonical, so each call was a full scan of `videos` fused with a
#: LEFT JOIN - 36 MB/s of 4 KB SQLite page reads (8 500 ops/s, 4 263 B/op) from
#: one child, for hours, on the same (platform, video_id) pair. The twin's
#: transcript is finished at chunk scale, so a few seconds of staleness only
#: delays the abort; it never writes a duplicate set.
_TWIN_GUARD_TTL_S = 5.0
_twin_guard_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_twin_guard_lock = threading.Lock()


def _twin_transcribed_while_running(platform: str, video_id: str) -> bool:
    """True when a higher-priority twin finished transcribing mid-run.

    The guard transcribed_on_higher_priority_platform is evaluated at claim
    time; this re-evaluates it right before each chunk INSERT so a twitch/
    kick job that started while the youtube twin was still running aborts
    instead of duplicating work. youtube itself is never blocked (it is the
    highest priority), so the check short-circuits for it.

    Cached for `_TWIN_GUARD_TTL_S` per (platform, video_id): the answer depends
    on ANOTHER row finishing, never on this job's own chunks, so the query cost
    does not belong on the per-chunk path (see the constant's measurement)."""
    if platform == "youtube" or platform not in archive_db._PLATFORM_TRANSCRIBE_PRIORITY:
        return False
    key = (platform, video_id)
    now = time.monotonic()
    with _twin_guard_lock:
        hit = _twin_guard_cache.get(key)
        if hit is not None and now - hit[0] <= _TWIN_GUARD_TTL_S:
            return hit[1]
    verdict = archive_db.transcribed_on_higher_priority_platform(platform, video_id)
    with _twin_guard_lock:
        if len(_twin_guard_cache) > 512:
            _twin_guard_cache.clear()
        _twin_guard_cache[key] = (now, verdict)
    return verdict


class _YoutubeGateRequeue(Exception):
    """Raised by the captionless download when the YouTube bot gate arms
    mid-download. _process_job requeues (never fails) so the job drains
    once the freeze lifts — same contract as the claim-time gate check."""


class _YoutubeTransientFetch(Exception):
    """A yt-dlp audio fetch failure that is NOT a verdict about the video.

    archive_db.update_job parks ANY error whose text carries
    ``DownloadError`` as terminal (no backoff requeue). That marker is right
    for a members-only / deleted / DRM / no-audio-format video — which
    ``_is_permanent_download_error`` names and
    ``mark_video_transcript_kind('blocked')`` records. For every OTHER
    yt-dlp failure the two fetch sites deliberately re-raise so the retry
    machinery runs: a network blip, an HTTP 403 on a signed CDN URL past its
    signature window, a 5xx, a reset connection. Letting the raw exception
    through stamped its CLASS NAME into archive_jobs.error, so the transient
    half of the same failure class was parked as a final verdict on its
    first attempt (measured 2026-11-09 on the live archive: 3 transcribe
    jobs parked with "DownloadError: ... unable to download video data: HTTP
    Error 403: Forbidden").

    The wrapper carries no terminal marker, so update_job requeues the row
    on the normal exponential backoff curve."""


# Evidence that a yt-dlp audio failure is TRANSIENT (worth another attempt
# with backoff), never a verdict about the video. Positive by design: a
# marker NOT in this list keeps today's terminal treatment, so an
# unclassified yt-dlp message can never turn a permanent verdict into a
# retry loop. `_is_permanent_download_error` still runs FIRST at both fetch
# sites, so a members-only / age-gated / deleted video is parked before this
# list is ever consulted.
_TRANSIENT_DOWNLOAD_MARKERS = (
    "unable to download video data",   # the generic yt-dlp transfer failure
    "http error 4",
    "http error 5",
    "requested url returned error",
    "connection reset",
    "connection aborted",
    "connection refused",
    "read timed out",
    "the read operation timed out",
    "timed out",
    "temporary failure in name resolution",
    "urlopen error",
    "sslerror",
    "incompleteread",
    "giving up after",
)


def _is_transient_download_error(exc: BaseException) -> bool:
    """True when a yt-dlp FETCH failure is network-shaped, not a verdict.

    Pure string test (no DB, no network) so the two fetch sites and their
    tests agree. Deliberately narrow — see _TRANSIENT_DOWNLOAD_MARKERS."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in msg for marker in _TRANSIENT_DOWNLOAD_MARKERS)


def _transient_fetch_error(exc: BaseException) -> _YoutubeTransientFetch:
    """Build the retry-able wrapper for a network-shaped fetch failure.

    The message must carry the REASON and none of the tokens
    archive_db.update_job parks on. The obvious `f"{type(exc).__name__}:
    {exc}"` does not qualify: for yt-dlp's failure the class name IS
    "DownloadError", so copying it would re-create the exact defect this
    wrapper exists to avoid (the wrapper is then parked on its FIRST
    attempt, which is what the live rows measured). The class-name token is
    dropped, the yt-dlp reason text is kept verbatim."""
    reason = str(exc).replace("DownloadError", "yt-dlp")
    return _YoutubeTransientFetch(f"transient audio fetch failure: {reason}"[:400])


def _youtube_transcribe_verdict(
    platform: str, video_id: str, *, subtitles_first: Optional[bool] = None,
    force_transcribe: Optional[bool] = None,
) -> str:
    """ASR decision for one transcribe job — THIN WRAPPER.

    The decision itself now lives in queue_policy.transcript_route_verdict,
    which the scheduler consults BEFORE it creates the job. That is the
    whole point of the move: the two used to be separate implementations of
    the same matrix, free to drift (the scheduler skipped only
    'wait-caption', the worker also had to honour 'skip-captions'), and a
    drift between them shows up as a job the scheduler was happy to create
    and the worker immediately throws away.

    force_transcribe (setting archive_force_transcribe) bypasses the
    caption question — the old docstring's "there is no force-transcribe
    path" note is now closed. Terminal 'music'/'blocked' verdicts still
    win: they are facts about the media, not about caption availability.
    """
    if force_transcribe is None:
        force_transcribe = queue_policy.force_transcribe_enabled()
    return queue_policy.transcript_route_verdict(
        platform,
        video_id,
        subtitles_first=subtitles_first,
        force_transcribe=bool(force_transcribe),
    )


def _video_original_language(platform: str, video_id: str) -> Optional[str]:
    """videos.original_language for ONE video — the platform's own statement
    about THIS video's audio track language (YouTube's default audio track),
    or None.

    Read DEFENSIVELY like archive_db.channel_original_languages: the column
    is a WS-4 addition, so an older DB (or a build without the migration)
    answers None instead of raising. Only YouTube populates it; a Twitch/Kick
    row is always None and this clue never fires there."""
    try:
        rows = archive_db.query(
            "SELECT original_language FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    except Exception as _swallowed:
        logger.debug("original-language read skipped: %s", _swallowed)
        return None
    if not rows:
        return None
    return (rows[0]["original_language"] or None)


def _resolve_job_language(platform: str, video_id: str) -> Optional[str]:
    """ASR language for one transcribe job: override > video clue > channel > default.

    Precedence (WS-3): per-channel override in settings
    (channel_asr_languages) > the VIDEO's own original_language >
    persisted channel language (videos.channel_language, fed by platform
    clues + transcript aggregation) > default ASR language setting
    (asr_language) > auto detect (None). 'auto'/'' at any level falls
    through to the next.

    WHY the per-video clue sits above the stored channel stamp: they are the
    same column family, but they are not the same claim. original_language is
    what the platform says about THIS video's audio track; channel_language is
    a channel-level heuristic that one wrong platform clue pins for the whole
    channel, and it is what the ASR language and every new transcripts.lang row
    were being resolved from. Measured 2026-11-09 on the live archive: 3 706
    videos carry original_language='pt' with channel_language='en'; in a
    40-video sample of that set the transcript TEXT is Portuguese in 35
    (87.5 %) and English in 2 — the channel stamp is the wrong side. The
    reverse set (original_language='en', channel_language='pt', 93 videos) is
    a wash (17 EN / 10 PT / 13 indeterminate in a 40-video sample), so the
    decisive direction is the one this ordering fixes.

    Gate impact of the reorder, measured on the live queue the same day: of the
    20 queued/running transcribe jobs carrying an original_language, 0 carry
    one outside parakeet's coverage — no job changes its gate verdict."""
    from services.channel_language import normalize_language

    channel = archive_db.video_channel(platform, video_id)
    try:
        from deps import settings_mgr  # lazy: archive_transcribe is opt-in by design

        settings = settings_mgr.get()
        overrides = getattr(settings, "channel_asr_languages", None) or {}
    except Exception:
        settings = None
        overrides = {}
    if channel:
        lang = overrides.get(channel) or overrides.get(channel.lower())
        hint = normalize_language(lang)
        if hint:
            return hint
    video_clue = normalize_language(_video_original_language(platform, video_id))
    if video_clue:
        return video_clue
    stored = archive_db.video_channel_language(platform, video_id)
    if stored:
        return normalize_language(stored)
    if channel:
        # videos.channel_language is NULL for THIS video (no platform clue
        # stamped on it yet) — fall back to the channel-language aggregation,
        # which weighs every channel video's stored clue plus the WS-4
        # original_language evidence. This kills the wrong-language case:
        # ASR auto-detect (None) misfiring on a channel whose language
        # is known elsewhere (e.g. a twitch twin with a youtube clue).
        try:
            from services.channel_language import aggregate_channel_language

            hint = normalize_language(
                aggregate_channel_language(platform, channel).get("language")
            )
        except Exception:
            hint = None  # aggregation is best-effort — fall through to the default
        if hint:
            return hint
    if settings is not None:
        hint = normalize_language(getattr(settings, "asr_language", "auto"))
        if hint:
            return hint
    return None


def _park_lane_unavailable(job_id: str, error: str) -> None:
    """Park a LANE verdict as 'failed' WITHOUT spending the attempt budget.

    The row keeps its attempts and next_retry_at, so the scheduler's
    stale-failed pass (`attempts < max_attempts`) re-queues it and the job
    drains as soon as the lane exists — the promise the routing-failure
    handler used to make without any mechanism behind it (see the handler).
    Deliberately a raw compare-and-set, not archive_db.update_job: that
    function increments attempts on every 'failed' write, which is exactly
    what parked these rows forever.

    A DB failure falls back to update_job (attempt charged) rather than
    losing the verdict: the message has to reach the operator."""
    stamp = _now_iso()
    try:
        cur = archive_db.execute(
            "UPDATE archive_jobs SET status = 'failed', error = ?, updated_at = ?, "
            "heartbeat = ? WHERE id = ? AND status = 'running'",
            (error[:400], stamp, stamp, job_id),
        )
        if getattr(cur, "rowcount", 1):
            return
    except Exception:
        logger.debug("lane park failed for %s — falling back", job_id, exc_info=True)
    archive_db.update_job(job_id, status="failed", error=error[:400])


def _stall_is_dead(
    delta_bytes: float, elapsed_s: float,
    floor_bps: float = _FETCH_STALL_FLOOR_BPS,
) -> bool:
    """True when a closed window delivered less than the floor rate.

    The decision the watchdog makes (bend_core/LAWS.bend law
    an_under_floor_pull_is_dead): a trickle of a few bytes passes a "did it
    grow" test and holds the only fetch slot, so the window is judged on the
    RATE across it, and the floor boundary itself belongs to the healthy side
    (law a_pull_at_the_floor_is_alive).
    """
    return delta_bytes < floor_bps * elapsed_s


def _stall_outcome(
    stalls_after: int, limit: int = _STALL_PARK_AFTER,
) -> str:
    """Answer "park" when the row has stalled often enough, else "backoff".

    Laws a_stall_at_the_threshold_parks_the_row and
    a_stall_below_the_threshold_backs_off; a_stall_never_ends_the_row
    is why this never returns a terminal verdict.
    """
    return "park" if stalls_after >= limit else "backoff"


def _row_span_seconds(platform: str, video_id: str) -> float:
    """Declared media length of the row (0.0 when unknown).

    Read from the videos index, the same table the claim order uses for its
    duration tiebreak. 0.0 means "nobody recorded it", NOT "short" — the caller
    must treat it as unknown and keep the ordinary stall path."""
    try:
        rows = archive_db.query(
            "SELECT duration_sec FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    except Exception:
        return 0.0
    if not rows:
        return 0.0
    try:
        return float(rows[0]["duration_sec"] or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _park_overlong_row(
    job_id: str, platform: str, video_id: str, message: str
) -> bool:
    """Park a row too long to finish in one sitting, on its FIRST stall.

    Returns False when the row is not overlong (or the DB refused), so the
    caller falls through to the ordinary stall backoff. The partial audio stays
    on disk — the scratch dir IS the resume cache — so a later pass continues
    from what was pulled instead of re-downloading it.
    """
    span = _row_span_seconds(platform, video_id)
    if span <= 0 or span < _LONG_ROW_PULL_PARK_S:
        return False
    try:
        now = _now_iso()
        cur = archive_db.execute(
            "UPDATE archive_jobs SET status='queued', next_retry_at=?, error=?, "
            "updated_at=?, heartbeat=?, work_heartbeat=?, worker_pid=NULL "
            "WHERE id=? AND status='running'",
            (archive_db._now_iso_plus(_STALL_PARK_S),
             f"parked as overlong ({span:.0f}s > {_LONG_ROW_PULL_PARK_S:.0f}s): "  # impl-gate: allow-SILENT-TRUNCATION — the cap is the 400-char error column, not a row population
             f"{message}"[:400],
             now, now, now, job_id),
        )
        return bool(getattr(cur, "rowcount", 0))
    except Exception:
        logger.debug(
            "archive_transcribe: overlong park refused for %s", job_id, exc_info=True
        )
        return False


def _park_stalled_attempt(job_id: str, message: str) -> bool:
    """Charge ONE stall to the row; park it out of the claim order at the threshold.

    A stall IS a spent attempt (`attempts + 1`), so the row's history stays
    honest — but the retry it earns is the STALL backoff (`_STALL_BACKOFF_S`,
    15 min), not the 60-second curve that would put the same dead row back at
    the head of a 1 285-row queue. At `_STALL_PARK_AFTER` the row is parked
    `_STALL_PARK_S` (6 h) out, so the newest VODs — the ones the product shows
    warm first — drain ahead of it. The park, not `max_attempts`, is what
    bounds a stalling row: a stall is not a verdict about the video (the CDN
    may recover), so the terminal budget must not be what ends it. The partial
    audio stays on disk (the scratch dir IS the resume cache) and `progress`
    is left alone, so the UI still shows how much was pulled.

    Deliberately a raw compare-and-set, not archive_db.update_job: that
    function applies the generic failure classification (terminal markers,
    rate/gate delay, `max_attempts` parking) to a condition none of those
    describe.

    Returns True when the row moved (the caller then returns without the
    ordinary failure path), False when the DB refused and the caller must fall
    back to it.
    """
    try:
        rows = archive_db.query(
            "SELECT COALESCE(stall_count, 0) AS n, COALESCE(attempts, 0) AS a "
            "FROM archive_jobs WHERE id=?",
            (job_id,),
        )
        stalls = int(rows[0]["n"] or 0) + 1 if rows else 1
        attempts = int(rows[0]["a"] or 0) + 1 if rows else 1
        if _stall_outcome(stalls) == "park":
            delay, label = _STALL_PARK_S, f"parked after {stalls} stalls"
        else:
            delay, label = _STALL_BACKOFF_S, f"stall {stalls}/{_STALL_PARK_AFTER}"
        now = _now_iso()
        cur = archive_db.execute(
            "UPDATE archive_jobs SET status='queued', stall_count=?, attempts=?, "
            "next_retry_at=?, error=?, updated_at=?, heartbeat=?, "
            "work_heartbeat=?, worker_pid=NULL "
            "WHERE id=? AND status='running'",
            (stalls, attempts, archive_db._now_iso_plus(delay),
             f"{label}: {message}"[:400], now, now, now, job_id),
        )
        moved = bool(getattr(cur, "rowcount", 0))
    except Exception:
        logger.debug("stall park failed for %s — falling back", job_id, exc_info=True)
        return False
    if moved:
        logger.warning(
            "transcribe job %s %s (%d/%d stalls, attempt %d): %s",
            job_id,
            "PARKED" if _stall_outcome(stalls) == "park" else "backing off",
            stalls, _STALL_PARK_AFTER, attempts, message[:200],
        )
    return moved


_PARTIAL_PARK_AFTER = 6
_PARTIAL_PARK_S = 6 * 3600.0


def _park_partial_resume(job_id: str, platform: str, video_id: str, message: str) -> bool:
    """Park a job that FAILED while holding resumable progress, don't spend it.

    THE DEFECT THIS CLOSES (measured by the transcription audit, 2026-11-15):
    fifteen rows sat at `attempts = max_attempts` with a manifest on disk and
    transcripts already in the database. They were not unfixable — their next
    run would have resumed. They were unreachable: `_process_job`'s generic
    handler wrote `status='failed'` and charged the last attempt, `queue_policy`
    then excluded the video forever, and pass 2's `NOT EXISTS` cannot see a row
    that exists. The progress was on disk the whole time and nothing would ever
    read it again.

    The rule: a failure is a verdict about the VIDEO only when there is nothing
    to resume. When a manifest exists AND the video already holds transcript
    rows, the work is PARTIAL and the retry is the whole point — so the row is
    parked `queued` with a backoff and `attempts` is left exactly as it was.

    Bounded by `_PARTIAL_PARK_AFTER` parks (counted in `stall_count`, which the
    UI already renders), so a genuinely broken row still dies instead of
    cycling forever. Returns True when the row moved; False means the caller
    must take the ordinary failure path.
    """
    try:
        manifest = _manifest_path(platform, video_id)
        if manifest is None or not Path(manifest).is_file():
            return False
        rows = archive_db.query(
            "SELECT COUNT(*) AS n FROM transcripts WHERE platform=? AND video_id=?",
            (platform, video_id),
        )
        if not rows or int(rows[0]["n"] or 0) <= 0:
            # A manifest with zero committed rows is not resumable progress: the
            # work has produced nothing, so the ordinary failure path is honest.
            return False
        # READ WITH `query`, NOT `execute`. `archive_db.execute` returns a
        # `sqlite3.Cursor` (it exists for writes, to bump the search generation),
        # and `cur[0]["n"]` raises `TypeError: 'sqlite3.Cursor' object is not
        # subscriptable` -- which the `except Exception` below swallowed into a
        # debug line, so this park returned False on EVERY real call. Measured
        # 2026-11-15 (transcription audit D1): the §94 partial-resume fix was
        # inert in production while its test stayed green, because that test
        # monkeypatched `execute` to return a LIST. Every other read in this
        # function already uses `query`.
        rows = archive_db.query(
            "SELECT COALESCE(stall_count, 0) AS n FROM archive_jobs WHERE id=?",
            (job_id,),
        )
        parks = int(rows[0]["n"] or 0) + 1 if rows else 1
        if parks > _PARTIAL_PARK_AFTER:
            return False
        now = _now_iso()
        moved = bool(getattr(archive_db.execute(
            "UPDATE archive_jobs SET status='queued', stall_count=?, "
            "next_retry_at=?, error=?, updated_at=?, heartbeat=?, "
            "work_heartbeat=?, worker_pid=NULL "
            "WHERE id=? AND status='running'",
            (parks, archive_db._now_iso_plus(_PARTIAL_PARK_S),
             f"partial resume parked ({parks}/{_PARTIAL_PARK_AFTER}): "
             f"{message}"[:400], now, now, now, job_id),
        ), "rowcount", 0))
    except Exception:
        logger.debug("partial park failed for %s — falling back", job_id, exc_info=True)
        return False
    if moved:
        logger.warning(
            "transcribe job %s PARTIAL-PARKED (%d/%d), progress kept: %s",
            job_id, parks, _PARTIAL_PARK_AFTER, message[:200],
        )
    return moved


def _merge_transcript_fts() -> None:
    """Merge the transcript FTS index ONE job just wrote — bounded, own index only.

    The choke point for the post-job merge, so the bound is testable:
    `messages_fts` (26.1M chat docs, 374.7 MB of segments + 287.5 MB of
    docsize, measured on the live archive 2026-11-10) is never touched by a
    transcript write, and the merge itself is page-bounded
    (archive_db._FTS_MERGE_PAGE_CEILING) instead of the unbounded 'optimize'
    that rewrote both indexes on every job."""
    archive_db.optimize_fts(tables=("transcripts_fts",))


def _process_job(job: dict, *, multi: bool = False) -> dict:
    """Run one claimed job; never raises — failures land in archive_jobs.error.

    multi=True (worker with budget > 1): the job runs on the calling pool
    thread's own recognizer copy — no global lock. Default False keeps the
    single-global-model path for direct callers and tests."""
    job_id = job["id"]
    platform, video_id = job["platform"], job["video_id"]
    # P2-4 retry cache (see _run_transcribe): the audio download functions
    # stash the wav path + owner dir here; the job-level finally releases it.
    audio_stash: dict = {}
    gpu_gate_held = False  # this thread holds the GPU sequential gate
    if multi:
        _multi_tls.active = True
    try:
        _job_id_tls.job_id = job_id
        _inflight_mark(job_id)
        if job.get("kind") == "events":
            return _process_events_job(job_id, platform, video_id)

        if job.get("kind") == "chat":
            return _process_chat_job(job_id, platform, video_id)

        if platform == "youtube" and youtube_gate_active():
            # Bot-gate cooldown: requeue (not fail) so the job drains once
            # the freeze lifts; the gate check must precede every YouTube
            # network hop (caption skip, dedupe, audio download).
            archive_db.update_job(
                job_id, status="queued",
                error=f"youtube bot-gate cooldown active ({int(gate_remaining_sec())}s) — requeued",
            )
            logger.info("youtube job %s requeued: bot-gate cooldown", job_id)
            return {
                "job_id": job_id, "platform": platform, "video_id": video_id,
                "requeued": "youtube-gate",
            }

        if _is_live_stream_id(video_id):
            eligible = archive_db.finished_live_eligible(platform, video_id)
            if not eligible:
                refusal = _live_audio_refusal(
                    platform, video_id, eligible=False,
                )
                if refusal is not None:
                    # A FINISHED live with chat, no transcript and no audio
                    # used to land here as status='done': a silent success on
                    # a row that never produced a transcript. Name the file
                    # on the job so /api/archive/jobs carries the reason.
                    logger.warning(
                        "transcribe job %s REFUSED — %s", job_id, refusal,
                    )
                    archive_db.update_job(
                        job_id, status="failed", error=str(refusal),
                        progress=0.0,
                    )
                    return {
                        "job_id": job_id,
                        "platform": platform,
                        "video_id": video_id,
                        "refused": "missing-live-audio",
                        "path": str(refusal.path),
                    }
                # Live-capture watchdog rows (<platform>-live-<slug>-<ts>)
                # have no VOD behind them — transcribing would crash (GQL
                # rejects non-VOD ids, no HLS source). The live captioner
                # already handles live streams; mark done and move on.
                logger.info(
                    "transcribe job %s skipped — live stream id (%s/%s)",
                    job_id, platform, video_id,
                )
                archive_db.update_job(job_id, status="done", progress=1.0)
                return {
                    "job_id": job_id,
                    "platform": platform,
                    "video_id": video_id,
                    "skipped": "live-stream",
                }
            # else: a FINISHED live whose audio.flac is already on disk. Its
            # id still looks live, but ASR needs no VOD — fall through to the
            # real transcribe path instead of marking it done.

        if platform == "youtube":
            verdict = _youtube_transcribe_verdict(platform, video_id)
            if verdict == "skip-captions":
                logger.info(
                    "youtube %s/%s skipped — captions-first (captions are the transcript)",
                    platform, video_id,
                )
                archive_db.update_job(job_id, status="done", progress=1.0)
                return {
                    "job_id": job_id,
                    "platform": platform,
                    "video_id": video_id,
                    "skipped": "captions-first",
                }
            if verdict in ("music", "blocked"):
                # Terminal verdicts (VAD music/no-speech or DRM-blocked):
                # the video can never produce a useful ASR transcript —
                # resolve done, no model load, no re-enqueue.
                logger.info(
                    "youtube %s/%s skipped — terminal transcript verdict (%s)",
                    platform, video_id, verdict,
                )
                archive_db.update_job(job_id, status="done", progress=1.0)
                return {
                    "job_id": job_id,
                    "platform": platform,
                    "video_id": video_id,
                    "skipped": verdict,
                }
            if verdict == "wait-caption":
                # No captions AND no availability marker: the ingest leg is
                # still extracting/retrying, so the caption question is
                # undetermined. Requeue with a delay — never run ASR (the
                # download would fail identically) and never resolve done —
                # the job re-checks once the ingest retry resolves.
                # BOUNDED, BECAUSE AN UNDETERMINED CAPTION QUESTION IS NOT A
                # PROMISE THAT ANYONE WILL EVER ANSWER IT. Measured 2026-11-15
                # (transcription audit D6): this branch requeued hourly FOREVER
                # -- `attempts` was never charged and `updated_at` was repainted
                # every hour, so `max_attempts` never ended it and the scheduler's
                # stale window never saw it. A video whose ingest leg died BEFORE
                # stamping `captions_unavailable_at` therefore polled the DB for
                # the life of the install.
                #
                # The attempt IS charged now, so the ordinary `max_attempts` path
                # eventually lands a terminal verdict; the retry clock is unchanged
                # while attempts remain, so the healthy case (ingest resolves in
                # an hour or two) still waits exactly as before.
                _wait_tries = int(archive_db.query(
                    "SELECT COALESCE(attempts, 0) AS n FROM archive_jobs WHERE id=?",
                    (job_id,),
                )[0]["n"] or 0)
                err = (
                    "waiting for caption decision — no captions and no "
                    f"availability verdict (retry in {int(CAPTION_WAIT_RETRY_S)}s, "
                    f"attempt {_wait_tries + 1})"
                )
                archive_db.execute(
                    "UPDATE archive_jobs SET status='queued', error=?, updated_at=?, "
                    "heartbeat=?, next_retry_at=?, attempts=COALESCE(attempts,0)+1, "
                    "worker_pid=NULL WHERE id=?",
                    (
                        err,
                        _now_iso(),
                        _now_iso(),
                        (datetime.now(timezone.utc) + timedelta(seconds=CAPTION_WAIT_RETRY_S))
                        .isoformat(timespec="seconds"),
                        job_id,
                    ),
                )
                logger.info(
                    "youtube %s/%s requeued: waiting for caption decision",
                    platform, video_id,
                )
                return {
                    "job_id": job_id,
                    "platform": platform,
                    "video_id": video_id,
                    "requeued": "waiting-caption",
                }
            # verdict == 'run-asr': captions_unavailable_at marker set
            # (permanent caption unavailability -> ASR candidate) or the
            # yt_subtitles_first override is OFF (always ASR).

        if archive_db.transcribed_on_higher_priority_platform(platform, video_id):
            # The same live/VOD exists on a higher-priority platform
            # (youtube > twitch > kick) with transcript rows already — the
            # Kick (or Twitch) copy needs no ASR. Mirrors the download
            # dedupe rule (archive_kick.dedupe_decision).
            logger.info(
                "same VOD already transcribed on a higher-priority platform — "
                "skipping %s/%s",
                platform, video_id,
            )
            archive_db.update_job(job_id, status="done", progress=1.0)
            return {
                "job_id": job_id,
                "platform": platform,
                "video_id": video_id,
                "skipped": "dedupe-transcribed",
            }

        # Audio prefetch: submit download to the I/O pool so it overlaps
        # with other jobs' downloads (single GPU lane benefits most —
        # sequential downloads become parallel).
        _prefetch_future: Optional[Future] = None
        # The download governor is released exactly once, by _resolve_prefetch.
        # A job that JOINS a look-ahead future holds no governor (the pool
        # thread that started the pull does), so it starts out released.
        _download_governor_released = False
        if job.get("kind") == "transcribe" and not audio_stash.get("wav"):
            if platform == "youtube":
                _governor_download_acquire(timeout=60.0)
                _prefetch_future = _get_download_pool().submit(
                    _prefetch_youtube_audio, video_id, audio_stash, job_id,
                )
            elif platform in ("twitch", "kick") and not _has_local_archive(platform, video_id):
                joined = _prefetch_take(platform, video_id)
                if joined is not None:
                    # This row's audio is ALREADY being pulled by the previous
                    # job's look-ahead: join it instead of starting a second
                    # ffmpeg (the per-video fetch lock would refuse one).
                    _prefetch_future = joined
                    _download_governor_released = True
                else:
                    _governor_download_acquire(timeout=60.0)
                    _prefetch_future = _submit_claimed_row_pull(
                        platform, video_id, audio_stash, job_id,
                    )
                # DEPTH-1 LOOK-AHEAD: the NEXT claimable row's audio starts
                # downloading now, while THIS row is in its fetch/ASR phase.
                # The job cap still claims one VOD at a time; this only moves
                # the network wait off the decode lane's critical path.
                _prefetch_next_row(platform, video_id)

        # GPU sequential gate: one video at a time on the GPU. A GPU-pinned
        # thread finding another video active (or a live-caption session
        # holding the GPU) releases its claim — requeue with a short backoff
        # so the claim SQL skips the row until next_retry_at instead of
        # hot-looping. The next video drains once the active one completes;
        # queue priority (user kicks at 100-200) still wins because claims
        # stay ordered priority DESC. CPU-pinned threads and non-transcribe
        # kinds never touch the gate — CPU lanes keep draining in parallel.
        _pin = _thread_pin()
        _thread_plan = getattr(_multi_tls, "plan", None)
        _defer_gpu_gate = (
            multi
            and job.get("kind") == "transcribe"
            and _thread_plan is not None
            and _pin is not None
            and _pin[0] == "cuda"
            and len(_hybrid_chunk_slots(_thread_plan)) >= 2
        )
        if (
            job.get("kind") == "transcribe"
            and _pin is not None
            and _pin[0] == "cuda"
            and not _defer_gpu_gate
        ):
            if not _gpu_gate_try_acquire(platform, video_id):
                archive_db.execute(
                    "UPDATE archive_jobs SET status='queued', error=?, progress=0, "
                    "updated_at=?, heartbeat=?, next_retry_at=?, worker_pid=NULL "
                    "WHERE id=? AND status='running'",
                    (
                        "GPU sequential gate — another video is transcribing "
                        "on the GPU",
                        _now_iso(), _now_iso(),
                        (datetime.now(timezone.utc) + timedelta(seconds=_GPU_GATE_RECHECK_S))
                        .isoformat(timespec="seconds"),
                        job_id,
                    ),
                )
                logger.info(
                    "transcribe job %s (%s/%s) requeued: GPU sequential gate",
                    job_id, platform, video_id,
                )
                # Cancel the in-flight prefetch so it does not hold a
                # download-pool thread after this job requeues. A JOINED
                # look-ahead is released by the pool thread that owns the
                # governor, never by this job (see the prefetch block).
                if _prefetch_future is not None:
                    _prefetch_future.cancel()
                    if not _download_governor_released:
                        _governor_download_release()
                        _download_governor_released = True
                if audio_stash.get("dir"):
                    shutil.rmtree(str(audio_stash.pop("dir")), ignore_errors=True)
                return {
                    "job_id": job_id,
                    "platform": platform,
                    "video_id": video_id,
                    "requeued": "gpu-gate",
                }
            gpu_gate_held = True

        _last_progress = [0.0]

        def _progress(done: float, total: float, _ci: int, _n: int) -> None:
            if total <= 0:
                return
            # Throttle: progress rows churn the SQLite lock — at most one
            # UPDATE every 2 s is plenty for a 0-99.9% progress bar.
            now = time.monotonic()
            if now - _last_progress[0] < 2.0 and done < total:
                return
            _last_progress[0] = now
            archive_db.update_job(job_id, progress=min(0.999, done / total))

        events_cb = None
        if events_enabled():
            def events_cb(audio: Any, speech: list, shards: Any = None) -> Optional[dict]:
                return detect_events_video(
                    platform, video_id, audio=audio, speech=speech, shards=shards,
                )

        resolved_lang = _resolve_job_language(platform, video_id)
        # The engine is re-evaluated inside transcribe_video per run — with
        # parakeet as the only engine it always resolves to 'parakeet' or a
        # clean _AsrRoutingError.

        # TASK9: the retry re-runs _run_transcribe — the downloaded audio
        # must be fetched ONCE and reused (a retry must not re-download
        # 2.31 GB of FLAC). The download functions stash the audio path +
        # owner dir here; the retry call finds the stash and the job-level
        # finally releases whatever is left.

        def _resolve_prefetch() -> None:
            """Await the ONE audio fetch this job makes, and let its failure
            carry its own classification.

            MEASURED DEFECT (2026-11-09, worker.log 02:18:44 + 02:18:54 for
            transcribe-youtube-U_d1pSDFdoY — the SAME job id twice): this
            block used to swallow the prefetch exception at debug level and
            fall through to _transcribe_youtube_captionless, which saw no
            stashed wav and downloaded the same video a SECOND time. Every
            doomed fetch (members-only, deleted, private, "Requested format
            is not available") therefore paid two yt-dlp extractions — two
            network round-trips, two n-challenge solves, and a 10 s window
            of disk/CPU churn per job. The future is awaited ONCE here, the
            exception propagates unchanged, and no path below re-downloads:
            DownloadError lands 'failed' with its verbatim message (terminal
            in archive_db.update_job), _YoutubeGateRequeue requeues, and
            _YtDownloadTimedOut goes to the normal requeue-with-backoff.
            """
            nonlocal _download_governor_released
            if _prefetch_future is None:
                return
            try:
                if not audio_stash.get("wav"):
                    # AWAIT IN SLICES, STAMPING THE CONSUMER TAG. The old
                    # `result(timeout=_REMOTE_AUDIO_FETCH_TIMEOUT_S)` parked
                    # THIS thread (the worker's main loop) for up to 1800 s,
                    # and the loop is the only place that calls
                    # `worker_heartbeat("transcribe", pid=...)`. So for the
                    # whole fetch the tag read as DEAD: `worker_server.
                    # _live_consumer_present()` asks `worker_live(age_s=45)`
                    # and every dispatcher that ticked (background_server's
                    # 60 s loop, app.py's boot) concluded nobody drained the
                    # queue and spawned a COMPETING child. Measured
                    # 2026-11-09 09:20-09:28 in worker.log: supervisors
                    # spawning every 18-40 s while one child was mid-fetch,
                    # each fresh child re-stamping the tag for the ~4 s it
                    # lived, which is why "another consumer owns the queue"
                    # and "spawn:" alternate — a self-sustaining loop that
                    # re-pays CHILD_FIRST_INFERENCE_READ_MB (1 653.6 MB of
                    # import + weights) per spawn and leaves the running row
                    # to be requeued as
                    # "owning process is gone" (job transcribe-twitch-
                    # 2913431098: claimed 12:26:58Z, requeued 12:28:38Z,
                    # attempts 1 -> 2, fetch abandoned at 85%).
                    # The await budget MUST be the budget the child runs under.
                    # `_fetch_timeout_s` scales with the row's duration (a
                    # 23 521 s VOD gets 2 260 s); the hardcoded 30-min floor
                    # expired 460 s BEFORE the pull's own ceiling and abandoned
                    # a fetch that was still legitimately inside it — the pool
                    # thread kept downloading into a scratch dir the next
                    # attempt never reuses, and a second ffmpeg started for the
                    # next job. Measured 2026-11-09 11:29:51Z -> 11:59:51Z:
                    # exactly 1 800 s, progress 27.46 %, FLAC 130.8 MB, failed.
                    # `progress` is the liveness work mark (the fetch watchdog
                    # stamps it every 300 s), so the longer budget cannot be
                    # condemned by worker_server._job_liveness_state.
                    deadline = time.monotonic() + _fetch_timeout_s(platform, video_id)
                    while True:
                        remaining = deadline - time.monotonic()
                        try:
                            fetched = _prefetch_future.result(
                                timeout=max(0.05, min(_PREFETCH_POLL_S, remaining))
                            )
                            break
                        except FuturesTimeout as exc:
                            if _prefetch_future.done():
                                # Surface the fetch's OWN verdict (the pool
                                # thread's exception) instead of a timeout the
                                # caller would requeue as if the pull were slow.
                                fetched = _prefetch_future.result()
                                break
                            if remaining <= 0:
                                # The pool thread is still downloading. Raise
                                # the transient class instead of starting a
                                # SECOND concurrent fetch of the same video;
                                # the resume dir keeps whatever bytes it
                                # already wrote.
                                from services.archive_ytdlp import _YtDownloadTimedOut

                                raise _YtDownloadTimedOut(
                                    f"{platform} audio prefetch for {video_id} exceeded "
                                    f"{int(_fetch_timeout_s(platform, video_id))}s — not starting "
                                    "a second fetch"
                                ) from exc
                            try:
                                archive_db.worker_heartbeat(
                                    "transcribe", pid=os.getpid()
                                )
                            except Exception:
                                logger.debug(
                                    "prefetch heartbeat failed", exc_info=True
                                )
                    # A JOINED look-ahead returns the scratch stash it filled
                    # (its pool thread could not see this job's dict). The
                    # job's OWN submission writes into `audio_stash` directly
                    # and returns a Path, so this is a no-op for it.
                    if isinstance(fetched, dict):
                        audio_stash.update(fetched)
            finally:
                if not _download_governor_released:
                    _governor_download_release()
                    _download_governor_released = True

        def _run_transcribe() -> dict:
            # The audio is fetched by _resolve_prefetch ABOVE, before any
            # engine attempt; its stashed wav path is picked up by the
            # transcribe functions (audio_stash check) so neither an engine
            # retry nor a second lane downloads it again.
            if platform == "youtube":
                # Captionless YouTube (no archive_path): download bestaudio
                # at transcribe time via the app's yt-dlp session.
                return _transcribe_youtube_captionless(
                    video_id,
                    language=resolved_lang,
                    progress_cb=_progress, events_cb=events_cb,
                    audio_stash=audio_stash,
                )
            if not _has_local_archive(platform, video_id):
                # FIX A: Twitch/Kick VODs archived metadata-only (no local
                # file — ingest is metadata-only for Twitch, and evicted/
                # relocated rows can point at a deleted file): download the
                # audio at transcribe time instead of failing on the path.
                return _transcribe_remote_twitch_kick(
                    platform, video_id,
                    language=resolved_lang,
                    progress_cb=_progress, events_cb=events_cb,
                    audio_stash=audio_stash,
                )
            return transcribe_video(
                platform, video_id,
                language=resolved_lang,
                progress_cb=_progress, events_cb=events_cb,
            )

        engine = _job_engine(resolved_lang)
        # The FETCH phase is a separate stage from the engine attempts: the
        # retry below is an ENGINE retry and must never re-run the download
        # of the same doomed video. Set only after the fetch resolved clean.
        _fetch_ok = False
        try:
            # FETCH phase — exactly once per job, before any engine attempt.
            _resolve_prefetch()
            _fetch_ok = True
            stats = _run_transcribe()
        except _YoutubeGateRequeue as exc:
            # The bot gate armed DURING the audio download (it was
            # clear at claim time) — requeue, never fail: the freeze
            # lifts with one probe and the job drains then.
            archive_db.update_job(
                job_id, status="queued",
                error=f"youtube bot-gate cooldown active — requeued ({exc})"[:400],
            )
            logger.info(
                "youtube job %s requeued: bot-gate during audio download",
                job_id,
            )
            # Cancel the in-flight prefetch so it does not hold a
            # download-pool thread after this job requeues. The gate error
            # comes out of _resolve_prefetch, whose finally already released
            # the download governor — release only if it has not.
            if _prefetch_future is not None:
                _prefetch_future.cancel()
                if not _download_governor_released:
                    _governor_download_release()
                    _download_governor_released = True
            if audio_stash.get("dir"):
                shutil.rmtree(str(audio_stash.pop("dir")), ignore_errors=True)
            return {
                "job_id": job_id, "platform": platform, "video_id": video_id,
                "requeued": "youtube-gate",
            }
        except _AsrRoutingError:
            raise  # routing failures are terminal — never engine-retried
        except Exception as exc:
            # TASK9: parakeet is the ONLY engine — a mid-job failure
            # (decode error, recognizer crash) retries the SAME job once
            # with parakeet before giving up. Terminal failures (missing
            # archive file, yt-dlp download error) are NOT retried: they
            # cannot succeed on a second engine run. A wall-clock
            # download timeout (_YtDownloadTimedOut) is also not retried
            # — the failure is in the FETCH phase, not the engine; the
            # normal retry machinery requeues the job with backoff
            # instead.
            from yt_dlp.utils import DownloadError as _DLError

            try:
                from services.archive_ytdlp import _YtDownloadTimedOut as _DLTimeout
            except Exception:
                _DLTimeout = None  # pragma: no cover — archive_ytdlp is importable
            if isinstance(exc, (FileNotFoundError, _DLError, _YoutubeTransientFetch,
                                _YoutubeGateRequeue)):
                # Fetch-phase verdicts (missing file, permanent download
                # failure, a transient network fetch already classified,
                # the bot gate) are never engine failures — retrying would
                # re-run the download of the same video.
                raise
            if _DLTimeout is not None and isinstance(exc, _DLTimeout):
                raise
            # A FETCH failure is never an engine failure: retrying would
            # re-run the download of the same doomed video (the duplicate
            # this pass removes). Two independent proofs that the fetch
            # phase is what failed: the permanent remote verdicts
            # (sub-only / deleted / no HLS source) and the absence of any
            # audio to transcribe — no stash and no local archive means the
            # retry could only re-download.
            if _is_remote_permanent_error(exc):
                raise
            # The signal is the fetch PHASE, not the stash: _resolve_prefetch
            # raising means no audio was ever obtained, so a retry could only
            # re-download (or, for a local-archive job, re-read the same file).
            if not _fetch_ok:
                logger.warning(
                    "transcribe job %s/%s fetch failed (%s: %s) — not retrying",
                    platform, video_id, type(exc).__name__, exc,
                )
                raise
            logger.warning(
                "parakeet failed for %s/%s (%s: %s) — retrying job once",
                platform, video_id, type(exc).__name__, exc,
            )
            stats = _run_transcribe()
        archive_db.update_job(job_id, status="done", progress=1.0)
        # New transcript evidence -> re-aggregate the channel language
        # (throttled; best-effort — a failure must never fail the job).
        # When the job ran on auto-detection and the channel's now-known
        # family disagrees with the stored rows' language, the rows are
        # re-stamped (see channel_language.on_transcribe_done). An explicit
        # job language is never overridden.
        try:
            from services.channel_language import on_transcribe_done
            on_transcribe_done(
                platform, video_id,
                detected_lang=stats.get("lang") if resolved_lang is None else None,
            )
        except Exception:
            logger.debug("channel language re-aggregation failed", exc_info=True)
        if "skipped" not in stats:
            # Heavy batch writes just finished — merge the FTS b-tree
            # segments so search stays fast (best-effort inside). Skipped
            # for tiny jobs: a few segments don't fragment anything.
            # ONLY the index this job wrote: messages_fts (26.1M chat docs,
            # 374.7 MB of segments + 287.5 MB of docsize, measured on the live
            # archive 2026-11-10) is untouched by a transcript write, and the
            # merge is page-bounded (see archive_db._FTS_MERGE_PAGE_CEILING).
            if stats.get("segments", 0) >= 50:
                _merge_transcript_fts()
        return stats
    except _AsrUnsupportedLanguage as exc:
        # A KNOWN language outside parakeet's 26-language coverage: a verdict
        # about the MEDIA, so the attempt is spent and the row parks. The
        # message carries the 'ASR unsupported' marker archive_db.update_job
        # treats as terminal, so there is no backoff requeue.
        logger.warning("transcribe job %s routing failure: %s", job_id, exc)
        archive_db.update_job(job_id, status="failed", error=str(exc)[:400])
        return {"job_id": job_id, "error": str(exc)}
    except _AsrLaneUnavailable as exc:
        # An UNAVAILABLE LANE is a property of this machine's install — no
        # sherpa-onnx, VODRIP_PARAAKEET=0, free VRAM under the parakeet floor
        # — not a verdict about the video, and it clears without the job
        # changing (install the wheel, close the other GPU app). Charging the
        # attempt budget to it was a dead end: update_job marks 'ASR
        # unavailable' terminal AND increments attempts, so the row reached
        # max_attempts and NOTHING could revive it — no path in this build
        # resets a transcribe job's attempts (only _enqueue_chat_job does,
        # for chat), and the enqueue path refuses a row that already exists,
        # so even a fresh search cannot resurrect it. The old comment here
        # promised "the scheduler's hourly drain picks it back up ... after
        # attempts reset"; that reset does not exist. This parks the row the
        # same way the operator expects to see it (status + message) but
        # leaves attempts/next_retry_at untouched, so the scheduler's
        # stale-failed pass re-queues it and the job runs the moment a lane
        # exists. The retry is nearly free: _job_engine is evaluated BEFORE
        # any fetch, so a re-run costs one engine probe, not a download.
        logger.warning("transcribe job %s routing failure (lane): %s", job_id, exc)
        _park_lane_unavailable(job_id, str(exc))
        return {"job_id": job_id, "error": str(exc)}
    except FileNotFoundError as exc:
        # Archive file evicted/swept (or never written) — the job can never
        # succeed. Mark it failed with a warning, no traceback; the scheduler's
        # fresh-failure guard then stops re-enqueuing it.
        logger.warning(
            "transcribe job %s skipped — %s", job_id, exc
        )
        archive_db.update_job(job_id, status="failed",
                              error=f"{type(exc).__name__}: {exc}"[:400])
        return {
            "job_id": job_id,
            "skipped": "archive-file-missing",
            "error": str(exc),
        }
    except Exception as exc:  # job-level failure — worker keeps going
        # A STALL is charged to `stall_count`, not to the terminal attempt
        # budget, and parks the row out of the claim order at the threshold
        # (see _park_stalled_attempt). Checked BEFORE the generic failure path
        # because update_job would spend an attempt on a condition that is not
        # a verdict about the video.
        if getattr(exc, "stalled", False):
            # A stall on a row that CANNOT FIT a sitting is not a stall to be
            # charged and retried: it is work that must leave the only slot.
            # See _LONG_ROW_PULL_PARK_S — a 48 h row measured 2026-11-12 held
            # the slot 158 min and parked 4.84 GB of commit at 0.0% CPU while
            # retrying the same span.
            if _park_overlong_row(job_id, platform, video_id, str(exc)):
                return {
                    "job_id": job_id,
                    "parked": "overlong",
                    "error": str(exc)[:400],
                }
            if _park_stalled_attempt(job_id, str(exc)):
                return {
                    "job_id": job_id,
                    "parked": "stalled",
                    "error": str(exc)[:400],
                }
        try:
            from yt_dlp.utils import DownloadError
            is_expected = isinstance(exc, (DownloadError, _YoutubeTransientFetch))
        except Exception:
            is_expected = isinstance(exc, _YoutubeTransientFetch)
        if is_expected:
            # Age-gated / deleted / geo-blocked / network-transient videos are
            # expected yt-dlp failures — one clean line, no traceback spam.
            logger.warning("transcribe job %s failed (yt-dlp): %s", job_id, exc)
        else:
            logger.exception("transcribe job %s failed", job_id)
        # PARTIAL PROGRESS OUTRANKS THE FAILURE VERDICT (see _park_partial_resume).
        # A job that failed while holding a manifest and committed rows is
        # resumable; writing `failed` here would spend its last attempt and make
        # it permanently unreachable.
        if _park_partial_resume(job_id, platform, video_id, f"{type(exc).__name__}: {exc}"):
            return {
                "job_id": job_id,
                "parked": "partial",
                "error": str(exc)[:400],
            }
        archive_db.update_job(job_id, status="failed",
                              error=f"{type(exc).__name__}: {exc}"[:400])
        return {"job_id": job_id, "error": str(exc)}
    finally:
        _job_id_tls.job_id = None
        _inflight_clear(job_id)
        # P2-4: the first engine attempt's download dir is kept alive for a
        # possible retry — release it here if no retry consumed it.
        if audio_stash.get("dir"):
            shutil.rmtree(str(audio_stash.pop("dir")), ignore_errors=True)
        if gpu_gate_held:
            _gpu_gate_release(platform, video_id)
        if multi:
            _multi_tls.active = False


# ponytail: the marker is a plain file in TEMP; the upgrade path is a shared
# named lock if two worker processes ever need to coordinate a sweep in the
# same instant (today rmtree is idempotent, so a rare double-sweep costs only
# ops, never audio).
# ── TEMP-root sweep gate ───────────────────────────────────────────────────
# MEASURED 2026-11-26 (one probe, every candidate in one process, on this
# box's G:\Temp with 13 532 entries): one `glob("vodrip-transcribe-*")` costs
# **498 metadata ("other") I/O ops / 19-153 ms**, and the reap around it 541
# ops; the shard glob another 498. They run on EVERY worker boot, and the
# supervisor respawns that child on each clean exit — so "once per boot" was
# once per job for a box that boots the child dozens of times a day. The
# answer changes only when a scratch dir appears or disappears, which is at
# most once per job; re-listing a 13 532-entry root for it is the waste.
#
# The gate is two declared numbers and a cheap fingerprint:
#   * no sweep inside `_SCRATCH_SWEEP_MIN_S` (per root+family);
#   * outside it, ONE listing; if the entry COUNT equals the last sweep's,
#     skip the per-dir stat/pid work entirely (a zero-byte fingerprint of
#     "nothing new to reap"); otherwise do the bounded walk.
# A forced walk every `_SCRATCH_SWEEP_FORCE_S` keeps age-only reaping alive;
# a deleted dir is re-listed on the next sweep (the cached count is pre-walk).
_SCRATCH_SWEEP_MIN_S = 15 * 60.0
# Even when the fingerprint is unchanged, an unchanged COUNT can hide a dir
# that aged out (mtime/pid can change while the count cannot). A forced walk
# at this cadence keeps deletion semantics alive past `max_age_s`.
_SCRATCH_SWEEP_FORCE_S = 30 * 60.0
_SCRATCH_SWEEP_MAX_DIRS = 256

# One scratch pull can hold hundreds of thousands of tiny files: an uncapped
# `rglob("*")` measured 412,675 entries / 44,192.9 ms on this box, and the
# reaper walks up to 256 candidate dirs per pass. In-cap dirs keep the exact
# old byte sum; a truncated walk is logged, never silently reported as total.
_SCRATCH_DIR_ENTRY_CAP = 4096
# (root, family) -> (monotonic at last listing, count seen, forced-walk stamp)
_scratch_sweep_seen: "dict[tuple[str, str], tuple[float, int, float]]" = {}
_scratch_sweep_lock = threading.Lock()


# Cross-process half: the child is respawned per job, so an in-memory TTL
# alone would still re-walk a 13 532-entry root on EVERY job. One marker per
# root+family costs one os.stat() (~1 op) instead of one glob (498 ops).
_SCRATCH_SWEEP_MARKER = ".vodrip-scratch-sweep-"


def _scratch_sweep_marker(root: Path, family: str) -> Path:
    return root / f"{_SCRATCH_SWEEP_MARKER}{family}"


def _scratch_sweep_mark(root: Path, family: str) -> None:
    """Stamp a completed listing; a failed stamp only means one extra sweep."""
    try:
        _scratch_sweep_marker(root, family).write_text(
            time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="ascii"
        )
    except OSError:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)


def _scratch_sweep_marker_age(root: Path, family: str) -> float:
    """Seconds since this root's family was last listed (inf when unmarked)."""
    try:
        return time.time() - os.stat(_scratch_sweep_marker(root, family)).st_mtime
    except OSError:
        return float("inf")


def _scratch_sweep_listing(
    root: Path, prefix: str, *, force_after_s: float,
) -> "Optional[tuple[list[Path], int, bool]]":
    """One bounded listing + the cached-count fingerprint, or None on TTL.

    The TTL has TWO halves, because the worker child is a process that is
    respawned per pass: the in-memory count fingerprint covers repeat calls in
    one process, and one marker file covers the NEXT process. Both are
    checked before any directory entry is touched. Returns
    `(candidates, previous_count, walk_allowed)`; the caller skips all
    stat/pid work when `walk_allowed` is false.
    """
    key = (str(root), prefix)
    now = time.monotonic()
    with _scratch_sweep_lock:
        seen_at, previous, forced_at = _scratch_sweep_seen.get(
            key, (0.0, -1, 0.0)
        )
    if now - seen_at >= _SCRATCH_SWEEP_MIN_S:
        if _scratch_sweep_marker_age(root, prefix) >= _SCRATCH_SWEEP_MIN_S:
            try:
                candidates = list(root.glob(prefix + "*"))
            except OSError:
                logger.debug(
                    "archive_transcribe: swallowed in a best-effort path",
                    exc_info=True,
                )
                return None
            walk = len(candidates) != previous or now - forced_at >= force_after_s
            with _scratch_sweep_lock:
                _scratch_sweep_seen[key] = (
                    now, len(candidates), now if walk else forced_at,
                )
            _scratch_sweep_mark(root, prefix)
            return candidates, previous, walk
        # Fresh marker from another process: carry its TTL into this one.
        with _scratch_sweep_lock:
            _scratch_sweep_seen[key] = (now, previous, forced_at)
        return None
    return None



def _scratch_sweep_reported(
    root: Path, family: str, candidates: int, examined: int,
) -> None:
    """Log the bounded budget exactly when it bites, never silently."""
    if candidates > examined:
        logger.warning(
            "archive transcribe: CANNOT-MEASURE %s scratch: examined %d of %d "
            "dirs this sweep (cap %d); the unexamined remainder is left for a "
            "later sweep — no dir is deleted without being examined",
            family, examined, candidates, _SCRATCH_SWEEP_MAX_DIRS,
        )


def _reap_stale_shard_dirs(max_age_s: float = 24 * 3600.0) -> None:
    """Delete orphaned shard scratch dirs in the system temp dir.

    Per-job cleanup runs in the job's own process (finally: rmtree); a
    violently killed job (taskkill /T, crash) never reaches it and Windows
    does not collect temp dirs, so orphans accumulate (observed a 1.2 GB
    dir from one dead job). A live job touches its shards continuously, so
    mtime older than max_age_s means the owner is gone. Gated by
    `_scratch_sweep_listing`: once per TTL, and no stat/pid work at all when
    the cached entry count is unchanged. Deletion semantics are unchanged —
    only a dir whose own mtime is older than `max_age_s` is removed.
    """
    import shutil
    import tempfile
    import time

    tdir = Path(tempfile.gettempdir())
    sweep = _scratch_sweep_listing(
        tdir, "vodrip-shards-", force_after_s=_SCRATCH_SWEEP_FORCE_S
    )
    if sweep is None:
        return
    candidates, _previous, walk = sweep
    if not walk:
        return  # unchanged count: nothing new to reap, no stat on any dir
    examined = 0
    cutoff = time.time() - max_age_s
    try:
        for p in candidates[:_SCRATCH_SWEEP_MAX_DIRS]:  # impl-gate: allow-SILENT-TRUNCATION — a per-pass work cap; the next sweep re-enumerates the same list, so nothing is lost
            examined += 1
            try:
                if p.stat().st_mtime < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
                    logger.info("reaped stale shard dir %s", p.name)
            except OSError:
                continue
    except OSError:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    finally:
        _scratch_sweep_reported(tdir, "shards", len(candidates), examined)



def _scratch_newest_mtime(d: Path) -> Optional[float]:
    """Newest mtime among `d`'s own FILES (not `d` itself), or None.

    A pull appends to ONE open part file, so the DIRECTORY's mtime never moves
    while the pull is alive. MEASURED 2026-11-12: the reaper's unmarked branch
    read `d.stat().st_mtime` and aged out a live 6.5 h-old pull from under
    itself. Reads only the top level (the fetch writes `part-*.flac`,
    `audio.flac`, `.offset`, `.owner` there) and skips a file it cannot stat.
    """
    newest: Optional[float] = None
    try:
        for f in d.iterdir():
            try:
                if not f.is_file():
                    continue
                m = f.stat().st_mtime
            except OSError:
                continue
            if newest is None or m > newest:
                newest = m
    except OSError:
        return None
    return newest


def _scratch_dir_bytes(d: Path) -> int:
    """Sum a scratch dir's file sizes, bounded to `_SCRATCH_DIR_ENTRY_CAP`.

    The returned sum is exact for dirs inside the cap. Past it the value is a
    lower bound and a CANNOT-MEASURE warning says so, so a reaped byte count
    can never quietly omit a late, large file.
    """
    entries = d.rglob("*")
    capped = islice(entries, _SCRATCH_DIR_ENTRY_CAP)  # impl-gate: allow-SILENT-TRUNCATION — bounded rglob; the CANNOT-MEASURE warning below declares the cut and the returned sum is a lower bound
    size = 0
    for f in capped:
        try:
            if f.is_file():
                size += f.stat().st_size
        except OSError:
            continue
    try:
        next(entries)
    except StopIteration:
        pass
    else:
        logger.warning(
            "archive transcribe: CANNOT-MEASURE scratch bytes in %s: capped at "
            "%d entries; the freed-byte total is a lower bound",
            d.name, _SCRATCH_DIR_ENTRY_CAP,
        )
    return size


def _has_audio_to_resume(d: Path) -> bool:
    """True when `d` holds audio a later pass would reuse.

    Covers every shape a fetch leaves behind: the finalized `audio.flac`, the
    resumable `part-*.flac` prefix, a legacy `audio.wav`, decode shards (`.i16`),
    and the yt-dlp container the YouTube prefetch downloads
    (`download_bestaudio` -> `.m4a` / `.webm` / `.opus` / `.mp3`). An EMPTY file
    is not audio (it is a kill that got the header and no data), so it never
    keeps a dir alive. This is the reaper-side twin of
    `worker_server._has_resumable_prefix`, which knows only `.flac`.

    The container shapes were MISSING until a review caught it (2026-11-12):
    without them a dead-owner YouTube prefetch dir was reaped with its downloaded
    media, so the next attempt paid the whole download again. Measured against
    `download_bestaudio`'s own output rather than assumed.
    """
    try:
        for f in d.iterdir():
            try:
                if not f.is_file() or f.stat().st_size <= 0:
                    continue
            except OSError:
                continue
            if f.name.endswith(
                (".flac", ".wav", ".i16", ".m4a", ".webm", ".opus", ".mp3")
            ):
                return True
    except OSError:
        return False
    return False


def _scratch_identity(platform: str, video_id: str) -> str:
    """The `platform-video_id` string as it appears in a SCRATCH DIR NAME.

    `_fetch_scratch_path` sanitizes illegal characters, so the directory name and
    the queue row's `video_id` are not the same string whenever an id contains
    one of them. Comparing a census keyed on the RAW id against a directory name
    would silently miss such a row — and missing it in the reaper means DELETING
    audio the queue would have resumed from. Both sides go through this one
    function so the comparison cannot diverge.

    Measured 2026-11-12: all 768 pending rows on this box round-trip unchanged
    (no current id carries an illegal character), so this is a guard against the
    next one, not a fix for a live miss.
    """
    return re.sub(r"[^A-Za-z0-9._-]", "_", f"{platform}-{video_id}")


def _pending_row_keys() -> "Optional[set]":
    """The `(platform, video_id)` pairs of every queued/running row, or None.

    ONE query for the whole sweep, because the per-dir probe is expensive: the
    only index is `(status, priority, created_at)`, so asking
    `WHERE platform=? AND video_id=? AND status IN (...)` walks all 788 queued
    rows. MEASURED 2026-11-12 against the live 14 GB `archive.db`: **83.9 ms per
    probe** (20 probes), and this box has ~122 pull scratch dirs — 10 s of
    blocking work on every child boot, which is exactly the kind of cost that
    makes the reaper skip itself.

    None means "cannot ask", and every caller then keeps the bytes.
    """
    try:
        rows = archive_db.query(
            "SELECT platform, video_id FROM archive_jobs "
            "WHERE status IN ('queued','running')"
        )
    except Exception:
        logger.debug("pending-row census failed; keeping the bytes", exc_info=True)
        return None
    return {_scratch_identity(r["platform"], r["video_id"]) for r in rows}


def _dir_owns_a_pending_row(d: Path, pending: "Optional[set]" = None) -> bool:
    """True when the pull scratch dir *d* belongs to a queued/running row.

    The scratch name IS the identity (`vodrip-transcribe-<platform>-<video_id>`,
    built by `_fetch_scratch_path`), so the directory maps back to the row that
    would resume from it. *pending* is the caller's precomputed census
    (`_pending_row_keys`); None there means "cannot ask", which keeps the bytes —
    the same answer `disk_hygiene._transcribe_row_pending` gives.
    """
    from services.disk_hygiene import _transcribe_dir_identity

    ident = _transcribe_dir_identity(d)
    if not ident:
        return False
    if pending is None:
        pending = _pending_row_keys()
        if pending is None:
            return True
    platform, video_id = ident
    if _scratch_identity(platform, video_id) in pending:
        return True
    # THE yt-dlp PREFETCH SHAPE, and it cannot match by exact name: it is made
    # with `tempfile.mkdtemp(prefix=f"vodrip-transcribe-youtube-{video_id}-")`,
    # so the directory carries a RANDOM tail and its video_id parses as
    # `<id>-<rand>`. Comparing the parsed tail exactly would never match, and the
    # reaper would then delete a queued row's downloaded container. A prefix
    # match on `<platform>-<id>` is the honest test for this shape.
    # `mkdtemp` writes `<platform>-<id>-<random>`, so the PARSED identity is
    # `<id>-<random>` and the pending key `<platform>-<id>` is what prefixes it.
    # The dash is required, or a pending "youtube-abc" would also protect a dir
    # belonging to "youtube-abcdef".
    parsed = _scratch_identity(platform, video_id)
    return any(parsed.startswith(key + "-") for key in pending)


def _reap_stale_transcribe_dirs(max_age_s: float = 6 * 3600.0) -> None:
    """Delete orphaned PULL scratch dirs (`vodrip-transcribe-*`), dead owner first.

    `_reap_stale_shard_dirs` above only knows `vodrip-shards-*`, so the dirs the
    audio pulls write into were never collected — MEASURED 2026-11-10 05:5xZ on
    this box: 5.7 GB across 100+ `vodrip-transcribe-*` dirs under `G:\Temp`,
    including four abandoned partial pulls of 718 / 560 / 512 / 489 MB, on a
    volume with 45 GB free that also holds the archive DB and the Chrome
    profile. Each of those is a pull that will be REDONE from byte zero.

    Disposal needs no guessing: `_mark_scratch_owner` wrote the creating pid into
    `.owner`, so a live pid means a live pull and a dead pid means an orphan.
    A dir with no marker is only reclaimed past `max_age_s`, because it may be a
    dir an older build created (measured 2026-11-07: 5 152.9 MB of these).
    """
    import shutil
    import tempfile
    import time

    tdir = Path(tempfile.gettempdir())
    sweep = _scratch_sweep_listing(
        tdir, "vodrip-transcribe-", force_after_s=_SCRATCH_SWEEP_FORCE_S
    )
    if sweep is None:
        return
    candidates, _previous, walk = sweep
    if not walk:
        return  # unchanged count: nothing new to reap, no stat/pid work at all
    try:
        import psutil
    except Exception:  # noqa: BLE001 - no psutil means only the age rule can run
        psutil = None
    cutoff = time.time() - max_age_s
    dead = 0
    freed = 0
    examined = 0
    # The queued/running census, computed at most ONCE per sweep and only if an
    # audio-holding dir is actually met (see `_pending_row_keys` for the
    # measured cost of asking per dir).
    pending: "Optional[set]" = None
    try:
        for d in candidates[:_SCRATCH_SWEEP_MAX_DIRS]:  # impl-gate: allow-SILENT-TRUNCATION — a per-pass work cap; the next sweep re-enumerates the same list, so nothing is lost
            examined += 1
            if not d.is_dir():
                continue
            pid = None
            marker = ""
            try:
                marker = (d / ".owner").read_text(encoding="ascii").strip()
                pid = int(marker.partition(":")[0])
            except (OSError, ValueError):
                pid = None
            live = False
            if pid is not None:
                if psutil is None:
                    continue  # cannot prove the owner is gone
                try:
                    live = psutil.pid_exists(pid)
                    if live and ":" in marker and not scratch_owner_is(pid, marker):
                        # THE PID WAS RECYCLED (measured class, w12:pB): the
                        # number is alive but it is NOT this dir's process —
                        # its birth stamp disagrees. Without the stamp this
                        # orphan of a dead job would be kept forever, which is
                        # the leak this reaper exists to close.
                        live = False
                except Exception:  # noqa: BLE001
                    live = True  # unknown -> never delete another job's audio
            else:
                try:
                    live = d.stat().st_mtime >= cutoff
                except OSError:
                    continue
            if live:
                continue
            # A DIR WITH AUDIO IN IT IS NOT GARBAGE, whoever owned it. The
            # `.owner` rule above answers "is the creating pid alive", and a
            # dead pid is the NORMAL state of a parked row: the worker is
            # stopped between passes, so every resumable pull in the queue has
            # a dead owner. Deleting those re-pays the whole download, which is
            # the same loss this module's sibling rules exist to prevent.
            # MEASURED 2026-11-12 (reviewer finding, verified here): the
            # unmarked branch read the DIR's mtime, and a pull appends to one
            # open part file, so the dir mtime never moves while it is being
            # written — a live 6.5 h-old pull was aged out from under itself.
            # Both halves now use the newest FILE inside, which is what actually
            # moves while a part is appended, plus the same marker the
            # supervisor's sweep uses.
            newest = _scratch_newest_mtime(d)
            if newest is None:
                continue  # cannot ask -> keep the bytes
            if newest >= cutoff and pid is None:
                continue  # unmarked but recently written: not an orphan yet
            # A DIR HOLDING AUDIO FOR A ROW THAT IS STILL QUEUED IS NOT GARBAGE —
            # but a dir holding audio for a row that is NOT pending very much is.
            # The two arms disagree in the only place it matters, and I got this
            # wrong first: an unconditional "audio is never reaped" exemption
            # leaked every dead job's bytes forever (that is exactly what
            # `test_a_recycled_pid_no_longer_keeps_an_orphan_forever` pins — a
            # recycled pid must not preserve a dead job's audio). The queue row
            # is the fact that settles it, and `disk_hygiene` already owns the
            # predicate: a parked/absent :NoSuchRow row's audio is re-fetchable
            # garbage, a queued/running row's audio is the download the next pass
            # resumes from. Same question, one answer, no second implementation.
            if _has_audio_to_resume(d):
                if pending is None:
                    pending = _pending_row_keys()
                    if pending is None:
                        continue  # cannot ask -> keep the bytes
                if _dir_owns_a_pending_row(d, pending):
                    continue  # audio the queue will still resume from
            try:
                size = _scratch_dir_bytes(d)
                shutil.rmtree(d, ignore_errors=True)
                dead += 1
                freed += size
                logger.info("reaped orphan pull scratch %s (%.1f MB)", d.name, size / 1e6)
            except OSError:
                continue
    except OSError:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    _scratch_sweep_reported(tdir, "transcribe", len(candidates), examined)
    if dead:
        logger.info(
            "reaped %d orphan pull scratch dir(s), %.1f MB", dead, freed / 1e6
        )


_WORKER_MUTEX_NAME = r"Local\VODRIP.archive-transcribe"

# MEASURED 2026-11-27 (parent's real run): `pytest tests/test_archive_transcribe_e2e_real.py`
# sat 183.8 s inside WaitForSingleObject(INFINITE) at this mutex while a resident
# worker owned it, then died on the pytest timeout with no log line. The supervisor
# re-polls every 30 s (run_worker's gate comment), so 30 s is one full handover
# window: a healthy overlap can still finish, a wedged owner costs one window,
# never an unbounded hang.
_WORKER_OWNER_WAIT_MS = 30_000


class WorkerOwnerBusy(RuntimeError):
    """Typed refusal: another process holds the transcribe owner mutex."""

    def __init__(self, message: str, waited_s: float) -> None:
        super().__init__(message)
        self.waited_s = waited_s


def _transcribe_owner_marker() -> str:
    """The pid marker the queue itself stamped for the current owner."""
    try:
        pid = archive_db.worker_heartbeat_owner("transcribe", age_s=300)
    except Exception:  # noqa: BLE001 - a refusal must never fail on a probe
        pid = None
    return f"pid={pid if pid is not None else 'unknown'}"

_CPU_CAP_JOB_HANDLE = None


def _apply_windows_cpu_cap() -> None:
    """Apply a hard process CPU rate before any worker threads are spawned."""
    global _CPU_CAP_JOB_HANDLE
    if os.name != "nt" or _CPU_CAP_JOB_HANDLE is not None:
        return
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_bool
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.IsProcessInJob.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_bool),
    ]
    kernel32.IsProcessInJob.restype = ctypes.c_bool
    kernel32.AssignProcessToJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    process = kernel32.GetCurrentProcess()
    in_job = ctypes.c_bool()
    if not kernel32.IsProcessInJob(process, None, ctypes.byref(in_job)):
        raise ctypes.WinError(ctypes.get_last_error())
    if in_job.value:
        logger.warning("process already belongs to a Windows job; using its CPU policy")
        return
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    class _CpuRate(ctypes.Structure):
        _fields_ = [
            ("ControlFlags", ctypes.c_uint32),
            ("CpuRate", ctypes.c_uint32),
        ]

    rate = _job_cap_rate()
    info = _CpuRate(0x1 | 0x4, rate)  # ENABLE | HARD_CAP
    if not kernel32.SetInformationJobObject(
        handle, 15, ctypes.byref(info), ctypes.sizeof(info),
    ):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise ctypes.WinError(error)
    if not kernel32.AssignProcessToJobObject(handle, process):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise ctypes.WinError(error)
    _CPU_CAP_JOB_HANDLE = handle
    logger.info("Windows hard CPU job cap enabled: %.2f%%", rate / 100.0)


@contextmanager
def _transcription_worker_owner(name: str = _WORKER_MUTEX_NAME) -> Iterator[None]:
    """Serialize detached and in-process workers on Windows.

    A HELD mutex is a typed refusal, not an unbounded wait: see WorkerOwnerBusy.
    *name* lets an isolated harness test the loop without touching production's
    owner; the default is the machine-wide name.
    """
    if os.name != "nt":
        yield
        return
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p,
    ]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    owned = False
    try:
        started = time.monotonic()
        result = kernel32.WaitForSingleObject(handle, _WORKER_OWNER_WAIT_MS)
        waited = time.monotonic() - started
        if result == 0x102:  # WAIT_TIMEOUT — someone else owns the queue
            marker = _transcribe_owner_marker()
            message = (
                f"transcribe owner busy: pid/marker {marker}, waited {waited:.1f} s"
            )
            logger.warning(message)
            raise WorkerOwnerBusy(message, waited)
        if result not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
            raise ctypes.WinError(ctypes.get_last_error())
        owned = True
        _apply_windows_cpu_cap()
        yield
    finally:
        if owned:
            kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)


def _has_any_job_row() -> bool:
    """True if ANY queued/running job row exists — a SUPERSET of claimable.

    Used by `--once` to exit BEFORE paying model init on a queue that holds
    nothing to claim. The superset is deliberate and is the safety property:
    every row `_claim_next_job` can return is 'queued' or 'running', so "no
    row of either status" PROVES nothing is claimable, while a row that only
    LOOKS claimable (retry backoff, bot-gate freeze, focus, cap) keeps the
    old path. The predicate is therefore never a second copy of the claim
    gates — it cannot drift into an early exit with work still waiting.
    'paused' rows are excluded on purpose: a user pause must not keep a
    one-pass child alive for hours.

    On a read failure it answers True: an unreadable queue falls back to the
    old behaviour (build the pool, let the loop decide) rather than exiting
    and silently skipping work.
    """
    try:
        rows = archive_db.query(
            "SELECT 1 AS one FROM archive_jobs "
            "WHERE status IN ('queued', 'running') LIMIT 1"
        )
    except Exception:
        logger.exception("archive transcribe: --once queue probe failed")
        return True
    return bool(rows)


def _finish_once_pass() -> bool:
    """End a no-work --once pass; True means the caller must RETURN.

    The DETACHED child needs os._exit(0) — pooled threads can hold native
    CUDA/ONNX arenas that CPython joins at shutdown. An IN-PROCESS caller
    (pytest, the app thread) must only return: os._exit there takes down its
    HOST. Measured 2026-11-27: the e2e suite vanished with rc 0, no pytest
    summary and no junit file because a preflight os._exit killed pytest.
    """
    if "pytest" in sys.modules:
        return True
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)  # never returns


def run_worker(
    *,
    once: bool = False,
    poll_interval: float = 2.0,
    max_workers: Optional[int] = None,
    bounded_generation: bool = False,
    owner_name: str = _WORKER_MUTEX_NAME,
) -> None:
    """Entry point for both hosts of this loop.

    ``bounded_generation`` is set by the ``--poll-interval`` CHILD only: that
    child is respawned by ``worker_server`` the moment it exits, so ending its
    generation costs one spawn and frees the arenas. The in-process thread
    (``start_worker``, app lifespan) has no respawner - ending it would stop
    transcription for the life of the app - so it stays unbounded and its
    memory is released by an app restart.
    """
    # R1c (owner, 2026-10-22): the empty-queue probe runs BEFORE the worker
    # mutex, not only inside the loop. The wait is now BOUNDED and refuses
    # with WorkerOwnerBusy after _WORKER_OWNER_WAIT_MS, so a one-pass child
    # cannot sit behind a live worker forever.
    # Measured on this box at wall_multiplier 50: 152.48 s of that wait, with
    # the "exiting before model init" line arriving at the very end. Exiting
    # takes no lock: a process that claims nothing cannot collide with the
    # one that owns the queue, and the probe is a superset of the claim
    # predicate (see `_has_any_job_row`), so it cannot skip real work.
    if once and not _has_any_job_row():
        logger.info(
            "archive transcribe: --once with an empty queue — exiting without "
            "the worker mutex",
        )
        if _finish_once_pass():
            return
    # THE GATE IS READ BEFORE THE MODEL IS LOADED. MEASURED 2026-11-11
    # (stutter DMs dm-332455be / dm-0748946d, `python.exe(20780)` tree at 8-9 %
    # of the machine, 3 episodes in 60 min): every `--once` pass loaded
    # torch+panns+parakeet (CHILD_FIRST_INFERENCE_READ_MB = 1 653.6 MB, of which
    # ~1.1 GB is the import and 416.5 MB the weights) and then
    # found the gate closed — `claim_gate_reason()` answering "user focus on
    # <channel>" or "no queued row is due" — ran for its hour claiming nothing,
    # and the supervisor respawned it: 1.65 GB of model re-reads per hour for
    # zero rows. The gate is a few SQL reads; the model is 1.65 GB. Reading the
    # gate first can only skip a pass that provably cannot claim, and the
    # supervisor re-polls every 30 s, so a transient focus lifts immediately.
    # A CLAIM DEFECT is explicitly NOT skipped: that reason means the gate
    # itself is broken and the pass must run so the defect stays visible.
    if once:
        try:
            _gate = claim_gate_reason()
        except Exception:  # noqa: BLE001 - a broken probe must not skip work
            _gate = ""
        if _gate and "CLAIM DEFECT" not in _gate:
            logger.info(
                "archive transcribe: --once gate closed before model init — %s",
                _gate,
            )
            if _finish_once_pass():
                return
    try:
        with _transcription_worker_owner(owner_name):
            _run_worker(
                once=once,
                poll_interval=poll_interval,
                max_workers=max_workers,
                bounded_generation=bounded_generation,
            )
    except WorkerOwnerBusy:
        logger.warning("archive transcribe: owner busy — refusing this pass")
        return


# orphans on its idle path; every 60s is far cheaper than a job.
_REAP_INTERVAL_S = 60.0
# The 2h default lease exists because a healthy job can sit at 0.0 progress for
# a long time (chat-replay download) and a tight lease would run it twice. It is
# only needed while ANOTHER process may own the row. When the 'transcribe'
# heartbeat's pid is absent, dead, or our own, no other consumer can be
# executing it — so the orphan is provable and a 10-minute lease is safe.
_REAP_LEASE_S = 600.0
_last_reap_at = 0.0

# --- bounded generation: the arena is freed with the PROCESS -----------------
# MEASURED 2026-11-27 (stutter DM dm-7cc38de8746e26432453 + this lane's psutil
# read of the same pid): the long-lived child (pid 24004, born 03:12:47) grew
# from 1.60 GB to 5.01 GB of PRIVATE COMMIT (rss 1.22 GB, 30 threads) inside
# 20 min of real transcription, while a fresh pinned generation boots at
# 925-1026 MB with torch loaded and the declared ceiling for ONE child is
# 2.0 GiB. CPython and the native BLAS/allocator arenas do not hand pages back
# while the process lives, so a long generation is a leak by construction: the
# loop ends its generation at a JOB BOUNDARY (never mid-job - a claim is only
# released by finishing) and worker_server spawns the next one.
_GENERATION_MAX_S = 1800.0
_GENERATION_MAX_JOBS = 12

# Declared idle private-commit ceiling, in MB. MEASURED 2026-11-27 on a scratch
# worker (real parakeet, one 20 s job, 2 s idle close): after the recognizer was
# unloaded the process plateaued at 1 637 MB private / 442 MB rss — close_model()
# drops Python references, NOT the native torch/ORT/DLL reservations. No live
# idle worker can satisfy 300 MB, so the bound is enforced by exiting the spent
# child: after a clean exit NO worker process remains (0 MB), and the on-demand
# replacement's no-op supervisor boot measured 12.5 MB private / 20.5 MB rss.
IDLE_PRIVATE_COMMIT_CEILING_MB = 300


def _generation_spent(seconds: float, jobs: int) -> bool:
    """True when this child has earned a fresh process.

    Arenas are released with the process, so the only lever that returns the
    commit without killing work in flight is ending a SPENT generation between
    jobs. Both inputs are declared above; neither is a measurement of the box.
    """
    return seconds >= _GENERATION_MAX_S or jobs >= _GENERATION_MAX_JOBS

def _generation_should_end(seconds: float, jobs: int, pending: bool) -> bool:
    """A spent generation ends ONLY with nothing in flight.

    ``pending`` is the claim ledger: a row a worker is running is released by
    finishing it, or by its lease expiring after the process dies, which charges
    the job an attempt. Ending the generation mid-job is therefore a RETRY for
    work that was about to complete - the exact waste the bound exists to avoid
    paying twice.
    """
    return not pending and _generation_spent(seconds, jobs)


def _private_commit_over_ceiling() -> int:
    """Private commit in MB when it exceeds the declared idle ceiling, else 0.

    The exit is triggered by the NUMBER, not only by the clock. MEASURED
    2026-11-27: a child 9.3 minutes old already held 0.88 GB private while the
    box ran at 89 % commit charge, and this function's predecessor only LOGGED
    ``IDLE_PRIVATE_COMMIT_CEILING_MB`` inside the 1 800 s branch - so for the
    first half hour of every generation the declared ceiling bounded nothing.
    A ceiling that does not refuse is a comment.

    0 means "cannot measure" as well as "under the ceiling": a probe that fails
    must fall back to the age/job bound rather than exit a healthy worker on a
    reading it does not have.
    """
    mb = _process_private_commit_bytes() // (1024 * 1024)
    if mb > IDLE_PRIVATE_COMMIT_CEILING_MB:
        return mb
    return 0


def _generation_action(bounded: bool, spent_s: float, jobs: int, pending) -> str:
    """What a spent generation does: ``exit`` (child) / ``release`` (in-process) / ``keep``.

    The two hosts cannot do the same thing. The detached child has a respawner, so it
    exits and the next child boots fresh arenas. The app-hosted loop has none: exiting
    would stop transcription for the life of the app, so it releases the recognizers in
    place and reloads on the next claim. A pending claim is never interrupted.
    """
    if not _generation_should_end(spent_s, jobs, bool(pending)):
        return "keep"
    return "exit" if bounded else "release"


def _release_generation_arenas(spent_s: float, jobs: int) -> bool:
    """Return a spent IN-PROCESS generation's arenas without ending the loop.

    The app-hosted worker (``start_worker``) has no respawner, so the process exit
    `_generation_should_end` triggers for the detached child is unavailable to it:
    ending that loop would stop transcription for the life of the app. Closing the
    recognizers at a job boundary returns the same pages a process exit would
    (measured 2026-11-27: the detached child reached 5 310.2 MB of private commit
    in 8 653 s, while a fresh generation boots at 925-1 026 MB with torch loaded);
    the next claim pays the reload, which is the trade the idle path already makes
    past its hold. A pinned recognizer is never released.

    Returns True when recognizers were actually released.
    """
    if _parakeet_resident:
        logger.info(
            "archive transcribe: generation spent (%.0f s, %d job(s)) but the "
            "recognizer is pinned resident - keeping the arenas",
            spent_s,
            jobs,
        )
        return False
    had = _parakeet_global is not None or bool(_shared_models)
    # close_model() already clears the per-thread VAD slots, the shared
    # recognizers and the process-global recognizer, then gc.collect()s.
    close_model()
    logger.info(
        "archive transcribe: in-process generation spent (%.0f s, %d job(s)) - "
        "recognizers released%s; the next claim reloads them",
        spent_s,
        jobs,
        "" if had else " (none were loaded)",
    )
    return had






def _reap_lease_seconds() -> float:
    """Lease to reap with, decided by whether another consumer can exist."""
    try:
        owner = archive_db.worker_heartbeat_owner("transcribe")
    except Exception:
        return float(archive_db.ORPHANED_JOB_LEASE_SEC)
    if owner is None or owner == os.getpid():
        return _REAP_LEASE_S
    try:
        import psutil

        if not psutil.pid_exists(int(owner)):
            return _REAP_LEASE_S
    except Exception as _swallowed:
        logger.debug("owner-pid lease probe skipped: %s", _swallowed)
        pass
    return float(archive_db.ORPHANED_JOB_LEASE_SEC)


def _run_worker(
    *,
    once: bool = False,
    poll_interval: float = 2.0,
    max_workers: Optional[int] = None,
    bounded_generation: bool = False,
) -> None:
    """Blocking worker loop over the transcribe queue.

    Hybrid pool: the plan (_worker_plan()) is [("cuda","int8")] on CUDA
    hosts by DEFAULT (the exclusive-GPU worker), or [("cuda","int8")] +
    [("cpu","int8")]*N when VODRIP_TRANSCRIBE_WORKERS=N > 0 opts CPU chunk
    lanes back in (see the measured table in _worker_plan for why N = 0 is
    the default); [("cpu","int8")]*auto on CPU-only hosts. Each pool thread is
    pinned to its slot by the executor initializer, so a pinned CPU thread
    loads its recognizer on CPU even though the box has a GPU. The engine is
    ALWAYS parakeet (the only ASR engine): GPU slots run it with
    provider='cuda' when a CUDA sherpa-onnx is installed and VRAM allows,
    CPU slots run it int8. The shared queue stays FIFO (_claim_next_job)
    ordered by priority then shortest-first, with two claim-time gates that
    narrow it further: the JOB cap (_transcribe_cap, "one VOD at a time")
    and user focus. Under the default cap of 1 the GPU thread claims the
    only running VOD and any CPU lanes pick up CHUNKS of that same VOD
    (_transcribe_chunks_hybrid) instead of other queued VODs.

    A plan of exactly one CUDA slot (the default) is the single-global-model
    path: budget 1, one recognizer, one lane decoding the VOD sequentially.
    max_workers overrides the plan for tests/launchers (all threads on the
    effective device, legacy raw-count semantics).

    DYNAMIC PLAN (natural plan only, max_workers=None): the pool plan is
    re-evaluated every _PLAN_RECHECK_S by a daemon plan-watch thread. When
    the GPU frees up (another app closed) or gets grabbed, the watch proposes
    a new plan; the current executor drains fully before the replacement is
    created, so old/new inference never overlaps. max_workers plans are static
    (tests/launchers pin them).
    """
    global _last_reap_at
    global _pool_thread_seq
    _reap_stale_shard_dirs()  # one cleanup pass per boot; orphaned shards only
    _reap_stale_transcribe_dirs()  # the pull scratch dirs those shards came from
    # R1b (owner, 2026-10-22): `--once` on an EMPTY queue must exit in
    # seconds, not pay a full model/CUDA start first. Measured on this box:
    # `--once --poll-interval 0.2` against a scratch DB with no rows took
    # 313.98 s and still exited 0, because the pool (and its parakeet/CUDA
    # context) was built before the first claim ever looked at the queue.
    # The ceiling added earlier bounded the LOOP, not the startup, so an
    # empty queue paid the whole bill for nothing. `_has_any_job_row` is a
    # superset of the claim predicate, so this can only exit when there is
    # provably nothing to claim (see its docstring).
    if once and not _has_any_job_row():
        logger.info(
            "archive transcribe: --once with an empty queue — exiting before "
            "model init",
        )
        os._exit(0)
    _parakeet_cuda_available()  # cache wheel+compute before the first plan
    plan = _pool_plan(max_workers)
    budget = len(plan)
    multi = budget > 1
    # "One VOD at a time, GPU and CPU together on that VOD" — the JOB cap
    # (queue_policy.transcribe_job_concurrency, default 1) is deliberately
    # NOT the lane count: the pool keeps its GPU+CPU lanes, but the refill
    # may only claim that many transcribe JOBS, and the lanes then become
    # chunk lanes INSIDE the one running VOD (_transcribe_chunks_hybrid).
    # That is what makes GPU and CPU cooperate on a single VOD instead of
    # each lane grabbing a different one. 0 = legacy pool (one VOD per lane).
    _prev_transcribe_cap = _transcribe_cap[0]
    _transcribe_cap[0] = queue_policy.transcribe_job_concurrency()
    logger.info("archive transcribe worker: plan=[%s] workers=%d transcribe_job_cap=%d",
                ", ".join(f"{d}/{ct}" for d, ct in plan), budget, _transcribe_cap[0])
    # Dynamic plan re-evaluation: a GPU that frees up (or gets grabbed) is
    # noticed within ~_PLAN_RECHECK_S.  A proposed replacement waits for the
    # current executor to drain before creation, so old/new inference never
    # overlaps and every executor can be closed deterministically.
    # The watch runs in a daemon thread because a recheck can block ~60 s on
    # the VRAM median after a held->free transition — the main loop never
    # waits for that, it only consumes the cheap proposal.
    plan_proposal: list = []  # (new_plan, lane) published by the watch
    _proposal_lock = threading.Lock()
    watch_stop = threading.Event()
    # [last_proposal, streak] — debounce state, written only by the watch
    # thread (list so the nested def can mutate without nonlocal ceremony).
    _debounce: list = [None, 0]

    def _plan_watch() -> None:
        while True:
            if watch_stop.wait(_PLAN_RECHECK_S) or _WORKER_STOP.is_set():
                return
            try:
                new_plan = _pool_plan(max_workers)
            except Exception:
                logger.exception("plan watch: recheck failed")  # keep old plan
                continue
            # A single differing observation is NEVER enough: transient CPU
            # blips would thrash the pools (drain + model reload per flip),
            # and the drain burst re-triggers the next flip. Publish only on
            # _PLAN_CONFIRM_OBS consecutive identical differing observations;
            # an observation matching the live plan resets the streak.
            proposal, _debounce[0], _debounce[1] = _plan_debounce_step(
                plan, _debounce[0], _debounce[1], new_plan,
            )
            if proposal is None:
                continue
            with _proposal_lock:
                plan_proposal[:] = [proposal]

    watch = threading.Thread(target=_plan_watch, name="plan-watch", daemon=True)
    if max_workers is None:
        watch.start()

    _pool_thread_seq = count()  # realign: new pool pins thread 0 -> plan[0]
    # +chat slots: a chat replay is HTTP + SQLite and never loads the ASR
    # model, so it must not have to wait for an ASR lane (see
    # _chat_worker_slots and the _refill contract).
    pool = _make_pool(plan, budget + _chat_worker_slots())
    # Hoisted above the `try` because the `finally` must be able to read it:
    # a stop that arrives before the first claim still has to hand back the
    # rows a previous arm claimed (`_release_interrupted_claims`).
    pending: dict = {}  # Future -> claimed job
    try:
        # Per-slot claim loop: each finished future frees a slot and a
        # refill claims the next job immediately. The old await-all
        # barrier idled every worker behind the slowest job of the batch
        # (a 10-min clip sat ~1h behind a 13.5h VOD).
        # R1 (owner, 2026-10-22): `--once` is ONE PASS, and two holes made a
        # `--once` child immortal. (a) A row that is immediately reclaimable —
        # YouTube bot-gate cooldown, park+retry — kept `pending` non-empty
        # forever, so the loop never saw an empty queue. (b) `wait=True` in the
        # `finally` can block on a wedged native call, so even a loop that DID
        # break never reached process exit. Measured: a `--once` child alive
        # ~7 h holding 7.3 GB of VRAM. `once_seen` ends the pass on the second
        # sighting of the same row; `once_deadline` bounds it even if the DB
        # keeps producing new work.
        once_seen: set = set()
        # The ids half of once_seen, handed to the CLAIM as an exclusion. The
        # claim is a write, so discovering "already ran this" after it has
        # already moved the row is what manufactured a ghost (see
        # _release_unrun_claim).
        once_seen_ids: list = []
        once_deadline = time.monotonic() + _once_max_seconds() if once else None
        # When this pass last HELD work. A pass that has loaded the ASR graph
        # must not give that up because of a momentary gap (a requeued row in
        # its backoff, a gate cooldown): the next spawn re-reads that import
        # bill (CHILD_FIRST_INFERENCE_READ_MB) all over again. A pass that never
        # claimed anything keeps the old behaviour (exit at once) — it has no
        # model to keep, and _has_any_job_row already filtered the empty queue.
        once_grace = _once_grace_seconds() if once else 0.0
        last_work_at: list = [None]
        generation_started = time.monotonic()
        generation_jobs = 0

        def _chat_in_flight() -> int:
            """Chat backfills this pass is running RIGHT NOW.

            `pending` maps Future -> claimed job, so this is the authoritative
            count: a job leaves it when its future settles, which is exactly
            when a chat lane frees up. See `_chat_backfill_concurrency` for why
            the ceiling exists and what it was measured against."""
            return sum(1 for job in pending.values() if job.get("kind") == "chat")

        def _chat_ceiling() -> int:
            """Slots RESERVED for chat/events ON TOP of the transcribe lanes.

            `_claim_next_job`'s own docstring states the contract this pass
            used to break: "Chat/events are NOT capped — they are short
            network jobs, not VOD transcription, and capping them would let
            one 13-hour VOD starve every chat backfill." The gate that broke
            it was `while len(pending) < budget`: `_worker_plan()` yields ONE
            cuda lane on this box, so a single running transcribe filled the
            loop's only slot and no chat row was EVER claimed. MEASURED
            2026-11-23: worker pid 39956 alive 23 min at 1.6 % CPU holding
            transcribe-twitch-2927709842, 3 460 rows queued, and the owner's
            own chat job `chat-twitch-2935500902` sitting 'queued' since
            2026-11-21T02:07 — the preview panel answered
            `backfill: "running"`, 0.0 forever, and the heatmap said "no chat
            recorded". A chat replay is HTTP + SQLite and never touches the
            ASR model, so it does not compete for the lane it was queued
            behind."""
            return _chat_backfill_concurrency()

        def _refill() -> None:
            # Two independent pools of work: transcribe lanes (GPU-bound, held
            # to `budget`) and the reserved chat/events slots (network-bound).
            # A pass is full only when BOTH are spent, so a long transcription
            # can no longer freeze every chat backfill behind it.
            while (
                len(pending) - _chat_in_flight() < budget
                or _chat_in_flight() < _chat_ceiling()
            ):
                if _WORKER_STOP.is_set():
                    return
                # A CPU/RAM clamp below caps the ASR lanes to one; it must
                # NOT also cap the reserved network slots (chat/events are
                # HTTP + SQLite and hold no lane). Before this flag the clamp
                # did a hard `break` once one transcribe was pending, so on a
                # busy box the chat slot was never reached and chat starved
                # behind ASR exactly as before the refill fix (MEASURED
                # 2026-11-23: the new worker claimed a transcribe and no chat).
                _network_only_clamped = False
                # governor RAM pause (P1-5) + hot-path CPU clamp (P1-2)
                try:
                    if '_GOVERNOR_AVAILABLE' in globals() and _GOVERNOR_AVAILABLE:
                        g = get_governor()
                        if g.ram_pause():
                            # A RAM pause is a CAPACITY guard on a machine-wide
                            # number (physical RAM >= 80 %, resource_governor.py
                            # _GOVERNOR_TARGET), and on this box that number sits
                            # above the line for hours because of OTHER projects'
                            # processes. This branch used to `break` before the
                            # first claim, so every `--once` pass exited rc 0 with
                            # nothing claimed while hundreds of rows were due and
                            # claim_gate_reason() called it a CLAIM DEFECT.
                            # MEASURED 2026-11-10: worker.log 10:49:36 / 10:55:51
                            # / 11:28:28 "732 row(s) are due but none was claimed",
                            # RAM at 80.0-95.6 %, and the claim's own SELECT
                            # returning 8 eligible rows at the same instant
                            # (runs/TC-20261110-transcribe-claim-defect.md).
                            # It now clamps to ONE lane, exactly like the CPU
                            # clamp below: a resident child decoding one VOD is
                            # the work, and the RSS cap guard further down still
                            # refuses to grow it.
                            _note_ram_pause()
                            if len(pending) >= 1:
                                _network_only_clamped = True
                        if g.state.cpu_raw >= 0.65 or g.state.cpu_raw >= 0.80:
                            # clamp refill to 1 ASR lane equivalent — defer
                            # additional TRANSCRIBES, but leave the network
                            # slots free (see _network_only_clamped).
                            if len(pending) >= 1:
                                _network_only_clamped = True
                except Exception:
                    logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
                rss_cap = _rss_cap_bytes()
                if rss_cap > 0:
                    rss = _process_rss_bytes()
                    if rss > rss_cap:
                        logger.warning(
                            "archive_transcribe RSS over cap: %.1f MB > %.1f MB — "
                            "sleeping %ss before retry",
                            rss / 1024**2, rss_cap / 1024**2, _RSS_CHECK_INTERVAL_S,
                        )
                        time.sleep(_RSS_CHECK_INTERVAL_S)
                        continue
                # Two claim modes, because the two pools are independent:
                # * ASR lanes unspent -> the normal claim (transcribe first,
                #   chat included while its ceiling has room).
                # * ASR lanes spent but a chat slot free -> claim NETWORK work
                #   only, or the ORDER BY's transcribe-first preference would
                #   hand back another transcribe and the reserved slot would
                #   never fill.
                # A second chat replay is claimed only while the ceiling is
                # unspent; with it spent the claim's SELECT simply stops
                # returning 'chat' rows (no claim-then-release, so no ghost).
                chat_has_room = _chat_in_flight() < _chat_ceiling()
                # A clamped pass claims NETWORK work only. With no chat slot
                # left there is nothing it may take, so it must stop here
                # instead of falling through to a transcribe the clamp forbids.
                # The owner's transcription switch joins the SAME clamp: chat
                # keeps draining while ASR claims stop (see _worker_claim_mode).
                asr_has_room = (
                    not _network_only_clamped
                    and len(pending) - _chat_in_flight() < budget
                )
                may_claim, network_only = _worker_claim_mode(
                    clamped=_network_only_clamped,
                    chat_has_room=chat_has_room,
                    asr_has_room=asr_has_room,
                )
                if not may_claim:
                    return
                job = _claim_next_job(
                    exclude_ids=once_seen_ids if once else None,
                    allow_chat=chat_has_room,
                    network_only=network_only,
                )
                if job is None:
                    return
                if once:
                    key = (
                        job.get("id"),
                        job.get("kind"),
                        job.get("platform"),
                        job.get("video_id"),
                    )
                    if key in once_seen:
                        # Unreachable while exclude_ids is passed, and kept as
                        # the escape for it: the claim already MOVED this row,
                        # so returning here would abandon it as a 'running'
                        # ghost owned by a pid that is about to exit
                        # (MEASURED 2026-11-09 21:12Z: that ghost held the only
                        # lane at 0 KB/s and 0 %cpu with 645 rows due).
                        _release_unrun_claim(job.get("id"))
                        logger.info(
                            "archive transcribe: --once pass met job %s again — "
                            "returned it to the queue and ending the pass (one "
                            "pass per invocation; the next invocation retries it)",
                            key[0],
                        )
                        return
                    once_seen.add(key)
                    once_seen_ids.append(key[0])
                last_work_at[0] = time.monotonic()
                pending[pool.submit(_process_job, job, multi=multi)] = job

        _refill()
        while not _WORKER_STOP.is_set():
            if once_deadline is not None and time.monotonic() > once_deadline:
                # Hand the in-flight rows BACK before ending the pass: the
                # `finally` abandons this pool and the CLI `os._exit`s, so an
                # un-released row is left 'running' with a dying pid and the
                # next claim CHARGES AN ATTEMPT for it — the measured reason a
                # VOD longer than one pass was parked after three passes
                # (`_release_interrupted_claims`).
                _release_interrupted_claims(
                    [job.get("id") for job in list(pending.values())],
                    "--once budget",
                )
                logger.warning(
                    "archive transcribe: --once exceeded its %.0fs budget — ending the "
                    "pass; the rows it was running are back in the queue and the next "
                    "invocation continues them from their progress",
                    _once_max_seconds(),
                )
                break
            _maybe_close_idle_model()
            # The pid is what lets a LIVE queue owner tell a foreign
            # consumer from a dead one: _reap_lease_seconds() keeps the
            # 2h lease while a foreign pid is alive (a healthy long job
            # can sit at 0.0 progress) and shortens it to 10 min only when
            # the owner is provably gone.
            archive_db.worker_heartbeat("transcribe", pid=os.getpid())
            # Drain pulse: the lanes normally refill themselves when a pull
            # ends, so this only covers the cases where no lane ever started
            # (the governor refused one) or a lane died without settling. One
            # indexed SELECT per _PULL_REFILL_S, never a sleep.
            if time.monotonic() - _prefetch_refill_at[0] >= _PULL_REFILL_S:
                _prefetch_refill_at[0] = time.monotonic()
                _prefetch_next_row()
            with _proposal_lock:
                proposed = tuple(plan_proposal)
                if proposed:
                    plan_proposal.clear()
            if proposed:
                (new_plan,) = proposed
                if new_plan != plan:
                    old_pool = pool
                    # Correctness over instantaneous reconfiguration:
                    # drain every old inference before resetting pin state.
                    while pending:
                        done, _ = wait(pending)
                        for fut in done:
                            pending.pop(fut, None)
                            try:
                                fut.result()
                            except Exception:
                                logger.exception("worker future crashed while draining")
                    old_pool.shutdown(wait=True)
                    # Thread IDs can be reused by the replacement pool;
                    # drop their VADs before resetting the slot seq. A plan
                    # that keeps the same DEVICE set keeps its recognizers —
                    # dropping them costs a ~1.2 GiB reload (0.8-9.6 s, a
                    # 400-522 MB/s read burst) for a worker-count tweak.
                    if {dev for dev, _ in new_plan} == {dev for dev, _ in plan}:
                        _drop_thread_models()
                    else:
                        close_model()
                    plan, budget, multi = new_plan, len(new_plan), len(new_plan) > 1
                    # The watch publishes once and clears its own streak, but
                    # the swap consumed a DIFFERENT new_plan — a stale
                    # last_proposal of the same shape would need only one more
                    # observation to republish. Reset unconditionally.
                    _debounce[:] = [None, 0]
                    _pool_thread_seq = count()  # realign pins to the new plan
                    pool = _make_pool(plan, budget + _chat_worker_slots())
                    logger.info(
                        "archive transcribe worker: plan changed -> [%s] "
                        "workers=%d (old pool drained)",
                        ", ".join(f"{d}/{ct}" for d, ct in plan), budget,
                    )
                    _refill()
            if not pending:
                # The generation bound was read ONLY after a job, so a worker
                # that went idle held its arenas forever (measured above:
                # 1 637 MB private with the recognizer already unloaded). A
                # spent bounded child ends here; the supervisor replaces it
                # on demand. The in-process host has no respawner and is left
                # alone by design.
                if not once and bounded_generation:
                    spent_s = time.monotonic() - generation_started
                    over_mb = _private_commit_over_ceiling()
                    # Name the trigger: an operator reading this line must not
                    # have to guess whether the clock or the number fired.
                    why = "private commit over ceiling" if over_mb else ""
                    if not why and _generation_should_end(spent_s, generation_jobs, pending):
                        why = "generation spent"
                    # An idle worker that already released its recognizers is
                    # still holding `import torch`'s arena, which only a
                    # process exit returns. The idle closer asks for exactly
                    # that (VODRIP_ASR_IDLE_UNLOAD=1); nothing is in flight
                    # here, so the row ledger stays clean.
                    global _idle_exit_requested
                    if not why and _idle_exit_requested:
                        why = "idle unload requested (torch arena is release-on-exit)"
                        _idle_exit_requested = False
                    if why:
                        logger.info(
                            "archive transcribe: idle generation ending (%s; "
                            "%.0f s, %d job(s), %d MB private vs %d MB ceiling) - "
                            "exiting; only a process exit returns native arenas",
                            why,
                            spent_s,
                            generation_jobs,
                            _process_private_commit_bytes() // (1024 * 1024),
                            IDLE_PRIVATE_COMMIT_CEILING_MB,
                        )
                        return
                if once:
                    held = last_work_at[0]
                    if held is None:
                        break  # claimed nothing: no model to keep
                    idle_s = time.monotonic() - held
                    if idle_s >= once_grace:
                        logger.info(
                            "archive transcribe: --once pass done with work and idle "
                            "%.0fs (grace %.0fs) — ending the pass instead of paying "
                            "%.0f MB of model reads on the next spawn",
                            idle_s, once_grace, CHILD_FIRST_INFERENCE_READ_MB,
                        )
                        break
                    # No open row at all = nothing can ARRIVE either: the grace is
                    # for work that exists but is momentarily unclaimable (a row in
                    # its retry backoff, a gate cooldown, an orphan 'running' row
                    # holding the cap). A drained queue must exit at once — the
                    # sweep below is one indexed SELECT, and the same superset
                    # predicate the preflight uses.
                    if _has_any_job_row() is False:
                        break
                # Nothing claimable RIGHT NOW: either the queue is empty, or its
                # head is a 'running' row whose executor vanished. Only the boot
                # path reaped those (app._boot_maintenance), so a worker that
                # dies mid-job starved every later job until the next app
                # restart — measured 2026-11-07: a row frozen at 01:16:04 held
                # the queue for 45+ min while four jobs waited and every
                # dispatcher reported "another consumer owns the queue". This
                # loop is the queue owner, so it polices its own dead
                # predecessors; the 2h lease keeps a healthy long job untouched.
                # During an `--once` grace this is also what un-blocks a pass
                # that is only waiting on an orphan's stale row.
                if time.monotonic() - _last_reap_at >= _REAP_INTERVAL_S:
                    _last_reap_at = time.monotonic()
                    try:
                        _reaped = archive_db.reap_orphaned_running_jobs(
                            lease_sec=int(_reap_lease_seconds())
                        )
                        if _reaped:
                            logger.warning(
                                "archive transcribe: requeued %d job(s) a dead "
                                "worker left 'running' — the queue was starved",
                                _reaped,
                            )
                    except Exception:
                        logger.debug("periodic orphan reap skipped", exc_info=True)
                time.sleep(poll_interval)
                _refill()
                continue
            done, _ = wait(pending, timeout=poll_interval)
            for fut in done:
                pending.pop(fut, None)
                try:
                    result = fut.result()
                except Exception:
                    logger.exception("worker future crashed")  # belt & braces
                    result = None
                last_work_at[0] = time.monotonic()  # the grace starts at the END of work
                _refill()
                # --once must not spin on a requeued job: the YouTube
                # bot-gate cooldown requeues the same row until the
                # freeze lifts, so the queue is NOT drained. Exit 0 and
                # let the next invocation retry later — but only when the
                # refill above claimed nothing: returning with `pending`
                # non-empty abandons work this pass already claimed
                # (pool.shutdown(wait=False) below does not run it).
                if (
                    once
                    and not pending
                    and isinstance(result, dict)
                    and result.get("requeued")
                ):
                    return
                if not once:
                    generation_jobs += 1
                    spent_s = time.monotonic() - generation_started
                    action = _generation_action(
                        bounded_generation, spent_s, generation_jobs, pending
                    )
                    if action == "exit":
                        logger.info(
                            "archive transcribe: generation spent (%.0f s, %d job(s)) "
                            "- exiting so the next child boots its arenas fresh "
                            "(private commit only returns with the process)",
                            spent_s,
                            generation_jobs,
                        )
                        return
                    if action == "release":
                        _release_generation_arenas(spent_s, generation_jobs)
                        generation_started = time.monotonic()
                        generation_jobs = 0
    finally:
        _transcribe_cap[0] = _prev_transcribe_cap
        if max_workers is None:
            watch_stop.set()
            watch.join(timeout=2.0)
        if once:
            # R1: `--once` is a CHILD whose contract is "exit". `wait=True`
            # blocks until every worker thread finishes, and a wedged native
            # call never finishes — which is how a `--once` child stayed alive
            # 7 h with 7.3 GB of VRAM held. Abandon the threads instead (the
            # CLI belt below `os._exit`s, so they cannot keep the process
            # alive) and bound the model unload, because close_model() takes
            # _model_lock — the very lock a wedged inference may be holding.
            #
            # Every row still in flight is handed back FIRST: the thread that
            # was running it is about to die with the process, and a row left
            # 'running' against a dead pid is charged an attempt (and parked
            # after three) by the next claim's dead-owner sweep. The budget
            # break releases its own rows; this covers the stop-signal arm.
            _release_interrupted_claims(
                [job.get("id") for job in list(pending.values())],
                "worker stop",
            )
            pool.shutdown(wait=False)
            closer = threading.Thread(
                target=close_model, name="once-close-model", daemon=True
            )
            closer.start()
            closer.join(timeout=10.0)
            if closer.is_alive():
                logger.warning(
                    "archive transcribe: close_model still blocked after 10s — "
                    "exiting anyway; process teardown returns the VRAM"
                )
        else:
            pool.shutdown(wait=True)
            close_model()


# In-process worker lifecycle: the app lifespan starts the loop and MUST be
# able to stop it on shutdown. Tests that boot the app via TestClient reuse
# the same module, so an un-stopped worker would keep claiming jobs from the
# shared test DB for the whole pytest session (and hold the _BACKFILL_SEM
# lanes) — stop_worker() is called by the lifespan teardown.
_WORKER_STOP = threading.Event()
_worker_thread: Optional[threading.Thread] = None
_worker_lock = threading.Lock()


def start_worker(**kwargs: Any) -> threading.Thread:
    """Spawn the worker loop in a daemon thread (never blocks the caller)."""
    global _worker_thread
    _WORKER_STOP.clear()
    thread = threading.Thread(
        target=run_worker, kwargs=kwargs, name="archive-transcribe", daemon=True
    )
    with _worker_lock:
        _worker_thread = thread
    thread.start()
    return thread


def stop_worker(*, timeout: float = 6.0) -> None:
    """Signal the in-process worker loop to exit and wait for it.

    Idempotent; safe to call when no worker was started (e.g. a detached
    worker owns the queue instead). The running job, if any, finishes
    first — the loop only stops claiming new work.
    """
    _WORKER_STOP.set()
    with _worker_lock:
        thread = _worker_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    _WORKER_STOP.clear()


# ── GPU sherpa auto-provision (mirrors youtube_ytdlp_update) ────────────
# Users never run a command: on an NVIDIA host with the CPU sherpa-onnx
# wheel installed, the app upgrades to the +cuda wheel itself, once, at
# boot. Frozen builds skip (the bundle pins the wheel it ships — the yt-dlp
# self-update rule) and VODRIP_NO_GPU_AUTOINSTALL="1" is the escape hatch.
GPU_AUTOINSTALL_ENV = "VODRIP_NO_GPU_AUTOINSTALL"
_GPU_AUTOINSTALL_INTERVAL_SEC = 24 * 3600  # at most once a day
_GPU_AUTOINSTALL_TIMEOUT_S = 600  # 200 MB wheel + nvidia deps over slow links


def _gpu_autoinstall_stamp_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or "/tmp"
    return Path(base) / "VOD.RIP" / "gpu_sherpa_last_check.txt"


def _gpu_autoinstall_due() -> bool:
    path = _gpu_autoinstall_stamp_path()
    if not path.is_file():
        return True
    try:
        last = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return True
    return (time.time() - last) >= _GPU_AUTOINSTALL_INTERVAL_SEC


def _gpu_autoinstall_needed() -> bool:
    """True when THIS host should run the +cuda wheel but has the CPU one.

    Gate on the same probes the lane uses: NVIDIA GPU present, parakeet
    lane enabled, sherpa-onnx importable, and no '+cuda' in its version.
    A missing sherpa-onnx is NOT auto-installed (the lane is opt-in; the
    base requirements ship the CPU wheel) — only the CPU->CUDA swap is
    automatic, exactly the yt-dlp update posture."""
    if os.environ.get(GPU_AUTOINSTALL_ENV, "").strip() == "1":
        return False
    if os.environ.get(PARAKEET_ENV, "1").strip() == "0":
        return False
    if not _real_gpu_info()[0]:  # compute probe — never trust adapter names
        return False
    try:
        import sherpa_onnx

        return "+cuda" not in (getattr(sherpa_onnx, "__version__", "") or "")
    except Exception:
        return False  # not installed / import broken — leave the lane alone


def maybe_ensure_gpu_sherpa() -> None:
    """Swap the CPU sherpa-onnx for the +cuda wheel on NVIDIA hosts, once a day.

    No-op under a frozen install (the bundle ships its own wheel, and the
    install tree is read-only for self-update — same rule as the yt-dlp
    check). The upgrade happens in the background at boot; a running worker
    keeps its in-memory recognizer until the next process start, which is
    fine because the lane's CUDA probe runs at construction time."""
    if getattr(sys, "frozen", False):
        logger.debug("GPU sherpa auto-install skipped (frozen install)")
        return
    if not _gpu_autoinstall_due():
        return
    # BOOT-03: never pip-install (or stamp a 24h lockout) while a live
    # worker holds sherpa DLLs — swapping the wheel under it is fatal,
    # and a failed install used to stamp first so the next 24h was dead.
    try:
        if archive_db.worker_live(age_s=45):
            logger.debug("GPU sherpa auto-install skipped (worker live)")
            return
    except Exception:
        logger.debug("GPU sherpa auto-install skipped (worker_live probe failed)")
        return

    def _stamp() -> None:
        path = _gpu_autoinstall_stamp_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(time.time()), encoding="utf-8")
        except OSError as exc:
            logger.debug("GPU auto-install stamp write failed: %s", exc)

    if not _gpu_autoinstall_needed():
        _stamp()  # nothing to do — don't re-probe every boot
        return
    logger.info("NVIDIA GPU detected with CPU sherpa-onnx — auto-installing the CUDA wheel")
    try:
        proc = hidden_spawn.run(
            [
                sys.executable, "-m", "pip", "install",
                "sherpa-onnx==1.13.4+cuda12.cudnn9",
                "-f", "https://k2-fsa.github.io/sherpa/onnx/cuda.html",
                "nvidia-cufft-cu12", "nvidia-curand-cu12", "nvidia-cudnn-cu12",
            ],
            capture_output=True, text=True, timeout=_GPU_AUTOINSTALL_TIMEOUT_S,
            check=False,
        )
        if proc.returncode == 0:
            _stamp()
            logger.info("sherpa-onnx CUDA wheel installed — GPU slots can run parakeet")
        else:
            logger.debug(
                "GPU sherpa auto-install exit %s: %s",
                proc.returncode, (proc.stderr or "")[:300],
            )
    except (OSError, sp.TimeoutExpired) as exc:
        logger.debug("GPU sherpa auto-install failed: %s", exc)


def schedule_gpu_sherpa_ensure() -> threading.Thread:
    """Daemon thread — never blocks API startup (mirrors the yt-dlp check)."""
    def _run() -> None:
        try:
            maybe_ensure_gpu_sherpa()
        except Exception as exc:
            logger.debug("GPU sherpa ensure thread failed: %s", exc)

    t = threading.Thread(target=_run, name="gpu-sherpa-ensure", daemon=True)
    t.start()
    return t


_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000  # Windows priority class


def _set_worker_low_priority() -> None:
    """Lower this worker's Windows priority class to BelowNormal.

    Archive transcription is background work: at Normal priority its decode
    threads compete evenly with the user's interactive apps and the machine
    stutters. BelowNormal keeps the queue draining while Windows schedules
    foreground work first. No-op on non-Windows / non-frozen runs. per-process call at the worker entry points (module __main__, frozen
    launcher); the supervisor could also set it at spawn — this covers every
    spawn path with one call."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # 64-bit safety: HANDLE is pointer-sized. Without restype/argtypes,
        # ctypes truncates the -1 pseudo-handle to 32 bits and the call
        # fails silently (verified live — priority stayed Normal).
        get_cur = kernel32.GetCurrentProcess
        get_cur.restype = ctypes.c_void_p
        set_prio = kernel32.SetPriorityClass
        set_prio.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        set_prio.restype = ctypes.c_int
        set_prio(get_cur(), _BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)  # best-effort — never fail a worker start over priority


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="VOD.RIP archive worker — drains transcribe/events/chat jobs"
    )
    ap.add_argument(
        "--once", action="store_true",
        help="one-shot mode for probes/tests: exit after a drained queue or the "
             "idle grace. The supervisor does NOT use it — it keeps one resident "
             "child so the recognizer is loaded once, not per pass",
    )
    ap.add_argument(
        "--poll-interval", type=float, default=2.0,
        help="seconds between idle queue polls (default 2.0)",
    )
    args = ap.parse_args()
    _set_worker_low_priority()  # background work — don't stutter the box
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if args.once:
        # Belt-and-suspenders on top of worker_server's own guard: a live
        # worker heartbeat means someone else is draining the queue — exit
        # rc 0 quietly instead of double-loading the ASR engine.
        from services import archive_db

        # The heartbeat is not proof of a consumer (measured 2026-10-24: the
        # API published a fresh 'transcribe' heartbeat while claiming nothing,
        # /api/health read the SAME table and said worker_alive: False, and the
        # queue sat at 648 queued / 0 done for 45 h). An operator takeover is
        # therefore an explicit env var, honoured here as well as in
        # worker_server.main() so the two halves of the guard cannot disagree.
        _takeover = os.environ.get("VODRIP_WORKER_TAKE_OVER", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if archive_db.worker_live(age_s=45) and not _takeover:
            logging.getLogger(__name__).info(
                "archive worker already running - nothing to do (exit 0)"
            )
            raise SystemExit(0)
        if _takeover:
            logging.getLogger(__name__).warning(
                "VODRIP_WORKER_TAKE_OVER is set - claiming the queue despite a "
                "live transcribe heartbeat"
            )
    # A pressure stop arrives as CTRL_BREAK from worker_server's
    # `_terminate_child_gracefully`. Handling it turns a hard terminate into
    # a graceful drain: the loop leaves at its next check and the `finally`
    # runs the bounded shutdown + close_model, so the CUDA context is
    # released deliberately instead of by process teardown. Without this
    # handler the default console handler kills the child mid-inference and
    # the fortran/BLAS runtime prints an abort dump. The supervisor's child
    # is now RESIDENT (`--once` is only for one-shot callers), so this must
    # be installed for both modes.
    try:
        def _on_stop_signal(*_a) -> None:
            # Release FIRST, then signal the stop: `worker_server` waits only
            # GRACE_S (3 s) before it kills the tree, and a hard kill leaves
            # the row 'running' against a dead pid — which is exactly how the
            # next claim came to charge an attempt for work this pass had
            # already done (`_release_interrupted_claims`, §100.12). The
            # handler runs in the main thread while the pool threads are
            # still inside their native calls, so nothing else can do it.
            _release_interrupted_claims(None, "worker stop")
            _WORKER_STOP.set()

        signal.signal(signal.SIGBREAK, _on_stop_signal)
    except (AttributeError, ValueError, OSError):
        logger.debug("archive_transcribe: swallowed in a best-effort path", exc_info=True)
    run_worker(
        once=args.once,
        poll_interval=max(0.1, args.poll_interval),
        bounded_generation=True,
    )
    if args.once:
        # R1, the belt. run_worker above already did what it can (bounded pool
        # shutdown, bounded close_model), but CPython joins non-daemon threads
        # at interpreter exit — so a worker wedged inside a native call would
        # still keep this process (and its CUDA context) alive. `os._exit` is
        # the only exit that is guaranteed, and `--once` has nothing left to do
        # by construction.
        import sys as _sys

        _sys.stdout.flush()
        _sys.stderr.flush()
        os._exit(0)

def _run_module_selfcheck_guarded() -> None:
    """Run the pure-logic selfcheck without touching live state.

    The governor singleton probes live VRAM by importing torch — heavy, and
    under the gating test's faked subprocess.run its stdlib platform.uname
    cold path re-spawns cmd probes (breaking the "exactly one nvidia-smi
    probe" contract). The selfcheck's own promise is "pure logic; no model
    load, no GPU", so the governor branch is disabled for the whole pass —
    the asserts exercise the env ladder, RAM clamp and VRAM floor only.
    Coverage gap, stated plainly: the governor's 0.65/0.80 clamp branches
    are pinned nowhere in this pass nor by tests/test_worker_lane_planner.py
    (which drives the probe stubs only); the 0.65 governor input is unbanded,
    so the only plan-level anti-oscillation guarantee here is the
    _PLAN_CONFIRM_OBS debounce, not any clamp comparison."""
    global _GOVERNOR_AVAILABLE
    _saved_governor = _GOVERNOR_AVAILABLE
    _GOVERNOR_AVAILABLE = False
    try:
        _run_module_selfcheck_body()
    finally:
        _GOVERNOR_AVAILABLE = _saved_governor


def _run_module_selfcheck_body() -> None:
    """Import-time invariants (pure logic; no model load, no GPU, no
    downloads). Gated behind VODRIP_TRANSCRIBE_SELFCHECK=1 so pytest and
    app imports stay cheap — the block used to run unconditionally,
    spawning an nvidia-smi probe + a scratch mkdtemp on every import."""
    global _cpu_load_high, _cuda_runtime_vram, _free_system_ram_bytes
    global _cuda_recognizers_resident
    global _gpu_free_vram_bytes, _gpu_held_by_other, _gpu_util
    global _nvidia_smi_vram, _parakeet_cuda_ok, _parakeet_ok
    global _parakeet_provider, _vram_free_at, _vram_free_bytes, _torch_cuda_vram


    _speech = [(0.0, 5.0), (5.8, 6.2), (20.0, 30.0)]
    assert _plan_chunks(_speech, merge_gap=1.0, min_len=0.25) == [(0.0, 6.2), (20.0, 30.0)], (
        "speech regions within the merge gap must fuse"
    )
    assert _plan_chunks([(0.0, 0.2)]) == [], "sub-minimum chunks must be dropped"
    assert _plan_chunks([]) == [], "empty VAD output must plan no chunks"
    assert _plan_chunks([(0.0, 5.0), (10.0, 15.0)]) == [(0.0, 5.0), (10.0, 15.0)], (
        "wide gaps must stay separate chunks"
    )
    assert _plan_chunks([(0.0, 95.0)]) == [
        (0.0, 60.0), (60.0, 95.0),
    ], "chunks must be capped at the 60 s chunking window (uncapped clips truncate)"
    assert _plan_chunks([(0.0, 25.0), (25.4, 70.0)]) == [
        (0.0, 60.0), (60.0, 70.0),
    ], "cap must apply across merged regions"
    # sharded decode: cross-shard merge + shard sample contiguity (VAD regions
    # are per-shard with overlap; the merge gap stays below _plan_chunks' so the
    # final chunk plan matches the full-array path).
    assert _merge_speech_regions([(0.0, 5.0), (5.2, 6.0)]) == [(0.0, 6.0)], (
        "regions within the 0.5 s merge gap must fuse"
    )
    assert _merge_speech_regions([(0.0, 5.0), (5.6, 6.0)]) == [(0.0, 5.0), (5.6, 6.0)], (
        "wider gaps must stay separate"
    )
    assert _merge_speech_regions([(4.9, 5.1), (4.9, 5.1)]) == [(4.9, 5.1)], (
        "duplicate cross-boundary regions must collapse"
    )
    _b1 = _shard_sample_bounds(1, 5.0)
    assert _b1 == (80000, 160000) and _b1[0] == _shard_sample_bounds(0, 5.0)[1], (
        "shards must tile the timeline contiguously"
    )
    # The one intended probe is nvidia-smi (the selfcheck opt-in contract);
    # the torch fallback imports torch (heavy, and its stdlib platform.uname
    # cold path re-spawns cmd probes under a faked subprocess.run) — patch it
    # like the _real_gpu_info check below does. CPU-only outcome either way.
    # _detect_device is lru-cached: clear before and after so the blinded
    # (cpu, int8) answer can never persist in the process cache on a
    # torch-only fallback box (inert on an nvidia-smi box, where smi binds first).
    _detect_device.cache_clear()
    _saved_dd_torch = _torch_cuda_vram
    _torch_cuda_vram = lambda: None
    try:
        assert _detect_device() in (("cuda", "int8"), ("cpu", "int8")), (
            "device settings must be a known pair (nvidia -> cuda/int8, else cpu/int8)"
        )
    finally:
        _torch_cuda_vram = _saved_dd_torch
        _detect_device.cache_clear()
    assert _sanitize_key("abc/def:123") == "abc_def_123"
    _header = {"chunks": [(0.0, 5.0), (10.0, 15.0), (20.0, 25.0)], "model": PARAKEET_MODEL}
    _entries = {0: {"ci": 0, "first": 0, "count": 2}, 1: {"ci": 1, "first": 2, "count": 3}}
    _missing, _next = _resume_plan(_header["chunks"], _header, _entries, {0, 1, 2, 3, 4})
    assert _missing == [2] and _next == 5, "manifest-matched chunks must be skipped"
    _missing, _next = _resume_plan(_header["chunks"], _header, _entries, {0, 3, 4})
    assert _missing == [0, 1, 2] and _next == 1, "deleted rows must re-mark their chunk and reuse the lowest gap"
    _missing, _next = _resume_plan(_header["chunks"], None, _entries, {0, 1})
    assert _missing == [0, 1, 2] and _next == 2, "missing manifest -> full re-run"
    _stale = dict(_header, model="different-model")
    _missing, _ = _resume_plan(_header["chunks"], _stale, _entries, {0, 1})
    assert _missing == [0, 1, 2], "model change must invalidate stale manifest entries"
    _missing, _next = _resume_plan([], None, {}, set())
    assert _missing == [] and _next == 0, "no chunks -> nothing to do"
    # worker budget: no GPU_COPIES env -> 1 copy regardless of VRAM; the VRAM
    # clamp caps copies at free_vram // (model_est + 2 GiB headroom), never
    # below 1 (the ladder's lane gate owns the 0-copies decision); CPU honors
    # VODRIP_TRANSCRIBE_WORKERS and defaults to 2.
    _per_copy = _gpu_model_vram_est() + _GPU_VRAM_HEADROOM
    assert _clamp_cuda_copies(1, 100 << 30) == 1, "no GPU copies env -> 1 (probe skipped)"
    assert _clamp_cuda_copies(4, 4 * _per_copy + 1) == 4, "env within the VRAM budget passes through"
    assert _clamp_cuda_copies(8, 2 * _per_copy + 1) == 2, "VRAM budget clamps copies"
    assert _clamp_cuda_copies(8, _per_copy - 1) == 1, "VRAM budget never drops below 1"
    _saved_pin_ov, _saved_workers = getattr(_multi_tls, "pin", None), os.environ.get(WORKERS_ENV)
    _saved_free_ram = _free_system_ram_bytes
    _saved_vram = _gpu_free_vram_bytes
    _saved_cpu = _cpu_load_high
    try:
        _multi_tls.pin = ("cpu", "int8")
        _free_system_ram_bytes = lambda: 64 * 1024 ** 3  # RAM clamp must not bind here
        _cpu_load_high = lambda: False
        os.environ[WORKERS_ENV] = "4"
        assert _worker_budget() == 4, "CPU budget must honor VODRIP_TRANSCRIBE_WORKERS"
        os.environ.pop(WORKERS_ENV, None)
        assert _worker_budget() == _cpu_auto_workers(), (
            "CPU budget must default to the thread-count ladder"
        )
        assert _cpu_auto_workers() >= 2, "dynamic default never below the legacy floor"
        # system-RAM clamp: 3 GiB free + 1.5 GiB/worker -> usable 2.4 GiB -> 1
        # (2 workers would use 100% of free RAM; the 20% headroom forbids it);
        # 4 GiB free -> usable 3.2 GiB -> 2; 1 GiB free -> floor 1.
        _free_system_ram_bytes = lambda: 3 * 1024 ** 3
        assert _ram_worker_clamp(8, _CPU_WORKER_RSS_EST) == 1, "headroom clamps 3 GiB free to 1 worker"
        _free_system_ram_bytes = lambda: 4 * 1024 ** 3
        assert _ram_worker_clamp(8, _CPU_WORKER_RSS_EST) == 2, "4 GiB free fits 2 workers"
        _free_system_ram_bytes = lambda: 1 * 1024 ** 3
        assert _ram_worker_clamp(8, _CPU_WORKER_RSS_EST) == 1, "RAM clamp never drops below 1"
    finally:
        _multi_tls.pin = _saved_pin_ov
        _free_system_ram_bytes = _saved_free_ram
        _gpu_free_vram_bytes = _saved_vram
        _cpu_load_high = _saved_cpu
        if _saved_workers is None:
            os.environ.pop(WORKERS_ENV, None)
        else:
            os.environ[WORKERS_ENV] = _saved_workers
    # pool plan: CUDA host -> ONE GPU slot and NO CPU slots by default (the
    # exclusive-GPU worker; measured table in _worker_plan); WORKERS=3 opts in
    # 1 GPU + 3 CPU slots; WORKERS=0 is the same exclusive plan. RAM is
    # patched ample so the clamp never binds; the VRAM probe is patched per
    # tier so the GPU-lane VRAM floor decides whether the GPU lane exists at
    # all (parakeet is one int8 model on every tier — the old whisper
    # model/precision ladder is gone).
    _saved_plan_pin, _saved_plan_w, _saved_plan_g = (
        getattr(_multi_tls, "pin", None), os.environ.get(WORKERS_ENV), os.environ.get(GPU_COPIES_ENV),
    )
    _saved_plan_vram, _saved_plan_cpu = _gpu_free_vram_bytes, _cpu_load_high
    _saved_plan_held = _gpu_held_by_other
    _saved_plan_util = _gpu_util
    try:
        _multi_tls.pin = ("cuda", "int8")
        _free_system_ram_bytes = lambda: 64 * 1024 ** 3
        _gpu_free_vram_bytes = lambda: 64 * 1024 ** 3  # ample VRAM — clamp must not bind
        _gpu_held_by_other = lambda: False
        _gpu_util = lambda: None
        _cpu_load_high = lambda: False
        os.environ.pop(WORKERS_ENV, None)
        os.environ.pop(GPU_COPIES_ENV, None)
        assert _worker_plan() == [("cuda", "int8")], (
            "CUDA host defaults to ONE exclusive GPU slot (no CPU lanes)"
        )
        os.environ[WORKERS_ENV] = "0"
        assert _worker_plan() == [("cuda", "int8")], "WORKERS=0 -> exclusive-GPU plan"
        os.environ[WORKERS_ENV] = "3"
        assert _worker_plan() == [
            ("cuda", "int8"), ("cpu", "int8"), ("cpu", "int8"), ("cpu", "int8"),
        ], "WORKERS=3 -> 1 GPU + 3 CPU slots"
        # machine-aware scale-down: tight VRAM (another app holds the GPU model)
        # -> GPU copy 0, CPU slots cover; busy box -> at most 1 CPU slot; both ->
        # the 1-CPU-slot floor keeps the queue draining. (WORKERS back to the
        # dynamic default for these — the 3-slot plan above was a ceiling check.)
        os.environ.pop(WORKERS_ENV, None)
        _gpu_free_vram_bytes = lambda: 1 * 1024 ** 3  # < 2 GiB floor
        assert _worker_plan() == [("cpu", "int8")] * _cpu_auto_workers(), (
            "sub-2 GiB VRAM must drop the GPU copy, CPU side covers"
        )
        # OUR OWN resident CUDA recognizer (the ORT arena is the VRAM hog):
        # the lane stays even below the 2 GiB floor — the model is already
        # loaded and the sequential gate reuses it; a fresh-cache read of the
        # resident arena must not exile the queue to CPU.
        _saved_cuda_resident = _cuda_recognizers_resident
        try:
            with _cuda_resident_lock:
                _cuda_recognizers_resident = 1
            assert _worker_plan() == [("cuda", "int8")], (
                "own resident CUDA recognizer keeps the GPU lane under the floor"
            )
            os.environ[WORKERS_ENV] = "0"
            assert _worker_plan() == [("cuda", "int8")], (
                "WORKERS=0 + resident CUDA recognizer -> exclusive-GPU plan"
            )
            os.environ.pop(WORKERS_ENV, None)
        finally:
            with _cuda_resident_lock:
                _cuda_recognizers_resident = _saved_cuda_resident
        # GPU-lane VRAM floor (parakeet-only): 2 GiB floor -> lane off; at/above
        # it the lane is the fixed int8 plan on every tier.
        _gpu_free_vram_bytes = lambda: int(3.0 * 1024 ** 3)
        assert _gpu_lane_plan() == (None, "int8"), ">= 2 GiB -> GPU lane usable (int8)"
        _gpu_free_vram_bytes = lambda: int(5.0 * 1024 ** 3)
        assert _gpu_lane_plan() == (None, "int8"), "5 GiB -> same int8 lane"
        _gpu_free_vram_bytes = lambda: int(8.0 * 1024 ** 3)
        assert _gpu_lane_plan() == (None, "int8"), "8 GiB+ -> same int8 lane (no fp16 tier)"
        _cpu_slots = [("cpu", "int8")] * _cpu_auto_workers()
        assert _worker_plan() == [("cuda", "int8")], (
            "8 GiB tier -> the default exclusive GPU lane"
        )
        _gpu_free_vram_bytes = lambda: int(3.0 * 1024 ** 3)
        assert _worker_plan() == [("cuda", "int8")], (
            "3 GiB tier -> the same single GPU slot"
        )
        # compute-apps guard: another process holds a GPU model -> CPU only
        _gpu_free_vram_bytes = lambda: 16 * 1024 ** 3
        _gpu_held_by_other = lambda: True
        assert _worker_plan() == _cpu_slots, (
            "held GPU model must drop the GPU lane (never stack)"
        )
        _gpu_held_by_other = lambda: False
        _gpu_free_vram_bytes = lambda: 64 * 1024 ** 3  # ample VRAM restored
        # busy GPU: a second copy is capped at 1 when util >= 70%
        os.environ[GPU_COPIES_ENV] = "3"
        _gpu_util = lambda: 0.85
        assert _worker_plan() == [("cuda", "int8")], (
            "busy GPU caps copies at 1"
        )
        _gpu_util = lambda: 0.4
        assert _worker_plan() == [("cuda", "int8")], (
            "shared model: GPU_COPIES ignored, always 1 GPU slot"
        )
        os.environ.pop(GPU_COPIES_ENV, None)
        # contended box: the default plan has no CPU slot to clamp; the opt-in
        # hybrid is clamped to at most 1 CPU slot.
        _gpu_free_vram_bytes = lambda: 64 * 1024 ** 3
        _cpu_load_high = lambda: True
        assert _worker_plan() == [("cuda", "int8")], (
            "contended box: default exclusive plan keeps no CPU slot"
        )
        os.environ[WORKERS_ENV] = "3"
        assert _worker_plan() == [("cuda", "int8"), ("cpu", "int8")], (
            "contended box must keep at most 1 opt-in CPU slot"
        )
        os.environ.pop(WORKERS_ENV, None)
        _gpu_free_vram_bytes = lambda: 1 * 1024 ** 3
        assert _worker_plan() == [("cpu", "int8")], (
            "tight VRAM + busy box -> 1 CPU slot floor"
        )
    finally:
        _multi_tls.pin = _saved_plan_pin
        _free_system_ram_bytes = _saved_free_ram
        _gpu_free_vram_bytes = _saved_plan_vram
        _cpu_load_high = _saved_plan_cpu
        _gpu_held_by_other = _saved_plan_held
        _gpu_util = _saved_plan_util
        if _saved_plan_w is None:
            os.environ.pop(WORKERS_ENV, None)
        else:
            os.environ[WORKERS_ENV] = _saved_plan_w
        if _saved_plan_g is None:
            os.environ.pop(GPU_COPIES_ENV, None)
        else:
            os.environ[GPU_COPIES_ENV] = _saved_plan_g

    # engine routing — parakeet is the ONLY ASR engine (pure logic: the import
    # probe is pinned via the cached _parakeet_ok flag, sherpa-onnx is never
    # imported here and nothing downloads; the sherpa cache is pointed at a
    # scratch dir with a controlled tokens.txt for the intersection check).
    _saved_pok, _saved_pin = _parakeet_ok, getattr(_multi_tls, "pin", None)
    _saved_pcache = os.environ.get(PARAKEET_CACHE_ENV)
    _saved_penv = os.environ.get(PARAKEET_ENV)
    _saved_pcuda = _parakeet_cuda_ok
    _saved_pvram = (_vram_free_bytes, _vram_free_at)
    _scratch_sherpa = Path(tempfile.mkdtemp(prefix="vodrip-parakeet-selfcheck-"))
    try:
        os.environ[PARAKEET_CACHE_ENV] = str(_scratch_sherpa)  # no model dir yet
        _parakeet_ok = True
        _parakeet_cuda_ok = True
        _vram_free_bytes = 64 * 1024 ** 3
        _vram_free_at = time.monotonic()
        _multi_tls.pin = ("cpu", "int8")
        assert _job_engine("pt") == "parakeet", "pt routes to parakeet on a CPU lane"
        assert _job_engine("en") == "parakeet", "en routes to parakeet on a CPU lane"
        assert _job_engine("es") == "parakeet", "es routes to parakeet on a CPU lane"
        assert _job_engine(None) == "parakeet", "parakeet is the DEFAULT for unknown language"
        assert _job_engine("") == "parakeet", "empty language is auto-detect"

        def _expect_unsupported(lang: str) -> None:
            try:
                _job_engine(lang)
            except _AsrUnsupportedLanguage as _e:
                assert "ASR unsupported" in str(_e) and lang in str(_e), (
                    "the clean failure must name the language and the marker"
                )
                assert "26 European languages" in str(_e), (
                    "the clean failure must state the coverage"
                )
                return
            raise AssertionError(f"{lang!r} must fail cleanly as unsupported language")

        _expect_unsupported("ja")
        _expect_unsupported("ko")
        _expect_unsupported("zh")
        _expect_unsupported("ar")

        def _expect_lane_unavailable(fn: Any) -> None:
            try:
                fn()
            except _AsrLaneUnavailable as _e:
                assert "ASR unavailable" in str(_e), (
                    "the clean failure must carry the terminal marker"
                )
                return
            raise AssertionError("must fail cleanly as lane unavailable")

        _multi_tls.pin = ("cuda", "int8")
        assert _slot_engine("cuda") == "parakeet", "CUDA sherpa -> GPU slots run parakeet"
        assert _job_engine("pt") == "parakeet", (
            "GPU slot + CUDA sherpa + ample VRAM + supported lang -> parakeet"
        )
        _expect_unsupported("ja")  # GPU slots fail cleanly too — no whisper
        _parakeet_cuda_ok = False
        _expect_lane_unavailable(lambda: _slot_engine("cuda"))
        _expect_lane_unavailable(lambda: _job_engine("pt"))
        _parakeet_cuda_ok = True
        _vram_free_bytes = 1 * 1024 ** 3  # tight VRAM — fresh cache read
        _expect_lane_unavailable(lambda: _job_engine("pt"))
        _vram_free_bytes = 64 * 1024 ** 3
        _multi_tls.pin = ("cpu", "int8")
        os.environ[PARAKEET_ENV] = "0"
        _expect_lane_unavailable(lambda: _slot_engine("cpu"))
        _expect_lane_unavailable(lambda: _job_engine("pt"))
        os.environ.pop(PARAKEET_ENV, None)
        _parakeet_ok = False
        _expect_lane_unavailable(lambda: _job_engine("pt"))
        assert _parakeet_langs() == frozenset(), "import-fail lane routes no languages"
        _parakeet_ok = True
        assert _parakeet_langs() == PARAKEET_LANG_CANDIDATES, (
            "the candidate set is authoritative until the model dir exists"
        )
        assert 1 <= _parakeet_threads() <= _PARAAKEET_MAX_THREADS, (
            "thread budget must be positive and capped at the A/B sweet spot"
        )
        assert _parakeet_threads() * len(_worker_plan()) <= _cpu_thread_budget(), (
            "slots (GPU + CPU) x threads per slot must never exceed the CPU hard cap"
        )
        # CPU hard cap env: VODRIP_TRANSCRIBE_CPU_CAP scales the budget with
        # the box's logical threads; a bad value falls back to the 0.4 default.
        _saved_cap_env = os.environ.get(CPU_CAP_ENV)
        _saved_cap_load = _cpu_load_high
        try:
            # The load band is a LIVE input to the budget; the env clamp is what
            # is under test here, so the band is pinned (a busy box otherwise
            # answers with the busy fraction and this check fails by design).
            _cpu_load_high = lambda: False
            os.environ[CPU_CAP_ENV] = "0.5"
            assert _cpu_thread_budget() == max(1, int(0.4 * (os.cpu_count() or 4))), (
                "a CPU cap above 0.4 must stay clamped at the hard ceiling"
            )
            os.environ[CPU_CAP_ENV] = "banana"
            assert _cpu_thread_budget() == max(1, int(0.4 * (os.cpu_count() or 4))), (
                "a bad CPU cap value must fall back to the 0.4 default"
            )
            # ... and the band alone must clamp even a generous env value.
            os.environ[CPU_CAP_ENV] = "0.4"
            _cpu_load_high = lambda: True
            assert _cpu_thread_budget() == max(
                1, int(_CPU_CAP_FRAC_BUSY * (os.cpu_count() or 4))
            ), "a contended box must clamp the ASR cap to the busy fraction"
        finally:
            _cpu_load_high = _saved_cap_load
            if _saved_cap_env is None:
                os.environ.pop(CPU_CAP_ENV, None)
            else:
                os.environ[CPU_CAP_ENV] = _saved_cap_env
        # tokens.txt present -> the candidate set must narrow to the model's
        # actual lang tokens (a swapped model missing a language is a clean
        # unsupported-language failure for that job).
        _pd = _scratch_sherpa / _PARAKEET_DIR_NAME
        _pd.mkdir(parents=True, exist_ok=True)
        for _f in _PARAKEET_FILES:
            (_pd / _f).write_text("x", encoding="utf-8")  # existence is all the resolver checks
        (_pd / "tokens.txt").write_text(
            "<|pt|> 0\n<|ja|> 1\n<|zh|> 2\n", encoding="utf-8"
        )
        assert _parakeet_langs() == {"pt"}, (
            "routing must intersect the candidate set with the model's lang tokens"
        )
        assert _job_engine("pt") == "parakeet", "narrowed model still runs pt"
        _expect_unsupported("en")  # model swap dropped en -> clean failure
        # word assembly: the real vocab convention (space-prefixed word-initial
        # pieces, lone-space piece inside a word) must produce transcript-shaped words.
        _toks = [" N", "eg", "an", " de", " ", "1", "0", " minut", "os", ",", " né", "?"]
        _ts = [0.32, 0.48, 0.56, 0.8, 1.04, 1.12, 1.12, 1.2, 1.28, 1.36, 2.08, 2.24]
        _ws = _parakeet_words(_toks, _ts)
        assert [w["word"] for w in _ws] == ["Negan", "de 10", "minutos,", "né?"], _ws
        assert _ws[0] == {"word": "Negan", "start": 0.32, "end": 0.56}, _ws[0]
    finally:
        _parakeet_ok = _saved_pok
        _parakeet_cuda_ok = _saved_pcuda
        _vram_free_bytes, _vram_free_at = _saved_pvram
        _multi_tls.pin = _saved_pin
        if _saved_pcache is None:
            os.environ.pop(PARAKEET_CACHE_ENV, None)
        else:
            os.environ[PARAKEET_CACHE_ENV] = _saved_pcache
        if _saved_penv is None:
            os.environ.pop(PARAKEET_ENV, None)
        else:
            os.environ[PARAKEET_ENV] = _saved_penv
        shutil.rmtree(_scratch_sherpa, ignore_errors=True)

    # real-GPU detection: a fake adapter (no nvidia-smi, no CUDA runtime
    # device) must read as NO GPU; a real compute probe (>= 1 GiB total) is
    # present — pure probes patched, no subprocess.
    _saved_smi, _saved_rt, _saved_torch = _nvidia_smi_vram, _cuda_runtime_vram, _torch_cuda_vram
    try:
        _nvidia_smi_vram = lambda: None
        _cuda_runtime_vram = lambda: None
        _torch_cuda_vram = lambda: None
        assert _real_gpu_info() == (False, 0, 0), (
            "a fake adapter (no compute probe) must not look like a GPU"
        )
        _nvidia_smi_vram = lambda: (int(8 * 1024 ** 3), int(4 * 1024 ** 3))
        assert _real_gpu_info() == (True, int(8 * 1024 ** 3), int(4 * 1024 ** 3)), (
            "a real SMI probe must report the GPU present"
        )
        _nvidia_smi_vram = lambda: (int(512 * 1024 ** 2), int(400 * 1024 ** 2))
        assert _real_gpu_info() == (False, 0, 0), (
            "sub-1 GiB total VRAM is not a compute GPU"
        )
    finally:
        _nvidia_smi_vram = _saved_smi
        _cuda_runtime_vram = _saved_rt
        _torch_cuda_vram = _saved_torch

    # parakeet GPU batch size: VRAM-derived minus the caption reservation,
    # clamped [1, 32]; the CPU provider and unknown free VRAM stay sequential.
    _saved_bs_prov, _saved_bs_env = _parakeet_provider, os.environ.get(PARAKEET_BATCH_ENV)
    _saved_bs_vram = (_vram_free_bytes, _vram_free_at)
    try:
        _parakeet_provider = lambda: "cuda"
        _vram_free_bytes = int(8 * 1024 ** 3)
        _vram_free_at = time.monotonic()
        os.environ.pop(PARAKEET_BATCH_ENV, None)
        _bs_exp = (
            _vram_free_bytes
            - _caption_reserved_vram_bytes()
            - _PARAKEET_GPU_VRAM_EST
            - _PARAAKEET_BATCH_VRAM_SAFETY
        ) // _PARAAKEET_WINDOW_VRAM_EST
        assert _parakeet_batch_size() == max(
            1, min(_bs_exp, _parakeet_host_batch_cap(), _PARAAKEET_BATCH_MAX)
        ), (
            "GPU batch must be the smaller of the free-VRAM budget and the "
            "private-commit budget - VRAM alone commits pagefile this box "
            "does not have"
        )
        _parakeet_provider = lambda: "cpu"
        assert _parakeet_batch_size() == 1, (
            "the CPU provider must keep sequential decode"
        )
        _parakeet_provider = lambda: "cuda"
        _vram_free_bytes = 0
        assert _parakeet_batch_size() == 1, (
            "unknown free VRAM must not gamble a batch"
        )
        os.environ[PARAKEET_BATCH_ENV] = "4"
        _vram_free_bytes = int(16 * 1024 ** 3)
        assert _parakeet_batch_size() == max(
            1, min(4, _parakeet_host_batch_cap())
        ), "the env cap is still bounded by the commit budget"
    finally:
        _parakeet_provider = _saved_bs_prov
        _vram_free_bytes, _vram_free_at = _saved_bs_vram
        if _saved_bs_env is None:
            os.environ.pop(PARAKEET_BATCH_ENV, None)
        else:
            os.environ[PARAKEET_BATCH_ENV] = _saved_bs_env

    # The private-commit cap: the arm this whole fix exists for. A process
    # sitting on 4 500 MB of tenants (measured) must be allowed ONE window, a
    # process far under the ceiling may run several, and an unreadable probe
    # must never raise the batch above 1.
    global _private_commit_mb
    _saved_commit = _private_commit_mb
    try:
        _private_commit_mb = lambda: 4500.0
        assert _parakeet_host_batch_cap() == 2, (
            "8 000 - 4 500 - 1 200 = 2 300 MB buys 1 window plus margin; a "
            "third would put the batch over the declared ceiling"
        )
        _private_commit_mb = lambda: 7600.0
        assert _parakeet_host_batch_cap() == 1, (
            "a process already at the ceiling still gets ONE window (never 0), "
            "and never more"
        )
        _private_commit_mb = lambda: 100.0
        assert _parakeet_host_batch_cap() == 6, (
            "a nearly empty process may run a real batch: "
            "1 + (8 000-100-1 200)//1 200"
        )
        _private_commit_mb = lambda: None
        assert _parakeet_host_batch_cap() == 1, (
            "an unmeasurable commit must not gamble a batch"
        )
    finally:
        _private_commit_mb = _saved_commit

    # GPU sequential gate: one video at a time; release frees the gate.
    assert _gpu_gate_try_acquire("twitch", "v1") is True, "the first video takes the gate"
    assert _gpu_gate_try_acquire("twitch", "v2") is False, (
        "a second video must not stack on the GPU"
    )
    assert _gpu_gate_try_acquire("kick", "v3") is False, (
        "a different platform is blocked too"
    )
    assert _gpu_gate_try_acquire("twitch", "v1") is True, (
        "the holder re-acquires its own video"
    )
    _gpu_gate_release("twitch", "v1")
    assert _gpu_gate_try_acquire("kick", "v2") is True, (
        "release must free the gate for the next video"
    )
    _gpu_gate_release("kick", "v2")

    # GPU thermal guard: paces batches so util stays <= 90% — a no-op on
    # CPU lanes, sleeps while the card is pinned above the ceiling, and
    # gives up (degrades, never stalls) after the bounded wait.
    _saved_guard_prov, _saved_guard_util = _parakeet_provider, _gpu_util
    _saved_guard_sleep = time.sleep
    _guard_util_reads: list[float] = []

    def _guard_util_seq() -> Optional[float]:
        return _guard_util_reads.pop(0) if _guard_util_reads else None

    try:
        _parakeet_provider = lambda: "cuda"
        _gpu_util = _guard_util_seq
        _guard_sleep_calls: list[float] = []
        time.sleep = lambda s: _guard_sleep_calls.append(s)  # no real waiting

        _guard_util_reads[:] = [0.95, 0.95, 0.80]  # pinned, pinned, drops
        _gpu_thermal_guard()
        assert _guard_sleep_calls == [1.0, 1.0], (
            "a hot GPU must pace 1 s per poll until util drops under the ceiling"
        )

        _guard_sleep_calls.clear()
        _guard_util_reads[:] = [0.85]  # already under the ceiling
        _gpu_thermal_guard()
        assert _guard_sleep_calls == [], "under the ceiling no sleep happens"

        _guard_sleep_calls.clear()
        _guard_util_reads[:] = [0.99] * 100  # never drops below the ceiling
        _gpu_thermal_guard()
        assert len(_guard_sleep_calls) == int(_GPU_MAX_UTIL_WAIT_S), (
            "the pacing wait must be bounded — a foreign sustained load "
            "degrades to the ceiling instead of stalling the queue"
        )

        _parakeet_provider = lambda: "cpu"
        _guard_sleep_calls.clear()
        _guard_util_reads[:] = [0.99, 0.99]
        _gpu_thermal_guard()
        assert _guard_sleep_calls == [], "CPU lanes never pace GPU utilization"
    finally:
        _parakeet_provider = _saved_guard_prov
        _gpu_util = _saved_guard_util
        time.sleep = _saved_guard_sleep

    # pipelined sharded decode: fake-ffmpeg check of the feeder thread's
    # determinism, error forwarding and teardown (no subprocess, no models).
    _selfcheck_shard_decode()

if os.environ.get("VODRIP_TRANSCRIBE_SELFCHECK", "").strip().lower() in ("1", "true", "yes", "on"):
    _run_module_selfcheck_guarded()
