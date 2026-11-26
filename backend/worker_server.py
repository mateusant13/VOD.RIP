"""worker_server.py — supervised, detached archive worker.

One command for the VOD.RIP background worker: drains the archive_jobs
queue (transcribe/events/chat), survives app close and crashes. The app's
lifespan spawns this detached at boot when jobs are pending; a human or CI can
also run it directly.

Behavior (dev_server.py supervision pattern, no port, no HTTP):
  1. First-wins guard — a live worker heartbeat (in-process OR another
     detached worker) means the queue already has a consumer; we print and
     exit 0. Never double-loads the ASR engine.
  2. Child supervision — ONE `python -m services.archive_transcribe
     --poll-interval 2` child stays resident for this supervisor's whole
     life. The old spawn-per-pass `--once` contract re-read the weights on
     every gap (1 653.6 MB measured, runs/TC-20261109-transcribe-read.md);
     a resident child loads them once and serves every later job from its
     cache. Crashes still restart it with backoff 5s/10s/20s, bounded to 3
     consecutive failures so a broken worker stops looping instead of
     masking the error.
  3. Exit contract — child rc 0 (stopped with no open rows) exits 0 quietly;
     giving up after 3 crashes exits 1 pointing at the log.
  4. Output tee — child output goes to the console AND backend/logs/
     worker.log, so a crash traceback survives.
  5. Graceful stop — Ctrl+C sends CTRL_BREAK_EVENT so the child releases
     its rows, stops and closes its model; then hard-kills if stuck.

Stdlib only.
"""
from __future__ import annotations


import json
import locale
import logging
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from services import hidden_spawn

BACKEND_DIR = Path(__file__).resolve().parent
LOG_DIR = BACKEND_DIR / "logs"
BACKOFF_SECONDS = (5, 10, 20)
MAX_CONSECUTIVE_CRASHES = len(BACKOFF_SECONDS)
# A clean exit (rc=0) means "this pass claimed nothing", NOT "the queue is
# empty" - so when rows are still open the supervisor polls again after this
# pause instead of walking away. See _should_stop_after_clean_exit.
EMPTY_PASS_PAUSE_S = 30.0
# ...and that pause GROWS while the passes keep claiming nothing. The child
# costs a whole interpreter boot plus the ASR import (measured 2026-11-08:
# 1.7-3 s of CPU per boot, x ~120 boots/h when the pause was fixed). A pass
# that claims nothing is INFORMATION, not work: the transcribe cap, a bot
# gate, or a stale 'running' row is holding the queue, and none of those clear
# in 30 s. So back off 30 -> 60 -> 120 -> 240 -> 300 s (5 boots per 10 minutes
# at worst, versus 120/hour before) and return to the floor the moment a pass
# ADVANCES the queue (_finished_job_count). The supervisor never walks away:
# _should_stop_after_clean_exit still decides exit, so open rows keep it alive.
IDLE_BACKOFF_MAX_S = 300.0
# While ANOTHER consumer owns the queue (a fresh 'transcribe' heartbeat: the
# app's in-process worker, or a second detached supervisor) this supervisor
# must not pay a full interpreter boot to be told so. Measured 2026-11-07 on
# this box: 43 spawns/h, median gap 32 s, 3 055 spawns logged since 2026-10-13,
# every one of them a `python -m services.archive_transcribe` that imported
# the whole ASR graph and exited rc=0 "archive worker already running". The
# watcher's relief actuator named this tree the top producer of an interactive
# stutter (io 16 MB/s, disk 71 ms/op) - the boots were the pressure.
#
# The check that used to run ONCE at startup now runs before EVERY spawn, and
# the re-check backs off so a redundant supervisor costs ~4 sqlite reads per
# 20 minutes instead of 20 boots. A wedged consumer cannot hold this off: the
# heartbeat is stamped inside the worker's own loop (archive_transcribe.py:6280)
# and goes stale within 45 s when that loop stops turning.
CONSUMER_LIVE_AGE_S = 45
CONSUMER_WAIT_MAX_S = 600.0


# --- cheap queue-liveness gate (stdlib only; no settings/deps import) ------
# WHY THIS EXISTS
# Every guard in this file — and the child's own belt — ask ONE question: "has
# the 'transcribe' heartbeat landed in the last 45 s?" The answer comes from
# archive_db.worker_live(), and the trip there costs far more than the
# question. archive_db imports services.settings (pydantic); the DB path goes
# through disk_hygiene.data_dir() -> `deps` (DownloadManager + settings
# singletons) and a 5.1 MB settings.json parse.
# Measured 2026-11-09 on this box with psutil io_counters, one process, one
# stage at a time:
#   boot                 1.45 MB
#   + import worker_server   2.19 MB   (0.02 s)
#   + import archive_db      5.35 MB   (0.14 s)
#   + archive_db._db_path() 18.64 MB   <- deps + settings.json
#   + worker_live()         18.82 MB   (1.56 s CPU total)
# while the useful result is one indexed SELECT. worker.log over the previous
# 24 h: 3.50 supervisor boots/hour ended at "archive worker already running —
# nothing to do" (6.25 starts/h total), i.e. ~6.6e7 bytes/hour of reads to read
# one row; the 6 h window was 3.33/h.
#
# THE CONTRACT (and why it cannot cause a wrong decision)
# worker_live_cheap() answers True/False from stdlib sqlite3 when the DB path is
# PROVABLE without the settings graph — VODRIP_ARCHIVE_DB, VODRIP_DATA_DIR, or
# a persisted settings.data_dir, the same precedence disk_hygiene.data_dir()
# and archive_db._db_path() follow. When the path cannot be proven it returns
# None, which is never a guess: every caller falls back to
# archive_db.worker_live(), so a missing/stale/unreadable cheap answer can only
# cost the slow path it replaces, never a wrong "already running".
# tests/test_worker_sup_no_boot_storm.py pins the resolution against
# archive_db._db_path() (the env branch) and pins the byte cost of a no-op
# child pass, so drift between the two paths cannot land silently.

_DB_PATH_CHEAP_MEMO: Optional[tuple[tuple[str, str, str], Optional[Path]]] = None


def _settings_data_dir_cheap() -> Optional[str]:
    """`settings.data_dir` read with stdlib json, or None when unprovable.

    Mirrors services.settings._get_appdata_dir() (the file's location) and
    disk_hygiene.data_dir()'s precedence (env -> this setting -> auto). The
    auto branch (no setting, fastest-disk probe) is deliberately NOT
    reimplemented: it needs deps/disk_detect, so it answers None and the
    caller pays the slow path instead of guessing a disk.
    """
    app_data = os.environ.get("VODRIP_APP_DATA", "").strip()
    if app_data:
        root = Path(app_data)
    elif sys.platform == "win32":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "VOD.RIP"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support" / "VOD.RIP"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "VOD.RIP"
    try:
        with open(root / "settings.json", encoding="utf-8") as fh:
            value = json.load(fh).get("data_dir")
    except (OSError, ValueError, AttributeError):
        return None
    return (value or "").strip() or None


def queue_db_path_cheap() -> Optional[Path]:
    """The archive DB path when the environment/settings prove it, else None.

    Memoized on the three inputs that can change the answer (the same reason
    archive_db._db_path() memoizes): resolving the settings branch parses a
    5.1 MB settings.json, and one supervisor start asks twice — once for the
    startup guard, once to hand the child its VODRIP_ARCHIVE_DB.
    """
    global _DB_PATH_CHEAP_MEMO
    key = (
        os.environ.get("VODRIP_ARCHIVE_DB", "").strip(),
        os.environ.get("VODRIP_DATA_DIR", "").strip(),
        os.environ.get("VODRIP_APP_DATA", "").strip(),
    )
    if _DB_PATH_CHEAP_MEMO is not None and _DB_PATH_CHEAP_MEMO[0] == key:
        return _DB_PATH_CHEAP_MEMO[1]
    override, data_dir, _app_data = key
    if not override and not data_dir:
        data_dir = _settings_data_dir_cheap() or ""
    if override:
        path: Optional[Path] = Path(override)
    elif data_dir:
        path = Path(data_dir) / "archive.db"
    else:
        path = None
    _DB_PATH_CHEAP_MEMO = (key, path)
    return path


def worker_live_cheap(age_s: int = 30, tag: str = "transcribe") -> Optional[bool]:
    """archive_db.worker_live() from stdlib sqlite3; None = cannot prove it.

    Same predicate and same fixed-width UTC ISO comparison as
    archive_db.worker_live(): a lexicographic compare of `at` against the
    cutoff is a valid time compare because both are `_now_iso()` output.
    """
    path = queue_db_path_cheap()
    if path is None or not path.exists():
        return None
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(
            timespec="seconds"
        )
        # mode=ro: this guard reads ONE row and must never create the file,
        # take a write lock, or leave a -wal behind. A read-only open that
        # fails (missing -shm on a WAL DB) answers None -> the caller pays
        # the slow path, which is always correct.
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=15.0)
        con.execute("PRAGMA busy_timeout=15000")
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        row = con.execute(
            "SELECT 1 FROM worker_heartbeats WHERE tag = ? AND at >= ? LIMIT 1",
            (tag, cutoff),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return bool(row)


def has_pending_jobs_cheap() -> Optional[bool]:
    """`archive_db.has_pending_jobs()` from stdlib sqlite3; None = cannot prove.

    WHY (measured 2026-11-11): every backend reload respawns
    `python -m services.archive_transcribe --once`, and that child imported the
    whole ASR graph - re-reading 1 653.6 MB of model weights (torch + panns +
    parakeet) - BEFORE it looked at the queue. 44 reloads in one session is
    ~72 GB of model reads for work that often does not exist. The queue answer
    is ONE indexed row over a read-only connection, so a `--once` child with
    nothing to do now exits at ~22 MB instead of 1.65 GB.
    """
    path = queue_db_path_cheap()
    if path is None or not path.exists():
        return None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=15.0)
        con.execute("PRAGMA busy_timeout=15000")
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        row = con.execute(
            "SELECT 1 FROM archive_jobs WHERE status IN ('queued','running') LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return bool(row)


# The child's BLAS/OpenMP arena ceiling, declared as a NUMBER (the stutter DM
# contract asks for one on every process this repo starts). Two threads is the
# same value the API uses in run.py, and it is enough for a single VOD lane.
_BLAS_THREADS = "2"
_BLAS_THREAD_VARS = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


def _child_env() -> dict:
    """The child's environment, with the archive DB path made explicit.

    The child's `--once` preflight (top of services/archive_transcribe.py)
    can answer "someone else owns the queue" from stdlib sqlite3 ONLY when the
    DB path is provable without the settings graph. This supervisor already
    knows the path, so it hands it over (`VODRIP_ARCHIVE_DB` is the same
    override archive_db honours: "use exactly this file") instead of making
    every child boot re-derive it through `deps` plus a 5.1 MB settings.json
    parse. Without it the preflight does nothing and the child pays the full
    import exactly as before, so this can only make the child cheaper.
    """
    env = dict(os.environ)
    # BLAS/OpenMP arenas are sized from the CPU count at IMPORT, and reserved
    # commit is pagefile-backed: the SAME 20-core box measured the child at
    # 5.51 GB private commit against 0.03 GB resident (watcher dm-ce527bc2),
    # and a bare `import numpy` costs 0.62 GB private unpinned vs 0.05 GB
    # pinned to 2 threads. Sherpa/numpy in this child are not thread-hungry
    # (one VOD, one lane), so the arena buys nothing and only feeds the
    # pagefile the owner's interactive class waits behind.
    #
    # ASSIGNED, NOT `setdefault` (measured 2026-11-26): `setdefault` lets an
    # inherited value win, and the whole point is that whoever launched THIS
    # supervisor cannot know the child's shape. The known-answer arm on this
    # box: `py -3 -c "import numpy; print(psutil.Process().memory_info().private)"`
    # = 631.9 MiB private / 24 threads unpinned, 54.1 MiB / 6 threads with
    # these five variables set to "2".
    for _var in _BLAS_THREAD_VARS:
        env[_var] = _BLAS_THREADS
    if env.get("VODRIP_ARCHIVE_DB", "").strip():
        return env
    path = queue_db_path_cheap()
    if path is None:
        try:
            from services import archive_db

            path = archive_db._db_path()
        except Exception:  # noqa: BLE001 - a broken DB path must not block work
            logger.debug(
                "worker_server: could not resolve the DB path for the child",
                exc_info=True,
            )
            return env
    env["VODRIP_ARCHIVE_DB"] = str(path)
    return env


# Sources whose change makes a live generation obsolete. The supervisor is what
# decides the child's env and spawn contract, so a supervisor booted before a
# landed fix keeps the OLD contract for its whole life — measured 2026-11-26:
# the child of a 12 000 s-old supervisor still ran the unpinned BLAS arenas
# (21 threads, 4 992.9 MiB private commit against 93 MiB resident) hours after
# `_child_env` pinned the child to 2 threads, because nothing ever restarts a
# healthy supervisor. The code is the spec; a generation older than the spec
# must replace itself at the first job boundary instead of outliving it.
_SUPERSEDE_WATCH = (
    "worker_server.py",
    "asr_worker.py",
    "services/archive_transcribe.py",
)


def _newer_code(started_wall: float, root: Optional[Path] = None) -> Optional[str]:
    """The watched source newer than ``started_wall``, or None.

    Pure predicate: it reads mtimes and decides nothing about what to do with
    the answer, so the test can drive it against a tmp root and a fixed clock.
    """
    base = Path(root) if root is not None else BACKEND_DIR
    newest: Optional[tuple[str, float]] = None
    for rel in _SUPERSEDE_WATCH:
        try:
            mtime = (base / rel).stat().st_mtime
        except OSError:
            continue
        if mtime > started_wall and (newest is None or mtime > newest[1]):
            newest = (rel, mtime)
    return None if newest is None else newest[0]


def _supersede_self(logf, reason: str) -> None:
    """Replace this process image so the next child is spawned by current code.

    ``os.execv`` rather than "exit and let the app respawn": measured
    2026-11-26, this supervisor's own parent was already gone and the app's
    background daemon only boots a worker on a takeover tick, so an exit here
    can leave the queue with no consumer at all. execv keeps the restart inside
    this process's own contract. If the exec itself fails, the caller keeps
    supervising the old generation — never a dead queue.
    """
    logf.flush()
    _log(logf, f"generation is older than the code ({reason}) — restarting so the "
               "next child is spawned by the current contract")
    try:
        logf.close()
    except Exception:  # noqa: BLE001 - closing the log must not block the restart
        pass
    os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])



