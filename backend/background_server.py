"""background_server.py — detached "slow and steady" background daemon.

When the app is CLOSED this process keeps the archive alive at low
resource cost: scheduler ingests (Twitch/Kick/YouTube metadata, chat
backfill, transcribe enqueue), live-chat capture, entity
scanning, and periodic disk hygiene + VOD retention all continue, paced
by VODRIP_BACKGROUND=1 (6-min passes, budget-1 enqueues, 2.5x chat
gaps) so the machine stays quiet no matter how long the app stays
closed. The transcribe queue keeps its own detached consumer, spawned
from the optional ASR runtime when jobs exist.
Ownership handoff is heartbeat-based, mirroring worker_server.py:
  - The app stamps 'app-activity' every 30s while it lives. As long as
    that heartbeat is fresh the app owns the background work and this
    daemon stands down (checks every TICK_S).
  - When the heartbeat goes stale (app closed/crashed) this daemon
    starts the in-process services, spawns the archive worker for any
    pending queue, and runs periodic hygiene/retention.
  - When the app comes back the services are stopped (watchdog flushes
    its sinks) and the daemon returns to watching.

First-wins guard: the machine-session mutex is checked before ANY import
(a refused spawn costs neither the service tree nor a log line), then a
fresh 'background' heartbeat means another background daemon already owns
the machine — print and exit 0 (the app spawns this at every boot and now
also skips the spawn outright when the mutex is held; only the first
instance survives).

Stdlib only at module scope: `services` is imported inside the functions
that need it, so the singleton refusal above never pays that import.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent
LOG_PATH = BACKEND_DIR / "logs" / "background.log"

# Machine-session singleton guard. MUST equal
# services.hidden_spawn.BACKGROUND_SERVER_MUTEX — the app probes that name
# before spawning so a live daemon costs no child process at all; the literal
# is duplicated here because importing `services` is exactly the cost this
# guard exists to avoid (measured 2026-11-09: 3.8 MB read, 0.14 s per refused
# spawn). test_the_background_mutex_name_matches_the_app_probe asserts it.
MUTEX_NAME = r"Local\VOD.RIP.background-server"

# App-liveness: the app stamps 'app-activity' every 30s while alive, so
# 120s without a stamp (~4 missed) means it is closed.
APP_GONE_AFTER_S = 120.0
TICK_S = 60.0
HEARTBEAT_EVERY_S = 45.0
# Disk hygiene + VOD retention cadence (the app runs these once at boot).
HYGIENE_EVERY_S = 6 * 3600.0
TAG = "background"

_log = logging.getLogger(__name__)


def _app_alive() -> bool:
    from services import archive_db

    return archive_db.worker_live(age_s=int(APP_GONE_AFTER_S), tag="app-activity")


def _maybe_spawn_worker() -> None:
    """(Re)start the detached archive worker when the queue has work and
    no worker owns it. worker_server's own first-wins guard dedupes
    against an in-process or other detached worker, so a losing spawn is
    a harmless immediate exit 0."""
    from services import archive_db, hidden_spawn

    if not archive_db.has_pending_jobs():
        return
    if archive_db.worker_live(age_s=120):
        return
    # Crash-loop cooldown: worker_server stamps 'worker-gave-up' after 3
    # consecutive crashes; don't spawn a replacement every 60s tick while
    # that marker is fresh (the 33%-CPU respawn treadmill).
    if archive_db.worker_live(age_s=900, tag="worker-gave-up"):
        return
    # A live supervisor is a fact this process can read WITHOUT spawning: its
    # named mutex. Measured 2026-11-08 on this box: this tick booted a whole
    # `worker_server.py` every ~60 s only for the child to print "another
    # worker supervisor already owns the mutex — exiting" (61 such lines in one
    # hour's log while a supervisor was alive the whole time). Every one of
    # those boots was a Python start-up plus an ASR-graph import, i.e. exactly
    # the creation-rate pressure the owner feels as a stutter. The mutex is
    # session-scoped and the kernel drops it on crash, so it cannot go stale.
    if hidden_spawn.mutex_exists(hidden_spawn.WORKER_SERVER_MUTEX):
        _log.debug("archive worker supervisor already up — not booting another")
        return
    try:
        if getattr(sys, "frozen", False):
            from services.asr_runtime import start_archive_worker

            start_archive_worker()
        else:
            hidden_spawn.Popen(
                [sys.executable, str(BACKEND_DIR / "worker_server.py")],
                # detach: the supervisor is the queue's ONLY consumer and it is
                # mutex-guarded (WORKER_SERVER_MUTEX), so it must outlive this
                # daemon. Adopted, every daemon restart closed the job and
                # killed the supervisor mid-fetch — see hidden_spawn.Popen.
                detach=True,
                cwd=str(BACKEND_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt" else 0
                ),
            )
        _log.info("spawned archive worker (queue has pending jobs)")
    except Exception:
        _log.debug("archive worker spawn failed", exc_info=True)


# --- service lifecycle (mirrors app.py lifespan; all start/stop are
# --- idempotent, so repeated ticks while the app stays closed are no-ops)

_STARTED: set[str] = set()


def _start_services() -> None:
    from services import archive_scheduler, archive_watchdog, entity_watch
    from services.preview import warm_refresher

    for name, start in (
        ("scheduler", archive_scheduler.start_archive_scheduler),
        ("watchdog", archive_watchdog.start_archive_watchdog),
        ("entity", entity_watch.start_entity_watcher),
        # The VOD-head refresher is a service like any other: it keeps the rows
        # a person can click warm while the app is closed, and its pass state is
        # on disk, so a restart resumes instead of re-sweeping. `resolve_phase`
        # off: this process serves no preview sessions, so a warm
        # `_VOD_PLAYBACK_CACHE` entry here would be spent on nobody.
        ("vod-refresh", lambda: warm_refresher.start(resolve_phase=False)),
    ):
        if name in _STARTED:
            continue
        try:
            start()
            _STARTED.add(name)
        except Exception:
            _log.debug("%s start failed", name, exc_info=True)
    if _STARTED:
        _log.info("background services running: %s", ", ".join(sorted(_STARTED)))


def _stop_services() -> None:
    from services import archive_scheduler, archive_watchdog, entity_watch
    from services.preview import warm_refresher

    for name, stop in (
        ("scheduler", archive_scheduler.stop_archive_scheduler),
        ("watchdog", archive_watchdog.stop_archive_watchdog),
        ("entity", entity_watch.stop_entity_watcher),
        ("vod-refresh", warm_refresher.stop),
    ):
        if name not in _STARTED:
            continue
        try:
            stop()
        except Exception:
            _log.debug("%s stop failed", name, exc_info=True)
    if _STARTED:
        _log.info("background services stopped")
    _STARTED.clear()


def _io_snapshot() -> tuple[float, float] | None:
    """(read_bytes, write_bytes) for this process, or None when unmeasurable."""
    try:
        import psutil  # noqa: PLC0415 - optional dependency at runtime

        io = psutil.Process().io_counters()
        return float(io.read_bytes), float(io.write_bytes)
    except Exception:  # noqa: BLE001 - a counter must never break the daemon
        return None


def _measured_pass(name: str, fn) -> None:
    """Run one periodic pass and LOG what it cost, in bytes and seconds.

    The watcher DM of 2026-11-08 named this daemon as a 9.8 MB/s producer and
    asked for the file:line that produced it. Nothing in the log could answer:
    the passes were silent. A burst that cannot name its own pass is unfixable,
    so every pass now states its wall time and its own read/write delta — the
    next DM is answered by a log line instead of a guess.
    """
    before = _io_snapshot()
    started = time.monotonic()
    try:
        fn()
    finally:
        elapsed = time.monotonic() - started
        after = _io_snapshot()
        if before is None or after is None:
            _log.info("pass %s: %.1fs (io CANNOT-MEASURE)", name, elapsed)
        else:
            read_mb = (after[0] - before[0]) / 1e6
            write_mb = (after[1] - before[1]) / 1e6
            _log.info(
                "pass %s: %.1fs read +%.1f MB write +%.1f MB (%.2f MB/s combined)",
                name, elapsed, read_mb, write_mb,
                (read_mb + write_mb) / elapsed if elapsed > 0 else 0.0,
            )


def _run_hygiene() -> None:
    """Periodic disk hygiene + VOD retention (mirror of the app's
    boot-maintenance daemon; best-effort, never fatal)."""
    try:
        from services.disk_hygiene import run_startup_hygiene

        run_startup_hygiene()
    except Exception:
        _log.debug("hygiene failed", exc_info=True)
    try:
        from services.archive_retention import enforce_archive_vod_retention

        stats = enforce_archive_vod_retention()
        if stats.get("deleted_files"):
            _log.info(
                "retention: removed %d video file(s), cleared %d row(s)",
                stats.get("deleted_files"),
                stats.get("cleared_rows"),
            )
    except Exception:
        _log.debug("retention failed", exc_info=True)


_MUTEX_HANDLE = None  # keeps the named mutex object ALIVE for this process


def _singleton_mutex_held(name: str = MUTEX_NAME) -> bool:
    """True when another background daemon holds the machine-session mutex.

    Same rationale as worker_server: the heartbeat guard is DB-scoped and
    tests isolate on scratch DBs, so daemons pile up across trees/processes
    (observed 30+ instances). Named mutex is session-scoped; the kernel
    releases the handle on exit/crash.

    MEASURED 2026-11-09 (stutter DMs dm-0301186701 / dm-14b5cf2e, io 8.7-9.7 MB/s
    with `creation` in the signal set): this guard did NOT refuse anything. Two
    separate defects, both silent:

    1. `kernel32.GetLastError()` read through a plain `ctypes.windll` handle does
       not reliably report CreateMutexW's result — ctypes calls Win32 itself, and
       the last-error slot it reads is not the one the API sets here. The ONLY
       correct read is a WinDLL loaded with `use_last_error=True` plus
       `ctypes.get_last_error()`.
    2. The returned handle was DISCARDED. CPython then closes it, the named
       object loses its last handle the moment this function returns, and every
       later spawn sees "no owner" — so even a working error check would have
       found nothing. The handle is now held at module scope for the process
       lifetime.

    Cost of the bug, measured: a losing spawn paid the FULL app import —
    `py -3 background_server.py` exited 0 in 3 488 ms and printed the app's own
    import banner ("cobalt-canon: ok"), and background.log shows ten
    "background daemon starting" lines in one minute, one per dev reload."""
    global _MUTEX_HANDLE
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR,
        ]
        _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, name)
        return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def main() -> int:
    # Singleton guard FIRST — before any `services` import and before the log
    # file is opened. A refused spawn (the app boots on every dev reload) must
    # be a few-millisecond, near-zero-IO exit; the whole service tree used to
    # be imported ahead of this check (measured 2026-11-09: 3.8 MB read and
    # 0.14 s per refused spawn, up to ~4 s when the yt-dlp guard chain fires).
    if _singleton_mutex_held():
        return 0  # another daemon owns the machine — dedupe, don't stack

    from services import archive_db

    (BACKEND_DIR / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(
                str(LOG_PATH), maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
            ),
        ],
    )
    _log.info("background daemon starting (log %s)", LOG_PATH)

    # First-wins guard BEFORE starting anything: another background daemon
    # (e.g. from the previous app session, still alive) owns the machine.
    # A guard failure (SQLite lock contention) must never let this process
    # run unguarded — exit 1; the app's next boot respawns it.
    try:
        if archive_db.worker_live(age_s=90, tag=TAG):
            _log.info("background daemon already running — nothing to do.")
            return 0
    except Exception:
        _log.warning(
            "first-wins guard failed — exiting instead of running unguarded",
            exc_info=True,
        )
        return 1

    # Quiet pacing for every pass/enqueue/child this process starts. Read
    # per-pass by the scheduler and per-interval by the transcribe child.
    os.environ["VODRIP_BACKGROUND"] = "1"

    stop = threading.Event()

    def _heartbeat() -> None:
        while not stop.wait(HEARTBEAT_EVERY_S):
            try:
                archive_db.worker_heartbeat(TAG, pid=os.getpid())
            except Exception:
                _log.debug("heartbeat failed", exc_info=True)

    threading.Thread(target=_heartbeat, daemon=True, name="background-hb").start()
    _log.info("background daemon watching (will take over when app closes)")

    last_hygiene = time.monotonic()
    try:
        while True:
            # First-wins is only checked at start; a replacement daemon that
            # won the guard later (heartbeat aged out) must make the loser
            # exit instead of piling up (41 duplicates observed). Exit 0
            # whenever a DIFFERENT process owns the live heartbeat.
            try:
                owner = archive_db.worker_heartbeat_owner(TAG, age_s=90)
                if owner is not None and owner != os.getpid():
                    _log.info("another background daemon took over — exiting.")
                    return 0
            except Exception:
                _log.debug("take-over check failed", exc_info=True)
            # A test/CLI scratch DB that vanished means the harness that
            # spawned this daemon is gone — never outlive it (spawned with
            # a per-test scratch DB, the guard is invisible between them).
            scratch = os.environ.get("VODRIP_ARCHIVE_DB", "").strip()
            if scratch and not Path(scratch).exists():
                _log.info("scratch DB removed — exiting.")
                return 0
            if _app_alive():
                _stop_services()
                time.sleep(TICK_S)
                continue
            # The detached scheduler keeps ingesting YouTube with the app
            # closed; that needs PO tokens, and the POT server is now a
            # detached orphan that outlives the app. Ping-first + respawn,
            # so this is a no-op while a live POT answers on 4416.
            try:
                from services import youtube_pot_service

                youtube_pot_service.ensure_pot_server_started()
            except Exception:
                _log.debug("POT ensure failed", exc_info=True)
            _start_services()
            _maybe_spawn_worker()
            if time.monotonic() - last_hygiene >= HYGIENE_EVERY_S:
                _measured_pass("hygiene+retention", _run_hygiene)
                last_hygiene = time.monotonic()
            time.sleep(TICK_S)
    except KeyboardInterrupt:
        logger.debug("background_server: swallowed in a best-effort path", exc_info=True)
    finally:
        stop.set()
        _stop_services()
        _log.info("background daemon stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
