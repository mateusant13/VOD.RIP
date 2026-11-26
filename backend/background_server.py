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

Cost ceiling (dm-be32044fbc66a01cb275): taking over starts ONE service's first
pass per tick and none while this process is above `WRITE_CEILING_MBPS`, and
every tick logs its own io rate plus what it spawned. See the MEASURED block
above those constants.
"""
from __future__ import annotations

import logging
import socket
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

# --- the daemon's own cost ceiling (dm-be32044fbc66a01cb275) ----------------
# MEASURED 2026-11-09, this box: one takeover tick started all four services at
# once and this process then wrote 21.3 MB/s in the DM's window (11:41 local)
# and 66.2 MB/s at 14:45:58Z — read+write, `I:/!watcher/logs/history.jsonl` rows
# for pid 20420 — with disk at 49.4 ms/op, i.e. the owner's stutter. The archive
# scheduler already declares 4 MB/s for itself
# (`archive_scheduler._OWN_WRITE_CEILING_MBPS`) but that number was never true
# for the PROCESS: the other three services write beside it.
#
# The cap: ONE service's first pass may begin per 60 s tick, and the next start
# waits while this process is still above the same 4 MB/s. Four services are up
# within four ticks and no two of them begin a full pass in the same window.
# Urgency order, not alphabet: live-chat capture loses data when it starts late,
# a warm cache does not.
#
# The trade, stated: an app outage shorter than ~4 ticks now runs fewer passes
# than before. That is the design ("slow and steady"), and the work that must
# not wait does not: `_maybe_spawn_worker` is NOT behind this gate, so the
# archive queue's only consumer still starts on the first takeover tick.
WRITE_CEILING_MBPS = 4.0
SERVICES_PER_TICK = 1
_SERVICE_ORDER = ("watchdog", "scheduler", "entity", "vod-refresh")
_last_io_sample: tuple[float, float] | None = None
_last_ops_sample: tuple[float, float] | None = None  # (monotonic_s, read+write OPERATIONS)

_log = logging.getLogger(__name__)


def _api_port_listening() -> bool:
    """True when SOMETHING accepts a TCP connection on the API port.

    A SUSPENDED APP IS ALIVE, and the heartbeat cannot say so. MEASURED
    2026-11-11: the owner was gaming, the governor suspended `run.py`, its
    `app-activity` stamp went 630 s stale, and this daemon - whose whole job is
    "take over when the app is closed" - started the full service tree (live
    chat sinks for every warmed channel, the warm pass, the worker hand-off) on
    a box that was already at 82 % commit. That is the shape the watcher then
    reported as a stutter from THIS tree (dm-04c2ace6, dm-93840af4: 31 773 and
    118 219 ops/s at ~0 KB/op).

    A CONNECT IS NOT A PRESENCE TEST HERE - MEASURED on the suspended API
    (2026-11-11): the socket was LISTENING on :7897 and `create_connection`
    timed out, because a suspended process never pulls from its backlog. The
    kernel's own LISTEN table still names the owner, and reading it costs one
    `GetExtendedTcpTable` call (~1-3 ms) per tick, which is nothing against a
    60 s period.
    """
    port = int(os.environ.get("PORT", "7897"))
    try:
        import psutil

        for conn in psutil.net_connections(kind="inet"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port:
                return True
        return False
    except Exception:  # noqa: BLE001 - a probe must never break the daemon
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            return False


def _app_alive() -> bool:
    """True when the desktop app is present, fresh heartbeat OR open port.

    The heartbeat alone is a 120 s record, and a suspended process stops
    writing it while staying perfectly alive: the daemon must not read "no
    beat" as "the user closed the app" and start the machine-heavy takeover on
    a box the owner is using for something else.
    """
    from services import archive_db

    if archive_db.worker_live(age_s=int(APP_GONE_AFTER_S), tag="app-activity"):
        return True
    owner = archive_db.worker_heartbeat_owner("app-activity", age_s=int(APP_GONE_AFTER_S))
    if owner is not None and _pid_running(owner):
        return True
    return _api_port_listening()


def _pid_running(pid: int) -> bool:
    """A suspended process still counts as running - that is the whole point."""
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - a probe must never break the daemon
        return False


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
                creationflags=hidden_spawn.background_flags(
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


def _start_services() -> int:
    """Begin at most ``SERVICES_PER_TICK`` not-yet-started service passes.

    Returns how many began. The whole set is still started — four services,
    four ticks — but no two of them begin their first (full, disk-writing) pass
    in the same window, and a tick that finds this process above
    ``WRITE_CEILING_MBPS`` begins nothing and retries next tick. See the
    MEASURED block above the constants: 21.3 MB/s in the DM's window and 66.2
    MB/s at 14:45:58Z came from four passes starting at the same instant.
    """
    from services import archive_scheduler, archive_watchdog, entity_watch
    from services.preview import warm_refresher

    starters = {
        # Live-chat capture is the only service here that LOSES data when it
        # starts late (a stream's chat is gone once it ends); the others are
        # idempotent, so the order is urgency and watchdog goes first.
        "watchdog": archive_watchdog.start_archive_watchdog,
        "scheduler": archive_scheduler.start_archive_scheduler,
        "entity": entity_watch.start_entity_watcher,
        # The VOD-head refresher is a service like any other: it keeps the rows
        # a person can click warm while the app is closed, and its pass state is
        # on disk, so a restart resumes instead of re-sweeping. `resolve_phase`
        # off: this process serves no preview sessions, so a warm
        # `_VOD_PLAYBACK_CACHE` entry here would be spent on nobody.
        "vod-refresh": lambda: warm_refresher.start(resolve_phase=False),
    }
    rate = _io_rate_mbps()
    if rate is not None and rate > WRITE_CEILING_MBPS:
        _log.info(
            "takeover paced: this tree is at %.1f MB/s (ceiling %.1f MB/s) — "
            "no service pass begins this tick",
            rate, WRITE_CEILING_MBPS,
        )
        return 0
    began = 0
    for name in _SERVICE_ORDER:
        if began >= SERVICES_PER_TICK:
            break
        if name in _STARTED:
            continue
        try:
            starters[name]()
            _STARTED.add(name)
            began += 1
        except Exception:
            _log.debug("%s start failed", name, exc_info=True)
    if began:
        _log.info("background services running: %s", ", ".join(sorted(_STARTED)))
    return began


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


def _io_ops_snapshot() -> tuple[float, float] | None:
    """(read_ops, write_ops) for this process, or None when unmeasurable.

    BYTES ALONE CANNOT SEE A STAT STORM. The watcher DM of 2026-11-11 named this
    tree at `io 0.2MB/s at 31773.1 ops/s` - 0 KB/op, 48.4 ms disk latency per
    op - and nothing in this daemon's log could confirm or deny it, because the
    tick and the pass lines report MB/s only. A hundred thousand `stat` calls
    read as 0.0 MB/s and look idle. Ops are the second axis of the same
    measurement and they cost one `io_counters()` read.
    """
    try:
        import psutil  # noqa: PLC0415 - optional dependency at runtime

        io = psutil.Process().io_counters()
        return float(io.read_count), float(io.write_count)
    except Exception:  # noqa: BLE001 - a counter must never break the daemon
        return None


def _tree_io_snapshot() -> tuple[float, float, float, float, int] | None:
    """(read_bytes, write_bytes, read_ops, write_ops, procs) for this tree.

    The TREE, not the daemon: this process plus every descendant. MEASURED
    2026-11-24 (stutter dm-3cc029bfa21bcc9640f7): the watcher named this tree at
    io 16.3 MB/s (5541 ops/s, 32/82 ticks at or above 20 MB/s) while this
    daemon's own tick log printed `io 0.0 MB/s` for every one of those minutes —
    because the counters read `psutil.Process()` alone. The cost sat two levels
    down, in `worker_server` -> `archive_transcribe --once` -> `ffmpeg
    -readrate 12`: ffmpeg held 874 MB read + 876 MB written over 6 min, and the
    child's 1 653.6 MB first-inference load (see
    `archive_transcribe.CHILD_FIRST_INFERENCE_READ_MB`) is the burst the gate
    exists to sequence. An instrument that cannot see the member that produced
    the pressure cannot pace it.

    One psutil read per 60 s tick covers the whole tree. A child that exits
    takes its counters with it, so the total can go DOWN between samples; the
    rate functions floor that at 0 instead of reporting a negative burst.
    """
    try:
        import psutil  # noqa: PLC0415 - optional dependency at runtime

        me = psutil.Process()
        tree = [me] + me.children(recursive=True)
        read_b = write_b = read_ops = write_ops = 0.0
        counted = 0
        for proc in tree:
            try:
                io = proc.io_counters()
            except Exception:  # noqa: BLE001 - a vanished child is not an error
                continue
            read_b += float(io.read_bytes)
            write_b += float(io.write_bytes)
            read_ops += float(io.read_count)
            write_ops += float(io.write_count)
            counted += 1
        return read_b, write_b, read_ops, write_ops, counted
    except Exception:  # noqa: BLE001 - a counter must never break the daemon
        return None


def _io_rate_mbps() -> float | None:
    """The TREE's combined read+write rate since the previous call, in MB/s.

    The number the takeover cap is enforced against and the number the per-tick
    line prints. None on the first call (no baseline) or when psutil is absent
    — an unmeasurable host must never read as "quiet" and it must never block
    the takeover either, so None means "no ceiling decision this tick".
    """
    global _last_io_sample
    now = time.monotonic()
    snap = _tree_io_snapshot()
    if snap is None:
        return None
    total = snap[0] + snap[1]
    prev = _last_io_sample
    _last_io_sample = (now, total)
    if prev is None or now <= prev[0]:
        return None
    return max(0.0, total - prev[1]) / 1e6 / (now - prev[0])


def _io_ops_rate() -> float | None:
    """The TREE's combined read+write OPERATIONS per second since last call."""
    global _last_ops_sample
    now = time.monotonic()
    snap = _tree_io_snapshot()
    if snap is None:
        return None
    total = snap[2] + snap[3]
    prev = _last_ops_sample
    _last_ops_sample = (now, total)
    if prev is None or now <= prev[0]:
        return None
    return max(0.0, total - prev[1]) / (now - prev[0])