# The loop's wait, bound once so a test can drive the REAL spawn loop without
# patching the global `time` module (doing that froze the suite: pytest's own
# machinery sleeps through the same module object).
_sleep = time.sleep
_empty_pass_pause = time.sleep

from rotating_log import open_rotating  # noqa: E402  (DISK-06: 5 MB x 3 rotation)

logger = logging.getLogger(__name__)


def _log(logf, msg: str) -> None:
    """Log a line to the console and the rotating file. MUST NOT RAISE.

    _log runs on the watchdog threads, and an exception on one of those
    threads kills the thread — silently removing the very ceiling the
    watchdog exists to provide. A closed file raises ValueError, not
    OSError, so catching only OSError let a closed log kill the stall
    detector mid-release (seen in the suite as
    PytestUnhandledThreadExceptionWarning). Both are swallowed here.
    """
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001 - a dead console must not kill a watchdog
        logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    try:
        logf.write(line + "\n")
    except (OSError, ValueError):
        logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)


def _pump(stream, logf) -> None:
    """Drain the child's stdout until EOF (daemon thread per spawn)."""
    for line in iter(stream.readline, ""):
        _log(logf, line.rstrip("\r\n"))
    stream.close()


# --- this tree's own io, so a stutter DM gets an answer from our log ---------
#
# Measured 2026-11-10 (control, this box): psutil.io_counters is
# GetProcessIoCounters, and it does NOT count socket bytes — an 8 MB loopback
# socketpair transfer moved the counter by 0 ops. So an "io 62.1 MB/s at
# 14 938 ops/s" DM is FILE/device io at 4 157 B/op, i.e. page-granular: on this
# stack that is SQLite WAL frames (4 KB page), not the audio pulls' network.
# The class had no number of its own anywhere in this log — the supervisor
# logged spawns and watchdogs but never what the child cost — so a DM naming
# this tree could not be answered by this tree. Two lines per spawn fix that.
IO_CEILING_MBPS = 4.0


class ChildIoMeter(threading.Thread):
    """Sample a child tree's io counters WHILE it lives; totals at stop.

    A counter read after the child exits is worthless — psutil cannot reach a
    dead pid, and the first version of this instrument proved it: a child that
    read 96 MB reported `io 0.0 MB` because the sample was taken post-mortem.
    io_counters are cumulative per process, so the LAST reading taken before a
    pid disappears IS its lifetime total; ffmpeg grandchildren are summed the
    same way, one remembered total per pid.
    """

    SAMPLE_S = 2.0

    def __init__(self, pid: int, stop: threading.Event) -> None:
        super().__init__(daemon=True, name=f"child-io-meter-{pid}")
        self._root = pid
        # NOT `_stop`: that name is Thread._stop() and shadowing it made
        # join() raise TypeError('Event' object is not callable).
        self._stop_evt = stop
        self._seen: dict[int, float] = {}

    def _sample(self) -> None:
        try:
            import psutil  # noqa: PLC0415 - optional at runtime
        except Exception:  # noqa: BLE001
            return
        pids = [self._root]
        try:
            pids += [c.pid for c in psutil.Process(self._root).children(recursive=True)]
        except Exception:  # noqa: BLE001 - the tree may be gone mid-walk
            pass
        for pid in pids:
            try:
                i = psutil.Process(pid).io_counters()
            except Exception:  # noqa: BLE001
                continue
            # Cumulative: keep the largest reading, never a delta.
            self._seen[pid] = max(
                self._seen.get(pid, 0.0), float(i.read_bytes + i.write_bytes)
            )

    def run(self) -> None:
        while not self._stop_evt.wait(self.SAMPLE_S):
            self._sample()

    def total(self) -> float | None:
        self._sample()
        if not self._seen:
            return None
        return sum(self._seen.values())


def _tree_io_bytes() -> float | None:
    """(read+write) bytes for THIS process only; None if unmeasurable.

    Scoped to the supervisor on purpose: a child's bytes are attributed by
    `ChildIoMeter` (which samples while the child lives, because a counter read
    after exit is a dead pid), and double-counting both halves would inflate
    the number the DM is answered with.
    """
    try:
        import psutil  # noqa: PLC0415 - optional at runtime

        i = psutil.Process().io_counters()
        return float(i.read_bytes + i.write_bytes)
    except Exception:  # noqa: BLE001 - a counter never breaks the daemon
        return None


def _tree_io_of(pid: int) -> float | None:
    """Cumulative (read+write) bytes for `pid` AND its descendants.

    The stall watchdog's progress signal, and the tree matters: the transcribe
    child's longest phases run inside an ffmpeg grandchild (audio pull, shard
    decode), so a child-only reading would miss exactly the work that keeps
    the job alive. Returns None when unmeasurable — the caller must treat that
    as "no evidence", never as "nothing moved" (the same rule as
    _process_cpu_seconds).
    """
    try:
        import psutil  # noqa: PLC0415 - optional at runtime

        total = 0.0
        seen = False
        procs = [psutil.Process(int(pid))]
        try:
            procs += procs[0].children(recursive=True)
        except Exception:  # noqa: BLE001 - the tree may change mid-walk
            pass
        for p in procs:
            try:
                i = p.io_counters()
            except Exception:  # noqa: BLE001 - one dead member is not the tree
                continue
            total += float(i.read_bytes + i.write_bytes)
            seen = True
        return total if seen else None
    except Exception:  # noqa: BLE001 - a counter never breaks the daemon
        return None


def _child_cost(logf, self_before: float | None, meter: "ChildIoMeter", started: float, rc: int) -> None:
    """One line: what this child moved and what the supervisor itself moved.

    The rate is stated even when it is small — a quiet child proves the tree was
    NOT the pulse, which is the other half of the same DM.
    """
    elapsed = max(1e-6, time.monotonic() - started)
    child_bytes = meter.total()
    self_after = _tree_io_bytes()
    self_bytes = (
        None
        if self_before is None or self_after is None
        else max(0.0, self_after - self_before)
    )
    parts: list[str] = []
    if child_bytes is None:
        parts.append("child CANNOT-MEASURE")
    else:
        parts.append(f"child io {child_bytes / 1e6:.1f} MB")
    if self_bytes is None:
        parts.append("self CANNOT-MEASURE")
    else:
        parts.append(f"self io {self_bytes / 1e6:.1f} MB")
    total = (child_bytes or 0.0) + (self_bytes or 0.0)
    rate = total / 1e6 / elapsed
    verdict = ">" if rate > IO_CEILING_MBPS else "<="
    _log(
        logf,
        f"child cost: {' + '.join(parts)} over {elapsed:.1f}s = {rate:.2f} MB/s "
        f"({verdict} ceiling {IO_CEILING_MBPS:.1f} MB/s), rc={rc}",
    )


def _singleton_mutex_held() -> bool:
    """True when another worker_server holds the machine-session mutex.

    The heartbeat guard is DB-scoped (VODRIP_ARCHIVE_DB) and tests run on
    scratch DBs, so supervisors from different trees/processes all win it
    and pile up (observed 30+ daemons burning cores). A named mutex is
    session-scoped, survives DB isolation, and the kernel releases it on
    exit/crash. POSIX keeps the heartbeat guard only."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW(None, False, hidden_spawn.WORKER_SERVER_MUTEX)
        return kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


_TAKEOVER_ENV = "VODRIP_WORKER_TAKE_OVER"


def _live_consumer_present() -> bool:
    """True when a fresh 'transcribe' heartbeat says someone else drains.

    Same predicate the startup guard and the child's own belt use
    (`worker_live(45)`), asked again before every spawn. Any error is read as
    "no consumer" so a broken DB can never park the supervisor forever.
    """
    try:
        from services import archive_db

        return bool(archive_db.worker_live(age_s=CONSUMER_LIVE_AGE_S))
    except Exception:
        logger.debug("worker_server: live-consumer probe failed", exc_info=True)
        return False



def _takeover_requested() -> bool:
    """True when an operator has explicitly asked this supervisor to take over.

    Why this exists (measured 2026-10-24): the first-wins guard below asks
    `archive_db.worker_live(45)`, i.e. "has a 'transcribe' heartbeat landed in
    the last 45 s". A live heartbeat is NOT the same fact as a live consumer.
    The API publishes that heartbeat from its own in-process loop, so while it
    was wedged the heartbeat stayed fresh enough, the detached supervisor kept
    logging "archive worker already running — nothing to do" and exiting, and
    the queue sat at 648 queued / 0 done for 45 h with `/api/health` reporting
    `worker_alive: False` from the SAME table. Neither signal is authoritative.

    Default is unchanged: without the env var the guard decides exactly as
    before. The takeover is explicit, logged at WARNING, and one variable to
    undo, because breaking a deadlock must not become a way to double-load the
    model by accident.
    """
    return os.environ.get(_TAKEOVER_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


# --- resource watchdog (RAM cap enforcement) --------------------------------
# Monitors the child archive_transcribe process RSS every 60s. If RSS
# exceeds the cap for 3 consecutive checks, kill the child with taskkill.
# The cap is read from the same env knob the child uses (VODRIP_TRANSCRIBE_RSS_CAP_MB).
_WATCHDOG_INTERVAL_S = 60.0
_WATCHDOG_KILL_THRESHOLD = 3  # consecutive over-cap checks before kill
_RSS_CAP_ENV = "VODRIP_TRANSCRIBE_RSS_CAP_MB"


def _rss_cap_bytes() -> int:
    """Hard RSS ceiling (bytes) — mirrors archive_transcribe._rss_cap_bytes."""
    env_val = os.environ.get(_RSS_CAP_ENV, "").strip()
    if env_val:
        try:
            return int(float(env_val)) * 1024 * 1024
        except (ValueError, OverflowError):
            logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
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
                return int(status.ullTotalPhys * 0.4)
        else:
            total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
            return int(total * 0.4)
    except Exception:
        logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    return 0


def _process_rss_bytes(pid: int) -> int:
    """RSS of an arbitrary process by PID (bytes, 0 = unknown).

    Windows: ``psapi.GetProcessMemoryInfo`` on an opened handle (accurate,
    fixed cost, locale-independent). Falls back to ``tasklist`` only if the
    handle open / probe fails (e.g. elevated child). POSIX: ``/proc/[pid]/statm``.
    """
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED = 0x1000
            # restype MUST be HANDLE: ctypes defaults it to c_int, which
            # truncates a 64-bit handle to 32 bits and silently probes
            # garbage (or a reused handle) instead of the real process.
            _open = ctypes.windll.kernel32.OpenProcess
            _open.restype = wintypes.HANDLE
            _open.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            h = _open(PROCESS_QUERY_LIMITED, False, int(pid))
            if h:
                try:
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

                    pmc = _PMC()
                    pmc.cb = ctypes.sizeof(_PMC)
                    fn = ctypes.windll.psapi.GetProcessMemoryInfo
                    fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
                    fn.restype = wintypes.BOOL
                    if fn(h, ctypes.byref(pmc), pmc.cb):
                        return int(max(pmc.WorkingSetSize, pmc.PrivateUsage))
                finally:
                    ctypes.windll.kernel32.CloseHandle(h)
            out = hidden_spawn.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                text=True,
                timeout=5,
                stderr=subprocess.DEVNULL,
            )
            for line in out.strip().splitlines():
                parts = line.split(",")
                if len(parts) >= 5:
                    mem_str = parts[4].strip().strip('"')
                    num_str = mem_str[:-1].replace(".", "").replace(",", "")
                    if mem_str.endswith("K"):
                        return int(num_str) * 1024
                    elif mem_str.endswith("M"):
                        return int(float(num_str)) * 1024 * 1024
                    elif mem_str.endswith("G"):
                        return int(float(num_str)) * 1024 * 1024 * 1024
        else:
            with open(f"/proc/{pid}/statm") as f:
                pages = int(f.read().split()[1])
                return pages * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    return 0

def _resource_watchdog(
    logf, proc: subprocess.Popen, stop_event: threading.Event
) -> None:
    """Daemon thread: poll child RSS every 60s; kill after 3 consecutive over-cap."""
    cap = _rss_cap_bytes()
    if cap <= 0:
        return  # no cap configured — watchdog is a no-op
    consecutive_over = 0
    while not stop_event.wait(_WATCHDOG_INTERVAL_S):
        if proc.poll() is not None:
            return  # child already exited
        rss = _process_rss_bytes(proc.pid)
        if rss <= 0:
            consecutive_over = 0  # can't measure — reset counter
            continue
        if rss > cap:
            consecutive_over += 1
            _log(logf, f"watchdog: child RSS {rss / 1024**2:.0f} MB exceeds cap "
                 f"{cap / 1024**2:.0f} MB ({consecutive_over}/{_WATCHDOG_KILL_THRESHOLD})")
            if consecutive_over >= _WATCHDOG_KILL_THRESHOLD:
                _log(logf, f"watchdog: killing child pid {proc.pid} — RSS over cap "
                     f"for {_WATCHDOG_KILL_THRESHOLD} consecutive checks")
                try:
                    if os.name == "nt":
                        # A hung taskkill must not wedge the watchdog that
                        # exists to un-wedge the child (perf_offenders
                        # SPAWN-NO-TIMEOUT, 2026-11-08).
                        hidden_spawn.run(["taskkill", "/PID", str(proc.pid), "/F", "/T"],
                                         capture_output=True, check=False, timeout=15)
                    else:
                        os.kill(proc.pid, 9)
                except Exception:
                    _log(logf, "watchdog: kill failed")
                return
        else:
            consecutive_over = 0  # back under cap — reset counter


# --- stall watchdog (GIL-held decode deadlock) ----------------------------
# WHY EXTERNAL, AND WHY HERE
# The parakeet decode can hard-deadlock inside the native sherpa/onnxruntime
# call: all chunk lanes stuck in decode_stream on the shared per-device
# recognizer, MainThread parked in _wait_for_tstate_lock on an unbounded
# fut.result(). The wedged call HOLDS THE GIL, so nothing inside the child
# can observe, time out, or recover from it — an in-process heartbeat thread
# stops ticking, no timeout fires, and KeyboardInterrupt is unreachable.
# Measured on the wedged child: 0.000 s of CPU across 12 s sampling windows
# (blocked, not spinning) while its job row sat 'running' with a heartbeat
# frozen for hours. The ONLY thing that can bound it lives in a different
# process — this supervisor, which already parents the child and already runs
# the RSS watchdog above.
#
# DETECTING A STALL, NOT A SLOW VIDEO
# The signals are OBSERVABLE PROGRESS, never "this job is taking long":
#   * 'progress marks' — timestamps the child itself writes: every completed
#     60 s chunk stamps archive_jobs.heartbeat (throttled to one UPDATE per
#     2 s), every yt-dlp byte-progress event does the same, plus the
#     worker's own worker_heartbeats row. A 13-hour VOD is fine because its
#     marks keep moving; a wedge moves none of them, because writing them
#     needs the very GIL the wedge holds.
#   * child CPU time — consumed while decoding, committing, or unpacking.
#
# A stall needs BOTH marks frozen for the full bound AND the child burning no
# CPU across that same window. The conjunction is the whole trick: CPU
# consumption counts AS progress, so the clock restarts whenever the child is
# busy. A throttled worker is slower, never motionless — even at the worst
# wall multiplier seen in the field (13.6x) it still accumulates ~1.5 s of
# CPU per poll window, 6x the floor below — so throttling can never trip it.
# Only a genuinely dead-stuck process reaches zero.
#
# THE BOUND (derived, not round)
# Measured 2026-10-04 on this box through the production _load_parakeet path
# with real pt-BR/en speech, chunks at the production _MAX_CHUNK_SEC = 60,
# single lane num_threads=2, at the then-current wall_multiplier of 3.12:
#     60 s chunk wall: min 8.906  median 9.493  max 10.484  (5.72x realtime)
# The healthy inter-heartbeat gap is one chunk, so the worst healthy gap at
# the worst throttle is 10.484 * (13.6/3.12) = 45.7 s. Times a 3x safety
# factor for descheduling, segment-dense commits and contention with other
# projects: STALL_BOUND_S below. It also sits deliberately ABOVE the
# in-process download stall watchdog (STALL_WATCHDOG_SEC = 90 s), so a
# genuinely stalled download always gets first refusal and fails the job
# cleanly; this watchdog firing during a fetch means the in-process one could
# not act either, i.e. the child is wedged.
_MEASURED_CHUNK_WALL_S = 10.484       # real speech, 60 s chunk, worst of 6
_BASELINE_WALL_MULTIPLIER = 3.12      # watcher multiplier at measurement time
_WORST_WALL_MULTIPLIER = 13.6         # worst observed under heavy throttle
_STALL_SAFETY_FACTOR = 3.0
STALL_BOUND_S = round(
    _MEASURED_CHUNK_WALL_S
    * (_WORST_WALL_MULTIPLIER / _BASELINE_WALL_MULTIPLIER)
    * _STALL_SAFETY_FACTOR,
    1,
)  # == 137.1 s
_STALL_POLL_S = 15.0
# END-TO-END bound from "decode wedges" to "job is back in the retry queue".
# Every term is a constant, so the recovery is a hard bound, not a nominal
# one: one poll interval to notice + the bound itself + the kill/verify
# budget (30 s taskkill wait + 15 s TerminateProcess wait) + the retry
# UPDATE. Under the default bound that is <= 137.1 + 15 + 45 + ~1 ~= 198 s.
STALL_RECOVERY_BOUND_S = (
    _STALL_POLL_S + STALL_BOUND_S + 30.0 + 15.0 + 1.0
)
# CPU seconds that must be exceeded in one poll window to count as "working".
# The measured wedge is exactly 0.000; a 13.6x-throttled worker clears ~1.5.
_STALL_CPU_FLOOR_S = 0.25
# Bytes that must move in one poll window to count as "working" the same way.
# Sized against the measured shapes, not invented: the killed child moved
# 4 152.4 MB over 3 016 s (1.42 MB/s), the ALREADY EXEMPT gate spin moves zero
# bytes and zero CPU, and a truly wedged decode moves neither. One 15 s poll
# of the slowest real phase therefore clears this by ~20x, while a blocked
# socket/card wait with no transfer stays at 0 and is still condemned.
_STALL_IO_MOTION_BYTES = 1.0 * 1024 ** 2
_STILL_ACTIVE = 259  # Windows: GetExitCodeProcess value for a live process
_STALL_BOUND_ENV = "VODRIP_ASR_STALL_BOUND_S"

# Exit codes that name a TERMINATION, not a fault: 15 / -15 is SIGTERM's number
# as a terminated process reports it, and 0x40010004 is DBG_TERMINATE_PROCESS
# (what Windows writes when a process is ended from outside/debugger). Counted
# as crashes these spend the three strikes that gate the queue on a worker that
# never failed — MEASURED 2026-11-09, `rc=15` at 19:43:21 (`crash #1/3`) and
# `rc=1073807364` at 16:25:14 (`crash #3/3`).
_CHILD_TERMINATION_RCS = frozenset({15, -15, 0x40010004, 0x40010004 - 2**32})

# Set by the stall watchdog once it has killed a wedged child AND returned
# its job to the retry path. main() reads it so a stall we diagnosed and
# recovered from does not count toward MAX_CONSECUTIVE_CRASHES: the child
# exiting non-zero is the RECOVERY working, not an unexplained crash, and
# counting it would park the whole queue in the 15 min give-up cooldown
# after three wedged videos. Undiagnosed crashes still count as before.
_STALL_RECOVERED = threading.Event()


# The child's own `--once` budget, enforced from OUTSIDE, plus the slack it
# needs to finish the pass it is inside. MEASURED 2026-11-12: a child alive
# 4 h 20 against a 3600 s ceiling, its single fetch parked in a native wait
# that never returns to the loop where the budget is checked. The slack covers
# the work the child is legitimately finishing when the deadline lands (the
# `--once` grace is 120 s, and the fetch ceiling can be minutes), so this is a
# containment bound, not a second deadline.
_CHILD_MAX_AGE_SLACK_ENV = "VODRIP_ASR_CHILD_MAX_AGE_S"


def _child_max_age_s() -> float:
    """Wall-clock ceiling on ONE child process, or 0 to disable.

    Derived from the child's own `--once` budget so the two cannot drift: the
    child keeps that number as its contract, and this is the same number
    enforced by the only party that can see a child that stopped checking.
    """
    raw = os.environ.get(_CHILD_MAX_AGE_SLACK_ENV, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except (ValueError, OverflowError):
            logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    try:
        from services.archive_transcribe import _once_max_seconds

        budget = float(_once_max_seconds())
    except Exception:  # noqa: BLE001 - a broken import must not disable the guard
        budget = 3600.0
    if budget <= 0:
        return 0.0
    # +6 h of slack: the pass is allowed to FINISH the row it is inside (a
    # multi-hour VOD at a capped read rate legitimately takes hours), and only
    # a child that has stopped returning at all gets killed. Without a floor
    # here a legitimately long single row would be killed mid-pull.
    return budget + 6 * 3600.0


def _stall_bound_s() -> float:
    """The derived bound, overridable for the field and for tests.

    The default is STALL_BOUND_S (137.1 s). An operator on a much slower or
    much faster box can retune it without a code change; the derivation in
    the comment above says what a sane value looks like."""
    raw = os.environ.get(_STALL_BOUND_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except (ValueError, OverflowError):
            logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    return STALL_BOUND_S


def _process_cpu_seconds(pid: int) -> Optional[float]:
    """Total CPU seconds (user+kernel) consumed by `pid`, or None.

    Windows: GetProcessTimes on an opened handle. POSIX: utime+stime from
    /proc/[pid]/stat. A dead or unopenable pid is None — the caller must
    treat a missing reading as 'no evidence', never as 'wedged'."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _FT(ctypes.Structure):
                _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

            _open = ctypes.windll.kernel32.OpenProcess
            _open.restype = wintypes.HANDLE
            _open.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            # PROCESS_QUERY_LIMITED | PROCESS_VM_READ
            h = _open(0x1000 | 0x0010, False, int(pid))
            if not h:
                return None
            try:
                c, e, k, u = _FT(), _FT(), _FT(), _FT()
                _gpt = ctypes.windll.kernel32.GetProcessTimes
                _gpt.restype = wintypes.BOOL
                _gpt.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_FT), ctypes.POINTER(_FT),
                    ctypes.POINTER(_FT), ctypes.POINTER(_FT),
                ]
                if not _gpt(h, ctypes.byref(c), ctypes.byref(e),
                            ctypes.byref(k), ctypes.byref(u)):
                    return None
                ticks = ((k.hi << 32) | k.lo) + ((u.hi << 32) | u.lo)
                return ticks / 1e7  # 100 ns FILETIME units -> seconds
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        with open(f"/proc/{pid}/stat", "rb") as f:
            parts = f.read().rsplit(b")", 1)[1].split()
        return (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def _process_exit_code(pid: int) -> Optional[int]:
    """GetExitCodeProcess(pid), or None if the pid cannot be opened.

    OpenProcess SUCCEEDS on a terminated-but-unreaped pid, so a successful
    open proves nothing about liveness — only the exit code does. A live
    process reports STILL_ACTIVE (259); anything else has exited."""
    try:
        if os.name != "nt":
            return None
        import ctypes
        from ctypes import wintypes

        _open = ctypes.windll.kernel32.OpenProcess
        _open.restype = wintypes.HANDLE
        _open.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = _open(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED
        if not h:
            return None
        try:
            code = wintypes.DWORD(0)
            _gecp = ctypes.windll.kernel32.GetExitCodeProcess
            _gecp.restype = wintypes.BOOL
            _gecp.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            if not _gecp(h, ctypes.byref(code)):
                return None
            return int(code.value)
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return None


def _process_is_alive(pid: int) -> bool:
    """True only if `pid` is a RUNNING process.

    Decided by exit code against STILL_ACTIVE — never by OpenProcess success
    (a terminated-but-unreaped pid still opens) and never by tasklist (a
    previous lane's kill path reported killed processes as alive because it
    trusted one of those). On POSIX, signal 0 is the equivalent probe."""
    rc = _process_exit_code(pid)
    if rc is not None:
        return rc == _STILL_ACTIVE
    if os.name == "nt":
        return False  # could not prove liveness -> do not claim alive
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except Exception:
        return False


def _progress_marks(pid: Optional[int] = None) -> Optional[str]:
    """A string that changes iff THE CHILD made observable progress.

    `pid` IS LOAD-BEARING, not an optimisation (measured 2026-11-12). Without
    it this read every `worker_heartbeats` row in the table, INCLUDING the
    `app-activity` and `background` rows other processes stamp every minute.
    Those two stamp regardless of what the transcribe child is doing, so the
    string changed on every poll and `_stall_state` could never see a frozen
    mark set. Measured on a wedged child: `app-activity=20:11:05` ->
    `20:12:09` across 65 s while the child sat at 0.00 CPU for 4 h; the stall
    watchdog never armed and the single fetch slot stayed owned by a process
    that had already overrun its 3600 s `--once` budget by 3 h 20.

    With a pid, only rows the child itself can move count: a 'running' job row
    it owns (`worker_pid`) and a heartbeat row carrying that pid. A `None` pid
    keeps the whole-table reading for callers that judge "any progress at all"
    rather than "this child's progress".

    Returns None when the marks are UNOBSERVABLE (the DB is unreachable), which
    is deliberately distinct from an empty string. An empty string is a real
    reading: the child has no running job rows and no worker heartbeat yet. An
    unobservable reading is the absence of a reading, and the caller must not
    treat two of those in a row as "the marks are frozen" - that would let a
    database hiccup read as a stalled worker, kill a healthy child, and file
    the kill under a decode deadlock it never had.
    """
    try:
        from services import archive_db

        if pid is None:
            jobs = archive_db.query(
                "SELECT id, COALESCE(heartbeat, updated_at) AS hb FROM archive_jobs "
                "WHERE status = 'running' ORDER BY id"
            )
            beats = archive_db.query(
                "SELECT tag, at FROM worker_heartbeats ORDER BY tag"
            )
        else:
            # A row with NO recorded pid is UNATTRIBUTED, not "someone else's":
            # it is included, because excluding it would let a child that does
            # record its pid erase every mark an older row still carries — the
            # watchdog would then see a frozen set for a healthy worker and
            # kill it (the false positive the busy/quiet tests exist to pin).
            # A row WITH a different pid is provably another process's.
            jobs = archive_db.query(
                "SELECT id, COALESCE(heartbeat, updated_at) AS hb FROM archive_jobs "
                "WHERE status = 'running' AND (worker_pid = ? OR worker_pid IS NULL) "
                "ORDER BY id",
                (pid,),
            )
            beats = archive_db.query(
                "SELECT tag, at FROM worker_heartbeats "
                "WHERE pid = ? OR pid IS NULL ORDER BY tag",
                (pid,),
            )
    except Exception:
        return None
    return "|".join(f"{r['id']}={r['hb']}" for r in jobs) + "#" + "|".join(
        f"{r['tag']}={r['at']}" for r in beats
    )


def _stall_state(
    holder: dict,
    now: float,
    *,
    marks: str,
    cpu_seconds: Optional[float],
    bound_s: float = STALL_BOUND_S,
    cpu_floor_s: float = _STALL_CPU_FLOOR_S,
    active: bool = True,
    starved: bool = False,
    starved_for_s: float = 0.0,
    io_bytes: Optional[float] = None,
) -> Optional[str]:
    """Pure stall verdict: None = healthy, else the reason string.

    Clock-injected and process-free, exactly like download_manager's
    _stall_state, so the decision is testable without a database or a
    clock. See the module comment for why a stall requires frozen marks AND
    a motionless child.

    `io_bytes` is the child tree's cumulative (read+write) counter, and it is
    LOAD-BEARING (measured 2026-11-12). A host thread blocked in a CUDA
    synchronise call burns no CPU of its own while the work proceeds on the
    card, so the cpu-only reading called a healthy GPU decode WEDGED: the
    watchdog killed child pid 43676 at 19:36 with "no observable progress for
    150s while consuming 0.00s CPU" while that child's tree had moved
    4 152.4 MB and the card sat at 77 % utilisation. The 316 MB finished fetch
    (`audio.flac`, 18 343 s — the whole VOD) survived on disk only because
    `_has_resumable_prefix` protects a sized dir; the whole decode pass and
    the attempt were still thrown away. Bytes ARE progress: a child that reads
    or writes is doing work whatever its thread states say."""
    if not active:
        return None
    if holder.get("error"):
        return holder["error"]  # latched: same verdict until acted on
    if not holder.get("armed"):
        holder["armed"] = True
        holder["last_marks"] = marks
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if starved and starved_for_s < 3.0 * bound_s:
        # THE MACHINE, NOT THE CHILD. A child the OS cannot schedule burns no
        # CPU, and this verdict reads exactly that as "silent" — so on a box
        # another lane is holding, a healthy worker is killed for the queue's
        # cost. MEASURED 2026-11-12: the busy arm of
        # tests/test_asr_stall_supervisor.py was killed with
        # "consuming 0.02s CPU" under a 4 s bound while the same arm passed in
        # isolation, and the kill costs an attempt and the pulled audio.
        # A starved tick RE-ARMS the clock instead of judging, exactly like the
        # unobservable-marks branch below. The reprieve is bounded at 3x the
        # bound, so a genuinely wedged child on a permanently busy box is still
        # condemned — this defers the verdict, it never removes it.
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if marks is None:
        # Unobservable, not frozen. Re-arm the clock so the bound is measured
        # from the first reading we can actually see, and keep the CPU baseline
        # fresh. Without this, N consecutive DB failures look like a stall.
        holder["last_marks"] = None
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if holder["last_marks"] is None:
        # First observable reading after a blind patch: re-arm rather than
        # compare against a value we never had.
        holder["last_marks"] = marks
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if marks != holder["last_marks"]:
        holder["last_marks"] = marks
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    used = 0.0
    if cpu_seconds is not None and holder["cpu_baseline"] is not None:
        used = max(0.0, cpu_seconds - float(holder["cpu_baseline"]))
    io_moved = 0.0
    if io_bytes is not None and holder.get("io_baseline") is not None:
        io_moved = max(0.0, io_bytes - float(holder["io_baseline"]))
    holder["io_baseline"] = io_bytes
    if used > cpu_floor_s or io_moved > _STALL_IO_MOTION_BYTES:
        # Burning CPU IS progress: decode, segment commit, ffmpeg unpack.
        # MOVING BYTES IS PROGRESS TOO (the CUDA-sync case above): a host
        # thread parked in a card synchronise shows 0.00 s CPU while the
        # decode reads and writes gigabytes. Restart the clock so only a
        # child that is busy AND silent past the bound can ever be killed.
        # This is what keeps a throttled worker safe, and it self-heals a
        # busy-then-wedged child.
        holder["last_progress_wall"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if now - float(holder["last_progress_wall"]) < bound_s:
        return None
    held = now - float(holder["last_progress_wall"])
    # State only what was measured. "No job-progress mark moved for Ns while the
    # child consumed Xs of CPU" is the entire finding. A GIL-held decode is the
    # hypothesis this watchdog was built for, but it is NOT established by this
    # evidence: an unreachable database, a dead socket, or a lock elsewhere are
    # all consistent with the same reading, and they have different fixes. A log
    # that names the cause sends the next reader to the wrong subsystem.
    reason = (
        f"ASR worker wedged: no observable progress for {int(held)}s "
        f"while consuming {used:.2f}s CPU "
        f"(cause not established: a GIL-held decode, an unreachable database, "
        f"and a blocked socket all present this same signature)"
    )
    holder["error"] = reason  # latched here, as download_manager does, so a
    return reason               # caller that only re-polls gets one verdict


_BOX_STARVED_PRIMED = False
# Mean milliseconds per completed disk operation at which the disk counts as
# saturated for the stall verdict. 20 ms is the amber threshold this tree's own
# gate already uses (`scripts/verify-live-preview-3s.mjs`, `disk-latency=`,
# measured rationale: "a busy disk slows every arm at once").
_DISK_SATURATED_MS = 20.0
# Lazily-opened PDH query for `\PhysicalDisk(_Total)\Avg. Disk sec/Transfer`.
# A PERSISTENT query is what makes one non-blocking poll possible: PDH averages
# over the interval since the previous `PdhCollectQueryData`, so the watchdog's
# own 15 s tick IS the collection window and the probe never sleeps.
_PDH_STATE: Optional[dict] = None
_PDH_FMT_DOUBLE = 0x00000200
_PDH_INVALID_DATA = {0xC0000BC6, 0xC0000BBA}   # no base yet / not computable


def _pdh_disk_latency_ms() -> float:
    """Mean disk transfer latency in ms from the live PDH counter, or 0.0.

    WHY PDH AND NOT psutil (measured 2026-11-15 on this host):

    | reading                          | quiet | 640 MB of fsynced writes |
    |----------------------------------|-------|--------------------------|
    | `busy_time`                      | absent on win32 (field does not exist) |
    | `read_time + write_time` / window | 0.0 % | 0.2 % — vs an 85 % bar |
    | `service_time / op_count`         | 0.0 ms | 0.005 ms — vs a 20 ms bar |
    | PDH `Avg. Disk sec/Transfer`      | real  | real (the gate reads 0.3-59 ms on this box) |

    The psutil families all measure *device* time, which Windows does not charge
    the way POSIX `busy_time` does, so every one of them answers ~0 and the disk
    half of `_box_starved` could never fire. PDH is the platform's own cooked
    counter and is the instrument `I:/!manager/tools/performance-gate.py` already
    trusts on this host (it records `disk-latency=0.4ms`, `59.1ms` in real runs).

    Non-blocking: one `PdhCollectQueryData` per call, no sleep, no PowerShell.
    A failure answers 0.0 (no evidence, no reprieve) and closes the query so the
    next tick retries cleanly.
    """
    global _PDH_STATE
    try:
        import ctypes

        class _COUNTERVALUE(ctypes.Structure):
            class _U(ctypes.Union):
                _fields_ = [
                    ("longValue", ctypes.c_long),
                    ("doubleValue", ctypes.c_double),
                    ("largeValue", ctypes.c_longlong),
                ]

            _anonymous_ = ("u",)
            _fields_ = [("CStatus", ctypes.c_ulong), ("u", _U)]

        if _PDH_STATE is None:
            pdh = ctypes.WinDLL("pdh", use_last_error=True)
            pdh.PdhOpenQueryW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)
            ]
            pdh.PdhOpenQueryW.restype = ctypes.c_long
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = ctypes.c_long
            pdh.PdhGetFormattedCounterValue.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(_COUNTERVALUE),
            ]
            pdh.PdhGetFormattedCounterValue.restype = ctypes.c_long
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = ctypes.c_long
            query = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                return 0.0
            handle = ctypes.c_void_p()
            rc = pdh.PdhAddEnglishCounterW(
                query, r"\PhysicalDisk(_Total)\Avg. Disk sec/Transfer", 0,
                ctypes.byref(handle),
            )
            if rc != 0:
                pdh.PdhCloseQuery(query)
                return 0.0
            _PDH_STATE = {"pdh": pdh, "query": query, "handle": handle, "struct": _COUNTERVALUE}
        st = _PDH_STATE
        pdh = st["pdh"]
        if pdh.PdhCollectQueryData(st["query"]) != 0:
            return 0.0
        value = st["struct"]()
        ctype = ctypes.c_ulong()
        rc = pdh.PdhGetFormattedCounterValue(
            st["handle"], _PDH_FMT_DOUBLE, ctypes.byref(ctype), ctypes.byref(value)
        ) & 0xFFFFFFFF
        if rc != 0:
            # PDH_INVALID_DATA on the very first collect means "no base yet" -
            # the next tick has one. Any other code leaves the query broken, so
            # drop it and reopen on the following tick.
            if rc not in _PDH_INVALID_DATA:
                try:
                    pdh.PdhCloseQuery(st["query"])
                except Exception:  # noqa: BLE001 - a diagnostic must never raise
                    pass
                _PDH_STATE = None
            return 0.0
        return float(value.doubleValue) * 1000.0
    except Exception:
        _PDH_STATE = None
        return 0.0