def _log_tick_cost() -> None:
    """One line per tick: this TREE's io rate and what it spawned.

    Both halves exist because a stutter DM quotes numbers that are NOT scoped to
    this tree (`creation` is box-wide) while the tree's own cost has to be
    readable somewhere. The spawn counter is `hidden_spawn.spawn_counts()`, reset
    every tick so the line is a window, not a lifetime total.

    The rate is tree-scoped and the line says how many processes it summed: the
    2026-11-24 DM (16.3 MB/s, 5 541 ops/s) named this tree while every tick of
    the same hours printed `0.0 MB/s`, because the daemon measured itself alone
    and the cost was in `worker_server` -> `archive_transcribe` -> `ffmpeg`.
    """
    try:
        from services import hidden_spawn

        counts = hidden_spawn.spawn_counts()
        hidden_spawn.reset_spawn_counts()
    except Exception:  # noqa: BLE001 - a counter must never break the daemon
        counts = {}
    rate = _io_rate_mbps()
    ops = _io_ops_rate()
    snap = _tree_io_snapshot()
    procs = "proc(s) CANNOT-MEASURE" if snap is None else f"{snap[4]} proc(s)"
    _log.info(
        "tick: io %s over %s %s, spawns %s",
        "CANNOT-MEASURE" if rate is None else f"{rate:.1f} MB/s (ceiling {WRITE_CEILING_MBPS:.1f})",
        procs,
        "ops CANNOT-MEASURE" if ops is None else f"at {ops:.1f} ops/s",
        counts or "none",
    )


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
            ops_before = _io_ops_snapshot()
            _log.info(
                "pass %s: %.1fs read +%.1f MB write +%.1f MB (%.2f MB/s combined)",
                name, elapsed, read_mb, write_mb,
                (read_mb + write_mb) / elapsed if elapsed > 0 else 0.0,
            )
            ops_after = _io_ops_snapshot()
            if ops_before is not None and ops_after is not None:
                dop = (ops_after[0] + ops_after[1]) - (ops_before[0] + ops_before[1])
                _log.info(
                    "pass %s: %+.0f io operations (%.0f ops/s, %.2f KB per op)",
                    name, dop, dop / elapsed if elapsed > 0 else 0.0,
                    ((read_mb + write_mb) * 1024 / dop) if dop > 0 else 0.0,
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


def _heartbeat_writer_is_alive(tag: str = TAG) -> bool:
    """True when the pid that wrote *tag*'s newest heartbeat is still running.

    A heartbeat is a RECORD, never a liveness test: the writer can be killed
    between its 45 s beats and the row keeps claiming the machine for up to the
    90 s guard window. The row carries the writer's pid, and `psutil.pid_exists`
    is the only honest answer to "is that still a process". No pid, an
    unreadable table, or a psutil failure falls back to True — the caller's own
    heartbeat age check has already passed, and a guard must not let a second
    daemon run on a guess.
    """
    try:
        import psutil

        from services import archive_db

        rows = archive_db.query(
            "SELECT pid FROM worker_heartbeats WHERE tag = ? "
            "ORDER BY at DESC LIMIT 1",
            (tag,),
        )
        pid = int(rows[0]["pid"]) if rows and rows[0]["pid"] is not None else 0
        return psutil.pid_exists(pid) if pid > 0 else True
    except Exception:
        return True


def _tick_once(last_hygiene: float) -> float:
    """One takeover decision: stop, or run the service tree for this tick.

    FACTORED OUT OF `main` SO IT CAN BE CHECKED. The decision is the expensive
    half of this daemon - `_start_services` brings up live chat capture for every
    warmed channel - and before this split the only way to observe it was to run
    the daemon on the real machine for a minute. Returns the (possibly advanced)
    hygiene clock so the caller keeps its cadence.
    """
    if _app_alive():
        _stop_services()
        _log_tick_cost()
        return last_hygiene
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
    _log_tick_cost()
    return last_hygiene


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
    # The heartbeat ALONE is not liveness, and treating it as if it were cost
    # this daemon its own restart (measured 2026-11-09 15:07-15:09Z): pid 20420
    # was killed at 15:07:47 with its last `background` beat at 15:07:34, so for
    # the next 90 s every relaunch printed "already running — nothing to do"
    # and exited 0. The row carries the pid it was written by, and a dead pid is
    # a fact the kernel answers: only a LIVE writer owns the machine.
    try:
        if archive_db.worker_live(age_s=90, tag=TAG) and _heartbeat_writer_is_alive(TAG):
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
            except Exception as exc:
                # A dropped beat is not cosmetic: `worker_live(age_s=90)` is what
                # tells the next app boot that this daemon is alive, and once the
                # 90 s window lapses the boot spawns a duplicate (2026-11-09).
                _log.warning(
                    "background heartbeat write failed — this daemon stops proving "
                    "liveness in 90 s, so the next app boot may spawn a duplicate "
                    "daemon: %s: %s",
                    type(exc).__name__, exc,
                )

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
            last_hygiene = _tick_once(last_hygiene)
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