def _box_starved(threshold: float = 0.85) -> bool:
    """True when the MACHINE is saturated by something other than this child.

    The stall verdict reads "no CPU used" as silence; on a box another lane is
    holding, a healthy child cannot use CPU either, so that reading is the
    queue's cost and not the child's.

    `cpu_percent(None)` averages since the PREVIOUS call, which makes the FIRST
    call in a process meaningless: it answers 0.0 because there is no previous
    reference. MEASURED 2026-11-12 (first wiring of this probe): the busy arm
    was still killed with "0.02s CPU" under an 85 % threshold on a box psutil
    showed at 100 %, because the watchdog's first tick read the unprimed 0.0
    and the verdict fired on the tick where the clock ran out. So the probe
    PRIMES itself once (a call whose result is thrown away) and every real
    reading after it spans one poll interval.

    A probe failure answers False: the caller then keeps its old, stricter
    behaviour instead of gaining a reprieve it cannot justify.

    DISK SATURATION IS STARVATION TOO (measured 2026-11-15). The CPU reading
    alone answers "not starved" on a box another lane is holding with disk
    traffic, and that is the shape the owner's stutter DM reported: `io
    188MB/s (162.7 ops/s)` on the volume the transcribe child loads its models
    from. A child blocked behind that queue burns no CPU AND moves no bytes for
    the whole wait — a completed read is what increments its io counter — so
    the watchdog read "frozen marks + 0 CPU + 0 bytes" and killed a healthy
    child at exactly one bound. Killing it then spawned a fresh child whose
    first act is re-reading 1 653.6 MB of models, which is the burst that was
    reported. The disk reading therefore belongs here, beside the CPU one, so
    the same bounded reprieve (3x the bound) covers both pressure classes.
    """
    global _BOX_STARVED_PRIMED
    try:
        import psutil

        if not _BOX_STARVED_PRIMED:
            psutil.cpu_percent(interval=None)
            _pdh_disk_latency_ms()  # opens the PDH query; answers 0.0 on the first collect
            _BOX_STARVED_PRIMED = True
            return False
        if psutil.cpu_percent(interval=None) >= threshold * 100.0:
            return True
        # DISK ARM: mean transfer latency from the platform's own PDH counter.
        # 20 ms is the amber threshold this tree's gate already uses
        # (`scripts/verify-live-preview-3s.mjs`, `disk-latency=`: "a busy disk
        # slows every arm at once"). psutil cannot answer this on Windows —
        # `busy_time` does not exist on win32 and `read_time`/`write_time` stay
        # at ~0 under 640 MB of fsynced writes; see `_pdh_disk_latency_ms`.
        return _pdh_disk_latency_ms() >= _DISK_SATURATED_MS
    except Exception:
        return False


def _queue_has_open_rows() -> bool:
    """True while archive_jobs still holds work the child could claim.

    Deliberately a SUPERSET of the claim predicate, like archive_transcribe's
    _has_any_job_row: this decides whether to KEEP LOOKING, never whether to
    run a job, so a row that only looks claimable (retry backoff, bot-gate
    freeze, cap) must keep the supervisor alive. An unreadable queue answers
    True for the same reason.
    """
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT 1 AS one FROM archive_jobs "
            "WHERE kind IN ('transcribe','events','chat') "
            "AND status IN ('queued','running') LIMIT 1"
        )
    except Exception:
        return True
    return bool(rows)


def _finished_job_count() -> Optional[int]:
    """How many rows have reached a terminal state — the progress counter.

    rc=0 cannot tell "the pass claimed nothing" from "the pass finished work":
    a `--once` child exits 0 either way. This counter can, so the idle backoff
    grows only while it stands still and snaps back to the floor the moment it
    moves. An unreadable queue answers None, which neither grows nor resets.
    """
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT COUNT(*) AS n FROM archive_jobs "
            "WHERE status IN ('done','failed')"
        )
    except Exception:
        return None
    if not rows:
        return None
    try:
        return int(dict(rows[0]).get("n") or 0)
    except (TypeError, ValueError):
        return None


def _child_exit_was_a_termination(rc: int) -> bool:
    """True when the child was ENDED, not when its pass failed.

    A terminated process is not a crash: it is somebody killing it (the debugger,
    Task Manager, a job-object close, a stop button). Counting it spends one of
    three strikes against a worker that never faulted. MEASURED 2026-11-09: the
    supervisor counted `rc=15` (19:43:21, `crash #1/3`) and `rc=1073807364`
    (`0x40010004`, `DBG_TERMINATE_PROCESS`, 16:25:14, `crash #3/3`) — the same
    class the lock branch already closed for `database is locked`.
    """
    return rc in _CHILD_TERMINATION_RCS


def _child_exit_was_a_transient_lock(log_path: Path) -> bool:
    """True when the child's own tail names a SQLite lock as the cause.

    A lock is the DATABASE's answer, not the worker's fault, and the supervisor
    could not tell the two apart: on 2026-11-09 three `database is locked`
    exits (15:33, 20:18, 21:31, all raised from `archive_db.worker_heartbeat`)
    were counted as consecutive crashes and the only queue consumer gave up
    for the rest of the day. The reason is one read away — the child's traceback
    is in this very log — so read it instead of guessing from `rc`.
    """
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 8192))
            tail = fh.read().decode("utf-8", "replace").lower()
    except OSError:
        return False
    return "database is locked" in tail or "database table is locked" in tail


def _should_stop_after_clean_exit() -> bool:
    """A clean child exit may end the supervisor ONLY if the queue is empty.

    Measured 2026-10-23 17:42 on this box: the one-pass child exited rc=0 and
    the supervisor logged "queue drained" while 643 rows sat 'queued'. The
    child was not lying about what it saw - the transcribe cap (default 1) was
    held, so nothing was CLAIMABLE (archive_transcribe.py:5125-5153) - but
    rc=0 was read as "empty", the supervisor returned, and the process that
    could have reclaimed the stale 'running' rows holding that cap stopped
    existing. /api/health then reported queue_pending=true with
    worker_alive=false, and the oldest queued row stayed from 2026-10-04.

    Reclaim of a stale 'running' row happens inside the child's claim pass, so
    "no child" makes the stale row immortal, and the immortal row keeps the
    queue shut. The exit code cannot tell "drained" from "nothing claimable
    right now"; the queue can.
    """
    return not _queue_has_open_rows()


def _running_transcribe_jobs() -> list[dict]:
    """The 'running' transcribe rows the child owns (read-only)."""
    try:
        from services import archive_db

        return [
            dict(r)
            for r in archive_db.query(
                "SELECT id, kind, platform, video_id, status, attempts, max_attempts "
                "FROM archive_jobs WHERE status = 'running' AND kind = 'transcribe'"
            )
        ]
    except Exception:
        return []


def _stall_stack(pid: int, logf) -> None:
    """Dump the dying child's python stacks into the log BEFORE killing it.

    `cause not established` is a true statement about the watchdog's evidence
    and a useless one for the next reader: the verdict can only see "no CPU,
    no marks", and three different faults present it. The child itself can say
    WHERE it is parked, for free, while it is still alive — measured
    2026-11-12, the 150 s wedge on row 2914873637 was diagnosed by exactly
    this command after the fact (which is why it must run automatically, not
    by hand).

    Best effort on every path: a missing py-spy, a denied pid or a truncated
    dump costs nothing, and the kill must never depend on this succeeding.
    Output goes to the log with the pid so the dump can be matched to the
    verdict line above it.
    """
    try:
        out = hidden_spawn.run(
            ["py-spy", "dump", "--pid", str(int(pid))],
            capture_output=True, text=True, timeout=25.0,
        )
        text = (out.stdout or "") + (out.stderr or "")
        if not text.strip():
            _log(logf, f"stall watchdog: py-spy returned no stack for pid {pid}")
            return
        header = f"stall watchdog: stack of pid {pid} before the kill:"
        _log(logf, header)
        for line in text.strip().splitlines():
            _log(logf, f"    {line}")
    except Exception as exc:  # noqa: BLE001 - diagnostics never block a kill
        _log(logf, f"stall watchdog: stack capture failed for pid {pid}: {exc}")


def _mark_stalled_job_failed(reason: str, logf) -> list[str]:
    """Hand the stall-killed job back to the EXISTING retry path.

    Calls archive_db.update_job(status='failed', ...) — the same helper a
    crashed job already uses — so the row is requeued with a next_retry_at
    backoff and attempts+1, and only lands on 'failed' once max_attempts is
    spent. A job left 'running' with no owner is the one outcome that must
    never happen. The reason string is deliberately free of the terminal
    markers update_job matches on ('FileNotFound', 'DownloadError', 'no HLS
    source', 'ASR unsupported', 'ASR unavailable', ...) so a stall is always
    retried, never parked as terminal."""
    marked: list[str] = []
    for row in _running_transcribe_jobs():
        job_id = row.get("id")
        if not job_id:
            continue
        try:
            from services import archive_db

            archive_db.update_job(job_id, status="failed", error=reason[:400])
            after = archive_db.query(
                "SELECT status, attempts, next_retry_at FROM archive_jobs WHERE id = ?",
                (job_id,),
            )
            state = dict(after[0]) if after else {}
            _log(
                logf,
                f"stall: job {job_id} released -> status={state.get('status')} "
                f"attempts {row.get('attempts')}->{state.get('attempts')} "
                f"next_retry_at={state.get('next_retry_at')}",
            )
            marked.append(job_id)
        except Exception as exc:  # noqa: BLE001 - never mask the kill
            _log(logf, f"stall: could not release job {job_id}: {exc}")
    if not marked:
        _log(logf, "stall: no running transcribe job row to release")
    return marked


def _running_job_heartbeats() -> dict[str, str]:
    """COALESCE(heartbeat, updated_at) per 'running' job — the SCHEDULING
    signal, kept separate from the work marks on purpose (read-only)."""
    try:
        from services import archive_db

        return {
            str(r["id"]): str(r["hb"])
            for r in archive_db.query(
                "SELECT id, COALESCE(heartbeat, updated_at) AS hb "
                "FROM archive_jobs WHERE status = 'running'"
            )
        }
    except Exception:
        return {}


# --- job-liveness reaper: a heartbeat is not work -------------------------
# WHY THIS EXISTS
# update_job stamps archive_jobs.heartbeat on EVERY call, progress or not
# (archive_db.update_job). The claim path re-stamps it too, and the download
# watchdog's bare `update_job(job_id)` touch stamps it every 5 min with no
# work at all. So the heartbeat says "a thread was scheduled", never "a
# result was produced". _claim_next_job then decides staleness from that
# column alone (COALESCE(heartbeat, updated_at) < cutoff).
#
# The production shape that leaks: a 'chat' row whose executor wedged. Its
# heartbeat still advances — because the reclaim itself re-stamps it — so it
# never ages out, and the reclaim's CAS flips running->running without
# touching attempts or next_retry_at. attempts stays 0 forever, max_attempts
# is never reached, and the row is relaunched every 2 h for as long as the DB
# lives. The observed job was two months old with a same-day heartbeat.
#
# THE PREDICATE
# A 'running' row is released only when ALL of these hold:
#   1. its WORK marks (progress+status, never the heartbeat — see
#      archive_db.running_job_work_marks) have not changed for the whole
#      bound, AND
#   2. the owning worker has burned less than the CPU floor over that same
#      window, AND
#   3. the row's heartbeat ADVANCED while the work marks were frozen — i.e.
#      something is actively refreshing a job that is producing nothing.
#
# Clause 3 is what makes this catch an immortal row instead of racing the
# existing reclaim for it: the re-stamp that keeps the job alive is the very
# evidence that it is dead. It also means a row nobody touches is left to the
# existing reclaim, which is the correct owner for that case.
#
# WHAT MAKES IT CONSERVATIVE
#   * Both work AND CPU must be flat. This is the same conjunction as
#     _stall_state: burning CPU counts as progress and restarts the clock, so
#     the 7-14% CPU throttle (13.6x wall) cannot trip it — a throttled worker
#     is slower, never motionless, and clears ~1.5 s CPU per window against a
#     0.25 s floor.
#   * The bound is derived from the longest HEALTHY gap between work marks
#     (~300 s: an ASR chunk is 45.7 s worst-case wall, a twitch chat page
#     under 429 backoff is 4-5 min) times a 4.5x safety factor. A working
#     job re-marks orders of magnitude inside that.
#   * Only status='running' rows are ever considered. A queued row is a
#     queue, not a fault: the healthy backlog is untouchable by construction.
#   * The release is a compare-and-set on status='running', so a job that
#     moved between the read and the write is never clobbered.
#   * The release goes through update_job(status='failed'), the EXISTING
#     retry machinery, so the row gets attempts+1 and a next_retry_at
#     backoff and lands terminal at max_attempts. Nothing is left running
#     with no owner, and this reaper cannot invent a second retry vocabulary.
_HEALTHY_MARK_GAP_S = 300.0
_JOB_LIVENESS_SAFETY_FACTOR = 4.5
JOB_LIVENESS_BOUND_S = round(
    _HEALTHY_MARK_GAP_S * _JOB_LIVENESS_SAFETY_FACTOR, 1
)  # == 1350.0 s
JOB_LIVENESS_POLL_S = 60.0
_JOB_LIVENESS_CPU_FLOOR_S = _STALL_CPU_FLOOR_S
_JOB_LIVENESS_BOUND_ENV = "VODRIP_JOB_LIVENESS_BOUND_S"


def _job_liveness_bound_s() -> float:
    """The derived bound, overridable for the field and for tests (same
    contract as _stall_bound_s)."""
    raw = os.environ.get(_JOB_LIVENESS_BOUND_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except (ValueError, OverflowError):
            logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
    return JOB_LIVENESS_BOUND_S


def _job_liveness_state(
    holder: dict,
    now: float,
    *,
    work: str,
    beat: str,
    cpu_seconds: Optional[float],
    bound_s: float = JOB_LIVENESS_BOUND_S,
    cpu_floor_s: float = _JOB_LIVENESS_CPU_FLOOR_S,
    starved: bool = False,
    starved_for_s: float = 0.0,
) -> Optional[str]:
    """Pure per-job liveness verdict: None = healthy, else the reason.

    Clock-injected and process-free, exactly like _stall_state, so the
    decision is testable with no database and no clock. `holder` is the
    per-job state dict the reaper keeps between ticks.
    """
    if holder.get("error"):
        return holder["error"]  # latched: same verdict until acted on
    if not holder.get("armed"):
        holder["armed"] = True
        holder["last_work"] = work
        holder["last_beat"] = beat
        holder["work_frozen_since"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if starved and starved_for_s < 3.0 * bound_s:
        # Same reading as `_stall_state`'s reprieve, same reason: a row whose
        # worker the OS cannot schedule produces no work mark and burns no CPU,
        # and releasing it would spend an attempt AND throw away a resumable
        # pull. Bounded at 3x, so a permanently busy box still ends the loop.
        holder["work_frozen_since"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if work != holder["last_work"]:
        # The job produced something. This is the ONLY unconditional reset.
        holder["last_work"] = work
        holder["last_beat"] = beat
        holder["work_frozen_since"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    used = 0.0
    if cpu_seconds is not None and holder["cpu_baseline"] is not None:
        used = max(0.0, cpu_seconds - float(holder["cpu_baseline"]))
    if used > cpu_floor_s:
        # Burning CPU IS work: a throttled worker looks slow here, never
        # motionless. Restart the clock for every row so the throttle can
        # never be mistaken for a stall.
        holder["work_frozen_since"] = now
        holder["cpu_baseline"] = cpu_seconds
        return None
    if beat == holder["last_beat"]:
        # Silent AND frozen: nobody is even pretending to work on it. Not
        # this reaper's case — the existing stale-window reclaim owns it.
        return None
    if now - float(holder["work_frozen_since"]) < bound_s:
        return None
    # Frozen work past the bound AND a re-stamp landed in that window: a
    # timestamp is being refreshed to keep a job that computes nothing.
    held = now - float(holder["work_frozen_since"])
    reason = (
        f"job alive but not working: no progress for {int(held)}s and "
        f"{used:.2f}s CPU while the heartbeat kept advancing"
    )
    holder["error"] = reason
    return reason


def _reclaim_lifeless_jobs(
    logf, holders: dict, proc, *, bound_s: Optional[float] = None,
) -> list[str]:
    """One reaper tick: release every 'running' row the predicate condemns.

    `holders` is the per-job state dict, persisted across ticks by the
    caller. `proc` is the supervised child, whose CPU time is the
    'is the worker doing anything at all' signal — the same reading the
    stall watchdog takes. Read-only apart from the release itself.
    """
    from services import archive_db

    if bound_s is None:
        bound_s = _job_liveness_bound_s()
    work_marks = archive_db.running_job_work_marks()
    beats = _running_job_heartbeats()
    cpu = _process_cpu_seconds(proc.pid)
    now = time.monotonic()

    # Drop holders for rows that are no longer running so the dict cannot
    # grow without bound across a long-lived supervisor.
    for job_id in list(holders):
        if job_id not in work_marks:
            holders.pop(job_id, None)

    starved = _box_starved()
    reclaimed: list[str] = []
    for job_id, work in work_marks.items():
        holder = holders.setdefault(job_id, {})
        if starved and not holder.get("starved_since"):
            holder["starved_since"] = now
        elif not starved:
            holder["starved_since"] = 0.0
        reason = _job_liveness_state(
            holder, now, work=work, beat=beats.get(job_id, ""),
            cpu_seconds=cpu, bound_s=bound_s,
            starved=starved,
            starved_for_s=(now - holder["starved_since"]
                           if holder.get("starved_since") else 0.0),
        )
        if reason is None:
            continue
        holders.pop(job_id, None)
        try:
            # expect_status makes this a compare-and-set: if an executor
            # moved the row since the read above, the update matches nothing
            # and we leave it alone instead of clobbering real work.
            ok = archive_db.update_job(
                job_id, status="failed", error=reason[:400],
                expect_status="running",
            )
        except Exception as exc:  # noqa: BLE001 - never kill the reaper
            _log(logf, f"liveness: could not release job {job_id}: {exc}")
            continue
        if not ok:
            _log(logf, f"liveness: job {job_id} moved on before release — left alone")
            continue
        after = archive_db.query(
            "SELECT status, attempts, next_retry_at FROM archive_jobs WHERE id = ?",
            (job_id,),
        )
        state = dict(after[0]) if after else {}
        _log(
            logf,
            f"liveness: job {job_id} released -> status={state.get('status')} "
            f"attempts={state.get('attempts')} "
            f"next_retry_at={state.get('next_retry_at')}",
        )
        reclaimed.append(job_id)
    return reclaimed


def _job_liveness_reaper(
    logf, proc: subprocess.Popen, stop_event: threading.Event,
    bound_s: Optional[float] = None, poll_s: Optional[float] = None,
) -> None:
    """Daemon thread: release 'running' rows that are alive but not working.

    Runs beside the stall watchdog and never kills anything — the row is
    handed to the existing retry path, and the worker is left to pick it up
    after the backoff. `bound_s` / `poll_s` are injectable only so tests can
    drive the REAL loop at test speed."""
    if bound_s is None:
        bound_s = _job_liveness_bound_s()
    if poll_s is None:
        poll_s = JOB_LIVENESS_POLL_S
    holders: dict = {}
    while not stop_event.wait(poll_s):
        if proc.poll() is not None:
            return  # child exited; nothing left to judge
        try:
            _reclaim_lifeless_jobs(logf, holders, proc, bound_s=bound_s)
        except Exception as exc:  # noqa: BLE001 - a reaper must never die
            _log(logf, f"liveness: tick failed: {exc}")


def _kill_child_tree(proc: subprocess.Popen, logf) -> Optional[int]:
    """Kill the child and its tree, then confirm it is really gone.

    PID-REUSE SAFETY: the tree kill is necessarily PID-addressed (taskkill
    reaches ffmpeg grandchildren), and Windows recycles PIDs freely. So the
    Popen object — which holds a live OS handle to the process we spawned and
    reaps it — is the gate: poll() is re-checked immediately before the kill,
    and a child that has already exited is NEVER killed by PID, because that
    pid may already belong to someone else. Same reason _process_is_alive
    decides on the exit code and not on OpenProcess succeeding.

    Returns the observed exit code, or None if the child is still alive."""
    pid = proc.pid
    if proc.poll() is not None:
        # Already gone (and reaped) — a PID kill here could hit a stranger.
        rc = proc.returncode
        _log(logf, f"stall: child pid {pid} already exited (rc={rc}) — "
                   "not killing by pid")
        return rc
    try:
        if os.name == "nt":
            hidden_spawn.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                             capture_output=True, check=False, timeout=15)
        else:
            os.kill(pid, 9)
    except Exception as exc:  # noqa: BLE001
        _log(logf, f"stall: kill of pid {pid} raised: {exc}")
    try:
        rc = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        _log(logf, f"stall: pid {pid} survived taskkill — proc.kill()")
        try:
            proc.kill()  # handle-based TerminateProcess: no PID lookup
            rc = proc.wait(timeout=15)
        except Exception as exc:  # noqa: BLE001
            _log(logf, f"stall: pid {pid} still alive after proc.kill(): {exc}")
            return None
    if _process_is_alive(pid):
        _log(logf, f"stall: pid {pid} STILL REPORTS ALIVE after kill (rc={rc})")
        return None
    _log(logf, f"stall: child pid {pid} confirmed dead (exit code {rc})")
    return rc


def _stall_watchdog(
    logf, proc: subprocess.Popen, stop_event: threading.Event,
    bound_s: Optional[float] = None, poll_s: Optional[float] = None,
    max_age_s: Optional[float] = None,
) -> None:
    """Daemon thread: kill a wedged child, hand its job to the retry path.

    `bound_s` / `poll_s` are injectable only so tests can drive the REAL loop
    at test speed; production takes the derived bound and _STALL_POLL_S.

    `max_age_s` is the child's OWN `--once` budget, enforced from OUTSIDE.
    MEASURED 2026-11-12: a child whose single job outran the budget was still
    running 4 h 20 later against a 3600 s ceiling. The budget is checked only
    at the top of the child's claim loop, and a child parked inside one long
    fetch never returns there — so the process outlives its own contract by
    hours while holding the only transcribe slot, and the same line that
    stamps its heartbeat never runs either. A stall verdict cannot catch it:
    the pull is genuinely alive (measured 131 KB/s, 7.7x above the stall
    floor), it is just longer than one sitting allows.
    """
    if bound_s is None:
        bound_s = _stall_bound_s()
    if poll_s is None:
        poll_s = _STALL_POLL_S
    if max_age_s is None:
        max_age_s = _child_max_age_s()
    holder = {
        "armed": False,
        "last_marks": None,
        "last_progress_wall": 0.0,
        "cpu_baseline": None,
        "error": None,
    }
    # The age clock starts at spawn, not at the first poll, and it is the ONE
    # clock a wedged child cannot reset.
    born_at = _proc_birth(proc.pid) or time.time()
    while not stop_event.wait(poll_s):
        if proc.poll() is not None:
            return  # child already exited on its own
        age = time.time() - born_at
        if max_age_s > 0 and age > max_age_s:
            reason = (
                f"child overran its --once budget by {age - max_age_s:.0f}s "
                f"(alive {age:.0f}s > {max_age_s:.0f}s) — the pass never "
                "returned to its own deadline check"
            )
            holder["error"] = reason
            _stall_stack(proc.pid, logf)
            _log(logf, f"stall watchdog: {reason} — killing child pid {proc.pid}")
            rc = _kill_child_tree(proc, logf)
            if rc is None:
                _log(logf, "stall watchdog: kill unconfirmed — leaving job state alone")
                return
            _mark_stalled_job_failed(reason, logf)
            _STALL_RECOVERED.set()
            return
        marks = _progress_marks(proc.pid)
        cpu = _process_cpu_seconds(proc.pid)
        io_now = _tree_io_of(proc.pid)
        starved = _box_starved()
        now_mono = time.monotonic()
        if starved and not holder.get("starved_since"):
            holder["starved_since"] = now_mono
        elif not starved:
            holder["starved_since"] = 0.0
        reason = _stall_state(
            holder, now_mono, marks=marks, cpu_seconds=cpu, bound_s=bound_s,
            io_bytes=io_now,
            starved=starved,
            starved_for_s=(now_mono - holder["starved_since"]
                           if holder.get("starved_since") else 0.0),
        )
        if reason is None:
            continue
        holder["error"] = reason
        _stall_stack(proc.pid, logf)
        _log(logf, f"stall watchdog: {reason} — killing child pid {proc.pid}")
        rc = _kill_child_tree(proc, logf)
        if rc is None:
            _log(logf, "stall watchdog: kill unconfirmed — leaving job state alone")
            return
        _mark_stalled_job_failed(reason, logf)
        _STALL_RECOVERED.set()
        return


def _has_resumable_prefix(entry: Path) -> bool:
    """True when a transcribe scratch dir holds audio worth keeping.

    A killed child's transcribe dir is a RESUMABLE PREFIX, not garbage: the
    pull writes `part-NNNN.flac` files and the next attempt resumes from their
    measured length. MEASURED 2026-11-10 (worker.log, row 2912990723): the dir
    held 21 633.9 s of audio at 22:15:54, the worker crashed at 22:22:55,
    `scratch: removed 4 job dir(s) killed child 42536 left behind` ran at
    22:39:33, and the 22:40:12 attempt restarted the pull at media second 0 —
    3 700 s of pulled audio thrown away by this sweep. So the sweep only
    reclaims a dir with no usable part; a sized prefix is left to
    `disk_hygiene`'s 24 h age sweep, which is exactly this cache's lifetime.

    Shard dirs (`vodrip-shards-*`) are a different family and keep the old
    rule: they are decode output, not a resumable fetch.

    THE FINALIZED FILE COUNTS, and that is not a detail (measured
    2026-11-12). `_finalize_fetch_parts` consumes the `part-*.flac` set and
    writes ONE `audio.flac`, so a dir whose fetch COMPLETED holds no part at
    all. Reading only the parts called that dir empty and deleted a finished
    download — and the parent sweeps on every `rc != 0`, which includes the
    ordinary "child exited after finishing one row" path. Measured in
    worker.log at 17:26 -> 17:32: `2924469489 audio already complete on
    disk (144s) — reusing`, then six minutes later `offset_in=0.000s
    parts=0 next_part=1 of 144s` for the same video, i.e. the 144 s of audio
    that was already pulled had been thrown away and re-pulled from zero.
    Four videos repeated that cycle. Every row that finished its fetch and
    then hit any non-zero exit re-paid its whole download.
    """
    try:
        from services.archive_transcribe import _has_audio_to_resume

        if _has_audio_to_resume(entry):
            return True
    except Exception:  # noqa: BLE001 - fall through to the local rule
        pass
    try:
        for f in entry.iterdir():
            if f.name.endswith(".flac") and f.is_file() and f.stat().st_size > 0:
                return True
    except OSError:
        return True  # cannot ask: keep the bytes
    return False


def _proc_birth(pid: int) -> float:
    """The process's create time, read while it is ALIVE; 0.0 when unknowable.

    A post-mortem read of a dead pid cannot answer, so the caller captures this
    right after spawn and carries it into the sweep. (w12:pB's identity rule,
    2026-11-10: a recycled pid is a DIFFERENT process wearing an old number.)
    """
    try:
        import psutil

        return float(psutil.Process(int(pid)).create_time())
    except Exception:  # noqa: BLE001 - unknown is a legitimate answer
        return 0.0


def _sweep_child_scratch(child_pid: int, logf=None, child_born: float = 0.0) -> int:
    """Delete the job scratch the killed child (pid) left behind.

    Measured 2026-11-07 on G: — `vodrip-shards-*` held 3 104.7 MB in 5 dirs and
    `vodrip-transcribe-*` 2 048.2 MB in 22 dirs, 5 152.9 MB total. The child
    removes its own dirs in `finally`, but a PRESSURE or STALL kill (and the
    `--once` path's os._exit) skips finally by construction, so every hard kill
    leaked a whole VOD's decode (~745 MB per job).

    Ownership is read from the `.owner` marker the child writes when it creates
    the dir (`archive_transcribe._mark_scratch_owner`). It is NOT inferred from
    the directory's mtime: a dir's mtime moves only when an entry is created or
    removed, so a fetch appending to one file for half an hour leaves the parent
    frozen at creation time — which would let this sweep delete a LIVE job's
    scratch (a foreign worker can be running: VODRIP_WORKER_TAKE_OVER coexists
    with a live in-process worker). Dirs without a marker (older runs, other
    families) are left to `disk_hygiene`'s 24 h sweep. Never raises.
    """
    import tempfile

    removed = 0
    try:
        root = Path(tempfile.gettempdir())
        for pat in ("vodrip-shards-*", "vodrip-transcribe-*"):
            for entry in root.glob(pat):
                try:
                    if not entry.is_dir():
                        continue
                    marker = (entry / ".owner").read_text(encoding="ascii").strip()
                except (OSError, ValueError):
                    # ValueError covers UnicodeDecodeError: one corrupt marker on a
                    # FAT temp volume must SKIP its entry, not raise into the
                    # function-level handler and end the sweep at that entry (the
                    # whole 5 GB leak this function exists to close).
                    continue
                from services.archive_transcribe import scratch_owner_is

                if not scratch_owner_is(child_pid, marker, child_born):
                    continue
                if pat == "vodrip-transcribe-*" and _has_resumable_prefix(entry):
                    continue
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
    except Exception:
        logger.debug("worker_server: scratch sweep failed", exc_info=True)
    if removed and logf is not None:
        _log(logf, f"scratch: removed {removed} job dir(s) killed child {child_pid} left behind")
    return removed


def _terminate_child_gracefully(proc: subprocess.Popen, logf, grace_s: float = 3.0) -> Optional[int]:
    """Ask the child to stop, then kill it. The portable SIGTERM-then-kill.

    Order matters for VRAM: a graceful stop lets the child run its own
    `finally` (close_model + exit), which returns the CUDA context to the
    driver. A hard `taskkill /F` leaves the ~7 GB context to be reclaimed by
    the driver on process teardown — usually fine, but on a machine that is
    already stuttering that is the slow path we cannot afford.

    The child is spawned with CREATE_NEW_PROCESS_GROUP, so CTRL_BREAK_EVENT
    reaches it and not this supervisor. `_kill_child_tree` is the fallback and
    keeps its PID-reuse guard.
    """
    pid = proc.pid
    if proc.poll() is not None:
        return proc.returncode
    try:
        if os.name == "nt":
            os.kill(pid, signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
        _log(logf, f"pressure: asked child pid {pid} to stop (grace {grace_s:.0f}s)")
        return proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        _log(logf, f"pressure: child pid {pid} ignored the stop — killing the tree")
    except Exception as exc:  # noqa: BLE001
        _log(logf, f"pressure: graceful stop of pid {pid} raised: {exc}")
    return _kill_child_tree(proc, logf)


class _LogfHandler(logging.Handler):
    """Route a module logger into the supervisor's own timestamped log file.

    The guard's ONE metric line is worthless in a detached, windowless process
    if it goes to `logging.lastResort` (stderr) instead of worker.log — it did,
    and the line was lost on the first end-to-end run.
    """

    def __init__(self, logf) -> None:
        super().__init__()
        self.logf = logf

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _log(self.logf, record.getMessage())
        except Exception:  # noqa: BLE001
            logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)


def _logf_logger(logf) -> logging.Logger:
    lg = logging.getLogger("worker_server.pressure")
    lg.handlers.clear()
    lg.addHandler(_LogfHandler(logf))
    lg.setLevel(logging.INFO)
    lg.propagate = False
    return lg


def _await_pressure_clear(guard, logf, poll_s: float = 1.0) -> None:
    """Block the supervisor's next spawn until the machine is clear again.

    R2's "NOT auto-resume until the metric is clear for M seconds" lives in
    `PressureGuard.blocked`; this is the seam the supervisor honours it at, and
    it is a named function so a test can prove the hold instead of trusting a
    three-line while loop buried inside `main()`.
    """
    announced = False
    while guard is not None and guard.blocked:
        if not announced:
            # Once, not once per second: this can hold for minutes and a
            # per-second line would bury the breach it is reporting on.
            _log(logf, "pressure: holding the next spawn until the system is clear")
            announced = True
        time.sleep(poll_s)


def main() -> int:
    LOG_DIR.mkdir(exist_ok=True)
    if _singleton_mutex_held():
        logf = open_rotating(LOG_DIR / "worker.log")
        try:
            _log(logf, "another worker supervisor already owns the mutex — exiting")
        finally:
            logf.close()
        return 0
    log_path = LOG_DIR / "worker.log"
    logf = open_rotating(log_path)
    _log(logf, f"VOD.RIP archive worker supervisor starting (log {log_path})")
    # Wall clock, not monotonic: it is compared to source mtimes. This is the
    # generation stamp the supersede check reads below.
    generation_born = time.time()

    # First-wins guard BEFORE spawning: a fresh worker heartbeat means the
    # queue already has a live consumer (in-process or another detached
    # worker) — spawning a second would double-load the whisper model.
    # The child re-checks inside --once (belt and suspenders).
    #
    # Answered from stdlib sqlite3 first (`worker_live_cheap`): reaching
    # archive_db for this ONE row costs ~13 MB of `deps`/settings reads on top
    # of the interpreter boot (see the gate's comment for the stage-by-stage
    # measurement). None means the cheap path cannot PROVE the DB path — then,
    # and only then, pay for the slow truth.
    consumer_live = worker_live_cheap(age_s=CONSUMER_LIVE_AGE_S)
    if consumer_live is None:
        from services import archive_db  # local: keep boot light

        consumer_live = archive_db.worker_live(age_s=CONSUMER_LIVE_AGE_S)
    if consumer_live and not _takeover_requested():
        _log(logf, "archive worker already running — nothing to do.")
        logf.close()
        return 0
    if consumer_live:
        # The heartbeat says a consumer is live, but the operator says it is
        # not consuming. Say so out loud: this line is the only record that two
        # workers may now overlap on the archive.
        _log(logf, f"{_TAKEOVER_ENV} is set - taking the transcribe queue over "
                   "from a live heartbeat")

    # ONE child per supervisor. `--once` used to end the child at the first
    # idle gap; the supervisor then spawned a fresh interpreter and re-read
    # the 416.5 MB parakeet weights (1 653.6 MB with the old eager torch/
    # panns imports) for the next row. The resident mode keeps the recognizer
    # cached in _shared_models and serves every pass from the same process.
    py = sys.executable
    if getattr(sys, "frozen", False):
        # Frozen EXE cannot run `python -m`; the runtime's launcher dispatches
        # --transcribe-worker to run_worker(once=False) with the same poll
        # contract as the dev child below.
        cmd = [py, "--transcribe-worker"]
    else:
        cmd = [py, "-m", "services.archive_transcribe", "--poll-interval", "2"]

    # CREATE_NO_WINDOW IS NOT DECORATION HERE (measured 2026-11-09). With only
    # CREATE_NEW_PROCESS_GROUP the child is a CONSOLE image started from a
    # parent that owns no console, so Windows allocates one and a conhost.exe
    # appears — the owner read it as "terminal pop-up, DE NOVO" and the box's own
    # census counted the pair `python -m services.archive_transcribe` +
    # conhost.exe(11:29:27, the same second as its parent) as part of 161 console
    # hosts in 90 min. Every grandchild inherits that console too: the ffmpeg of
    # `_fetch_remote_audio` still showed one (conhost 45364, child of ffmpeg
    # 6372) even though `hidden_spawn` ORs the flag, because an inherited console
    # is not refused by it. Hide the child and the whole subtree is born hidden.
    creationflags = (
        subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if os.name == "nt"
        else 0
    )
    enc = locale.getpreferredencoding(False) or "utf-8"
    crashes = 0

    # System-pressure guard (owner, 2026-10-22: "faz o vodrip ter um lifecycle
    # que detecta stutter no sistema. caso cause, ele para imediatamente os
    # jobs de transcription"). Every other watchdog in this file judges the JOB
    # (RSS cap, stall, liveness); none judged the MACHINE. A transcribe child
    # that is legitimately working can still make the owner's game hitch, and
    # an `--once` child was measured alive 7 h holding 7.3 GB of VRAM.
    #
    # One guard for the whole supervisor run, not one per spawn: `blocked` has
    # to survive the child it just killed, otherwise the very next loop
    # iteration respawns straight back into the stutter.
    from services.system_pressure import PressureGuard, pressure_disabled

    current: dict = {"proc": None}
    pressure_kills = {"n": 0}
    pressure_guard: Optional[PressureGuard] = None

    def _on_pressure_breach(metric: str, value: float) -> None:
        # The metric line is logged by the guard itself (ONE line, naming the
        # metric). This callback only stops the job.
        pressure_kills["n"] += 1
        proc_now = current.get("proc")
        if proc_now is None or proc_now.poll() is not None:
            _log(logf, f"pressure: no live transcription child to stop ({metric})")
            return
        try:
            rc = _terminate_child_gracefully(proc_now, logf)
            _log(logf, f"pressure: transcription job pid {proc_now.pid} stopped (rc={rc})")
        except Exception:  # noqa: BLE001
            _log_exc = getattr(logf, "write", None)
            if _log_exc:
                logf.write("pressure: stopping the transcription job raised\n")
                logf.flush()

    if not pressure_disabled():
        try:
            pressure_guard = PressureGuard(
                on_breach=_on_pressure_breach, log=_logf_logger(logf)
            ).start()
            _log(
                logf,
                "pressure guard: stutter>={:.0f}ms or free VRAM<={:.0f}MB stops "
                "transcription; resume after {:.0f}s clear".format(
                    pressure_guard.stutter_limit_ms,
                    pressure_guard.free_vram_floor_mb,
                    pressure_guard.clear_seconds,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            pressure_guard = None
            _log(logf, f"pressure guard: not started: {exc}")

    try:
        # Two independent waits: one for "another consumer owns the queue",
        # one for "the queue is open but nothing was claimable". They grow for
        # different reasons and must not reset each other.
        idle_wait = EMPTY_PASS_PAUSE_S
        consumer_wait = EMPTY_PASS_PAUSE_S
        while True:
            # A machine that just stuttered must not be handed a fresh job.
            _await_pressure_clear(pressure_guard, logf)
            if _live_consumer_present() and not _takeover_requested():
                _log(
                    logf,
                    "another consumer owns the queue (live 'transcribe' "
                    f"heartbeat) — no child spawned; re-checking in {consumer_wait:.0f}s",
                )
                _sleep(consumer_wait)
                consumer_wait = min(CONSUMER_WAIT_MAX_S, consumer_wait * 2)
                continue
            consumer_wait = EMPTY_PASS_PAUSE_S
            # A boot is the expensive way to ask "is anything claimable?".
            # One indexed sqlite read answers the empty case for free, so an
            # empty queue ends the supervisor here instead of after a 1.7-3 s
            # interpreter + ASR import. SAME lifetime as before (`--once`
            # child on an empty queue exits rc=0 and
            # _should_stop_after_clean_exit ends the supervisor too); the
            # respawner is unchanged: background_server._maybe_spawn_worker
            # re-checks has_pending_jobs() on its 60 s tick, and app.py's
            # boot spawns one as well.
            if not _queue_has_open_rows():
                _log(logf, "queue empty — no open rows; not booting a child")
                return 0
            # Owner order 2026-11-24: no pause gate here. A paused
            # transcription queue still holds cheap chat rows; the child's
            # own claim (_worker_claim_mode) takes chat and refuses transcribe
            # work, so the supervisor must keep spawning children.
            done_before = _finished_job_count()
            io_before = _tree_io_bytes()
            started_at = time.monotonic()
            _log(logf, f"spawn: {' '.join(cmd)}")
            proc = hidden_spawn.Popen(
                cmd,
                cwd=str(BACKEND_DIR),
                env=_child_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding=enc,
                errors="replace",
                bufsize=1,
                # BELOW_NORMAL: this child (and every ffmpeg it pulls with) is
                # archive work and yields to the API that serves the preview
                # click — see hidden_spawn's priority block.
                creationflags=hidden_spawn.background_flags(creationflags),
            )
            threading.Thread(target=_pump, args=(proc.stdout, logf), daemon=True).start()
            _log(logf, f"child pid {proc.pid}")
            current["proc"] = proc
            kills_at_spawn = pressure_kills["n"]

            # Resource watchdog: monitor child RSS and kill if over cap
            # for 3 consecutive 60s checks.
            watchdog_stop = threading.Event()
            # io attribution rides the same stop event: it must sample while
            # the child is ALIVE (a post-mortem counter read is a dead pid).
            # The birth stamp travels with the pid: `.owner` now carries
            # `pid:create_time` and the post-kill sweep must compare IDENTITY,
            # not the number a recycled pid can wear.
            child_born = _proc_birth(proc.pid)
            io_meter = ChildIoMeter(proc.pid, watchdog_stop)
            io_meter.start()
            watchdog = threading.Thread(
                target=_resource_watchdog,
                args=(logf, proc, watchdog_stop),
                daemon=True,
                name="resource-watchdog",
            )
            watchdog.start()

            # Stall watchdog: the in-process watchdog CANNOT do this. A
            # decode that hard-deadlocks inside the native call holds the
            # GIL, so the child can neither notice nor time itself out; only
            # this parent can. It kills the wedged child, hands the job back
            # to the existing retry path, and the rc!=0 below then respawns
            # the worker so the next job runs.
            stall_watchdog = threading.Thread(
                target=_stall_watchdog,
                args=(logf, proc, watchdog_stop),
                daemon=True,
                name="stall-watchdog",
            )
            stall_watchdog.start()

            # Job-liveness reaper: the stall watchdog can only judge a child
            # it KILLS, and only for 'transcribe'. A 'chat' row that wedges
            # keeps a fresh heartbeat forever and is relaunched every 2 h
            # with attempts pinned at 0, so it never reaches max_attempts.
            # This thread judges the ROW — work marks + the child's CPU, the
            # same vocabulary the stall watchdog uses — and hands a condemned
            # row to the existing retry path. It never kills anything.
            liveness_reaper = threading.Thread(
                target=_job_liveness_reaper,
                args=(logf, proc, watchdog_stop),
                daemon=True,
                name="job-liveness-reaper",
            )
            liveness_reaper.start()

            try:
                rc = proc.wait()
            except KeyboardInterrupt:
                watchdog_stop.set()
                _log(logf, "Ctrl+C received — stopping child gracefully")
                if os.name == "nt":
                    try:
                        os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
                    except (OSError, ValueError):
                        proc.terminate()
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                _log(logf, "worker stopped")
                return 0

            watchdog_stop.set()
            current["proc"] = None
            _child_cost(logf, io_before, io_meter, started_at, rc)
            # The child's own `finally` cannot run after a hard kill, and a
            # killed transcription leaks a whole VOD's decode (~745 MB measured
            # 2026-11-07: 5 152.9 MB of orphans on G:). The dirs carry the
            # creating pid in `.owner`, so this reclaims exactly this child's
            # — see _sweep_child_scratch.
            if rc != 0:
                _sweep_child_scratch(proc.pid, logf, child_born)

            if pressure_kills["n"] > kills_at_spawn:
                # Killed by the pressure guard: a recovery, not a crash. The
                # `while pressure_guard.blocked` at the top of the loop is what
                # holds the respawn, so this branch must NOT sleep-and-continue
                # into a spawn that has already been ruled out.
                _log(
                    logf,
                    f"worker exited rc={rc} after a pressure stop — not counted as a "
                    f"crash; {pressure_kills['n']} pressure stop(s) this run",
                )
                continue

            if rc == 0:
                if _should_stop_after_clean_exit():
                    _log(logf, "worker exited cleanly (queue empty, rc=0) — not restarting")
                    return 0
                # A clean child exit is the ONLY safe boundary to swap the
                # generation: the row it claimed is committed or released, and
                # the next child inherits the current code's contract (arena
                # pin, resident model, spawn flags). Doing it mid-pass would
                # kill work; doing it never is how the 4 992.9 MiB arena
                # outlived the fix that removed it.
                stale = _newer_code(generation_born)
                if stale:
                    try:
                        _supersede_self(logf, stale)
                    except OSError:
                        logger.debug(
                            "worker_server: could not exec the new generation",
                            exc_info=True,
                        )
                        _log(logf, "could not restart the supervisor — supervising "
                                   "this generation until the next clean pass")
                # Rows are open but this pass claimed none: the cap, a gate or a
                # stale 'running' row is holding it. Not a crash — poll again.
                # Exiting here is what stopped this box's queue for 8 h on
                # 2026-10-23 (see _should_stop_after_clean_exit).
                #
                # The wait GROWS while the queue stands still and snaps back to
                # the floor the moment a pass finishes a row: the pass that
                # claimed nothing is information, and paying a full interpreter
                # boot every 30 s to re-learn it was itself the stutter.
                done_after = _finished_job_count()
                advanced = (
                    done_before is not None
                    and done_after is not None
                    and done_after > done_before
                )
                if advanced:
                    idle_wait = EMPTY_PASS_PAUSE_S
                # NAME THE GATE, not a menu of three: measured 2026-11-09, this line
                # printed 14 times in 30 min while 643 rows stood ready, and the real
                # answer was "cap=1 held by one live row" — the queue was healthy.
                try:
                    from services.archive_transcribe import claim_gate_reason

                    why = claim_gate_reason()
                except Exception as exc:  # noqa: BLE001
                    why = f"claim gate could not be read ({type(exc).__name__})"
                _log(
                    logf,
                    "worker exited rc=0 with open rows — nothing was claimable this "
                    f"pass: {why}; polling again in {idle_wait:.0f}s",
                )
                _empty_pass_pause(idle_wait)
                if not advanced:
                    idle_wait = min(IDLE_BACKOFF_MAX_S, idle_wait * 2)
                # A child that ran a whole pass without dying is evidence the
                # worker WORKS, so the next failure is not "consecutive".
                crashes = 0
                continue

            if _STALL_RECOVERED.is_set():
                # A stall we killed and released is a recovery, not a crash:
                # keep serving the queue instead of walking into the 15 min
                # give-up cooldown. Per-job max_attempts still bounds a
                # video that wedges every time.
                _STALL_RECOVERED.clear()
                _log(logf, f"worker exited rc={rc} after a recovered stall — "
                           "not counting it as a crash; respawning for the "
                           "next job")
                wait = BACKOFF_SECONDS[0]
                _log(logf, f"restarting in {wait}s...")
                time.sleep(wait)
                continue

            if _child_exit_was_a_transient_lock(log_path):
                # The DB was busy, the worker was not broken: give it back the
                # queue instead of spending one of three strikes (measured
                # 2026-11-09 — three locks in six hours ended transcription).
                _log(
                    logf,
                    f"worker exited rc={rc} after a SQLite lock — not counted as a "
                    f"crash ({crashes}/{MAX_CONSECUTIVE_CRASHES} so far); retrying",
                )
                time.sleep(BACKOFF_SECONDS[0])
                continue

            if _child_exit_was_a_termination(rc):
                # Somebody ENDED the child (debugger, Task Manager, a job
                # object, a stop button). That is not this worker failing, and
                # charging it to the crash counter is what parked the queue:
                # measured 2026-11-09, `rc=15` and `0x40010004` spent strikes
                # #1/3 and #3/3 on passes that had done nothing wrong.
                _log(
                    logf,
                    f"worker exited rc={rc} (0x{rc & 0xFFFFFFFF:08X}) — the process "
                    f"was terminated, not a crash; not counting it "
                    f"({crashes}/{MAX_CONSECUTIVE_CRASHES} so far); retrying",
                )
                time.sleep(BACKOFF_SECONDS[0])
                continue

            crashes += 1
            _log(logf, f"worker exited rc={rc} (consecutive crash #{crashes}/{MAX_CONSECUTIVE_CRASHES})")
            if crashes >= MAX_CONSECUTIVE_CRASHES:
                _log(logf, f"giving up after {crashes} consecutive crashes — inspect {log_path}")
                try:
                    from services import archive_db

                    # Cooldown marker: the background daemon skips respawn
                    # for 15 min so a crash-loop worker doesn't spawn a
                    # replacement every minute (the 'python keeps coming
                    # back at 33% CPU' treadmill).
                    archive_db.worker_heartbeat("worker-gave-up")
                except Exception:
                    logger.debug("worker_server: swallowed in a best-effort path", exc_info=True)
                return 1
            wait = BACKOFF_SECONDS[crashes - 1]
            _log(logf, f"restarting in {wait}s...")
            time.sleep(wait)
    finally:
        if pressure_guard is not None:
            pressure_guard.stop()
        logf.close()


if __name__ == "__main__":
    sys.exit(main())
