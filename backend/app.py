"""
VOD.RIP — FastAPI application factory.

Assembles the app, mounts static files, includes all routers, and provides
the dev ``__main__`` entry point.
"""

from services import ytdlp_env  # noqa: F401 - import order before yt-dlp
# Installs the process-wide shared TLS context: any urllib.request.urlopen /
# http.client.HTTPSConnection in the app would otherwise build a fresh context
# per call and re-enumerate the Windows certificate store with the GIL held
# (measured 2026-10-26: a multi-second stall with no Python frame and no
# faulthandler output). Import for the side effect, before anything can fetch.
from services import http_opener  # noqa: F401
from services import hidden_spawn
from services import inflight as services_inflight
from services.ytdlp_guard import assert_ytdlp_safe

import asyncio
import gzip
import logging
import os
import hashlib
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from deps import settings_mgr, download_mgr
from routers import (
    ai,
    archive,
    channels,
    cookie_bridge,
    disk,
    downloads,
    entities,
    gallery,
    info,
    live,
    preview,
    previews,
    research,
    settings,
    subtitles,
    system,
    twitch_clips,
    user_events,
)

logger = logging.getLogger(__name__)


# At-most-once-per-boot guard for the startup chat dedupe (see lifespan).
_chat_dedupe_done = False

# One "warm skipped" announcement per process, not one per warm entry point.
_warm_skip_announced = False


def _no_daemons_warm_skip() -> bool:
    """One gate for every boot-time network warm under VODRIP_NO_DAEMONS=1.

    The flag is documented as "tests: never leak orphaned daemons" (see
    ``_spawn_detached_worker``). Every warm entry point below fans out yt-dlp
    extracts whose JS challenge solvers run as node/deno/bun children, so a
    daemon-free test boot must skip all of them. Flag-off returns False
    without touching anything, so the normal boot path is unchanged.
    """
    global _warm_skip_announced
    if os.environ.get("VODRIP_NO_DAEMONS") != "1":
        return False
    if not _warm_skip_announced:
        _warm_skip_announced = True
        # warning level: plain uvicorn --log-level info leaves this logger
        # without a handler, so only WARNING+ reaches the boot log. The
        # owner's run.py basicConfig shows INFO lines too.
        logger.warning("warm skipped (VODRIP_NO_DAEMONS=1): no network warm or background ingest")
    return True

# Defer the chat dedupe past the startup click burst: a pass over the live
# archive is minutes of reads (see _boot_maintenance) and the app must be
# instant in the first seconds after a restart, which is exactly when it runs.
# One loop-beat tick per second. The listener watchdog probes for 12 s, so a
# beat at 1 Hz is far finer than the question it answers ("did the loop move
# while the probe waited?") and costs one dict write per second.
_LOOP_BEAT_INTERVAL_SEC = 1.0

_CHAT_DEDUPE_DELAY_SEC = 300.0

# Heavy boot work (live warm, yt warm, embed backfill, ASR worker boot)
# waits this long after lifespan start so the API serves in ~2-3s and the
# first Vite/UI window stays uncontended.
_BOOT_WARM_GRACE_SEC = float(os.environ.get("VODRIP_BOOT_WARM_GRACE", "8"))

# The archive scheduler's FIRST pass is not warm-up work: it walks every saved
# channel with yt-dlp (Twitch GQL + YouTube extraction + chat backfill + a
# transcribe top-up), and it holds the GIL in bursts for minutes. It used to
# start after _BOOT_WARM_GRACE_SEC (8 s), i.e. in the same window the owner
# opens the app - measured 2026-10-20: ingest began 20 s after boot while the
# page was loading, /api/health went silent for 71 s and the supervisor
# restarted the API under the open page, which then sat there with no channels
# and no settings because every /api call had returned 500.
#
# 150 s buys the open-and-look window. Nothing is lost: a channel add still
# kicks a pass immediately (kick_scheduler_pass), and the cadence after the
# first pass is unchanged. Set VODRIP_ARCHIVE_FIRST_PASS_DELAY=0 to restore the
# old immediate pass.
_ARCHIVE_FIRST_PASS_DELAY_SEC = float(
    os.environ.get("VODRIP_ARCHIVE_FIRST_PASS_DELAY", "150")
)
# The live-status warm waits much less: its burst must finish before the
# user's first Channels-tab poll so the LIVE badges paint on the first
# round-trip. It fires at lifespan start (before uvicorn accepts requests),
# so the burst pool registers its futures in _LIVE_REFRESH_INFLIGHT first and
# the frontend's first polls dedupe onto the burst instead of the slow
# steady-state pool. A grace >0 loses that race (polls win, burst no-ops) -
# keep 0 unless the boot burst must yield to something else.
_LIVE_WARM_GRACE_SEC = float(os.environ.get("VODRIP_LIVE_WARM_GRACE", "0"))

# Semantic-embedding backfill: pure maintenance with no user-visible deadline,
# and the single heaviest thing a boot could start. It reads the whole
# `transcripts` table to build its work queue (LEFT JOIN against
# transcript_embeddings) and then runs the ONNX model over the batches.
# Measured 2026-10-20 with py-spy while the owner was clicking: the backfill
# held the GIL inside `archive_db.query` at the same moment a preview POST that
# did no work took 2.5 s. 300 s puts it past the open-and-look window, and each
# bounded pass then waits for the owner to be quiet before reading the next
# queue slice. Set VODRIP_EMBED_BACKFILL_DELAY=0 to restore the old start.
_EMBED_BACKFILL_FIRST_PASS_DELAY_SEC = float(
    os.environ.get("VODRIP_EMBED_BACKFILL_DELAY", "300")
)
# One pass reads at most this many rows. Unbounded, the queue for a
# multi-million-segment archive is materialised as Python objects before the
# first embed - a stall measured in tens of seconds, all of it in the click
# window. The queue is recomputed per pass, so a small cap loses nothing.
_EMBED_BACKFILL_PASS_SEGMENTS = int(
    os.environ.get("VODRIP_EMBED_BACKFILL_PASS", "4000")
)
_archive_worker_started = False

try:
    from services._version import __version__
except ImportError:
    __version__ = "0.0.0"


def _detached_launcher_cmd(script: Path) -> list[str]:
    """Windows two-stage orphan launcher: `python -c <launcher> <script>`.

    The launcher Popen()s the script with CREATE_NEW_PROCESS_GROUP |
    CREATE_NO_WINDOW and exits immediately, orphaning it (stale parent PID
    → tree-walk kills like dev-all's taskkill /T never reach the daemon).
    """
    launcher = (
        "import subprocess, sys\n"
        "si = subprocess.STARTUPINFO()\n"
        "si.dwFlags |= subprocess.STARTF_USESHOWWINDOW\n"
        "si.wShowWindow = subprocess.SW_HIDE\n"
        "subprocess.Popen([sys.executable] + sys.argv[1:], cwd=%r,"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL, startupinfo=si,"
        " creationflags=subprocess.CREATE_NEW_PROCESS_GROUP"
        " | subprocess.CREATE_NO_WINDOW, close_fds=True)\n"
    ) % str(Path(__file__).resolve().parent)
    return [sys.executable, "-c", launcher, str(script)]


def _spawn_detached_worker() -> Optional[int]:
    """Spawn the detached supervised archive worker (worker_server.py).

    Two intentionally different orphan/hard-kill stories:

    * Source/dev tree — the worker must survive even a hard kill of the
      whole app process tree (taskkill /T), so on Windows it is spawned
      through a short-lived launcher: the launcher Popen()s worker_server.py
      and exits immediately, orphaning it (its parent pid goes stale, so
      tree-walk kills never reach it). POSIX uses start_new_session()
      (setsid) for the same effect.

    * Frozen app — the base EXE no longer contains the ASR worker. The
      optional versioned runtime owns an independent process tree, so we
      spawn VOD-RIP-ASR.exe --archive-worker directly. A hard kill of the
      base app tree therefore DOES take the worker down with it — the old
      orphaning launcher was removed with the split. This is a deliberate,
      documented tradeoff: archive jobs are crash-safe (SQLite stale-window
      reclaim in worker_server / archive_transcribe), and the heartbeat-based
      respawn policy below recovers the worker without losing queued work:
        - while the app runs, the _watch_detached_worker watchdog in
          _boot_archive_worker respawns it when its heartbeat goes stale;
        - when the app is closed, the detached background daemon's
          _maybe_spawn_worker (background_server.py) restarts it on its tick
          as long as the queue has pending jobs.
      Normal close needs no action: the worker simply outlives the app and
      keeps draining (worker_server's own respawn loop covers child crashes).
      First-wins mutex + heartbeat guard make any duplicate spawn a harmless
      immediate exit 0, so the respawn policy cannot double-start a worker.

    Returns a child pid (the launcher's), or None when the spawn failed
    (source builds fall back to the in-process worker; frozen builds leave
    jobs queued until an explicit ASR request installs the runtime).

    ``detach=True`` is NOT optional here. Without it `hidden_spawn.Popen`
    adopts the launcher into this process's kill-on-close job object, and
    Windows gives the launcher's children the same membership — so the
    supervisor and its archive_transcribe child die whenever the app process
    goes away (a dev reload, a closed window). Measured 2026-11-09:
    `IsProcessInJob(supervisor pid 18732)` and its child 53004 both answered
    True while the app held no other job, and every reload in
    tmp/devall-detached.log was followed by "released 1 'running' row(s)
    whose owning process is gone" — a job killed mid-transcription.
    """
    if os.environ.get("VODRIP_NO_DAEMONS") == "1":
        return None  # tests: never leak orphaned daemons on a user's box
    # A live supervisor is a fact this process can read WITHOUT spawning: its
    # machine-session mutex (dropped by the kernel on death, so it cannot go
    # stale). Every app reload used to pay a full interpreter + service-tree
    # boot only for the child to exit at its own first-wins guard.
    if hidden_spawn.mutex_exists(hidden_spawn.WORKER_SERVER_MUTEX):
        logger.debug("archive worker supervisor already owns the machine — not spawning")
        return None
    backend_dir = Path(__file__).resolve().parent
    if getattr(sys, "frozen", False):
        # The base executable no longer contains the ASR worker. The optional
        # versioned runtime is installed on first ASR use and owns its process
        # tree independently from the GUI/API process.
        try:
            from services.asr_runtime import runtime_executable, runtime_available

            if not runtime_available():
                return None
            worker_exe = runtime_executable()
            proc = hidden_spawn.Popen(
                [str(worker_exe), "--archive-worker"],
                detach=True,
                cwd=str(worker_exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=hidden_spawn.background_flags(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                ),
            )
        except Exception:
            logger.debug("detached ASR worker spawn failed", exc_info=True)
            return None
        return proc.pid
    if os.name == "nt":
        try:
            proc = hidden_spawn.Popen(
                _detached_launcher_cmd(backend_dir / "worker_server.py"),
                detach=True,
                cwd=str(backend_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=hidden_spawn.background_flags(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                ),
            )
        except Exception:
            logger.debug("detached worker spawn failed", exc_info=True)
            return None
        return proc.pid
    try:
        proc = hidden_spawn.Popen(
            [sys.executable, str(backend_dir / "worker_server.py")],
            detach=True,
            cwd=str(backend_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        logger.debug("detached worker spawn failed", exc_info=True)
        return None
    return proc.pid


def _detached_supervisor_alive() -> bool:
    """True when a worker supervisor owns the machine-session mutex.

    The kernel object is the ONE liveness fact a reload cannot fake: it is
    created by worker_server.main (the frozen runtime runs the same main) and
    dropped by the kernel when that process dies, so it cannot go stale the
    way a heartbeat can. Measured 2026-11-09 12:56:50Z: the heartbeat-based
    watchdog declared the detached worker gone and started an in-process
    consumer while supervisor pid 48556 was alive and polling (worker.log
    09:56:31 -> 09:58:01 "another consumer owns the queue"); the next reload
    killed that in-process consumer mid-job and orphaned
    transcribe-twitch-2913537299 at progress 0.115.
    """
    return hidden_spawn.mutex_exists(hidden_spawn.WORKER_SERVER_MUTEX)


def _worker_boot_route(
    *, spawned_pid: Optional[int], supervisor_alive: bool, daemons_disabled: bool = False
) -> str:
    """Who consumes the archive queue on this boot: 'detached', 'inprocess' or 'skipped'.

    'detached' when a supervisor exists — spawned now (``spawned_pid``) or
    already alive (``supervisor_alive``, its mutex). 'inprocess' ONLY when
    neither holds, so exactly one consumer ever owns the queue and a reload
    can never orphan the row the other one was working on.

    'skipped' when ``VODRIP_NO_DAEMONS=1``: the flag says "no daemons", and a
    consumer living inside the API is one. MEASURED 2026-11-24: the spawn
    honours the flag and returns None, so without this case the route fell
    through to 'inprocess' — the "daemon-free" stack still ran three
    transcribe/download threads plus two ffmpeg children, 8.9 % of one core
    and 10.3 MB written in 45 idle seconds.
    """
    if daemons_disabled:
        return "skipped"
    return "detached" if (spawned_pid is not None or supervisor_alive) else "inprocess"


def _spawn_detached_background() -> Optional[int]:
    """Spawn the detached "slow and steady" background daemon
    (background_server.py): owns scheduler ingest, live-chat capture,
    entity scanning and disk hygiene while the app is CLOSED.
    Same orphan pattern as the worker; frozen EXEs dispatch
    --background-server-launch. Skipped outright when the daemon's machine
    mutex is held, and the daemon's own singleton guard makes a race spawn a
    harmless immediate exit 0.
    Returns a child pid (the launcher's), or None when the spawn failed.
    """
    if os.environ.get("VODRIP_NO_DAEMONS") == "1":
        return None  # tests: never leak orphaned daemons on a user's box
    # A live daemon is a fact this process can read WITHOUT spawning: its
    # machine-session mutex. Measured 2026-11-09: the app boots on every dev
    # reload and each spawn cost a full service-tree import (3.8 MB read,
    # ~0.2 s) only for the child to exit at its own singleton guard — 114
    # "already running" refusals in one log. The kernel drops the mutex on
    # crash, so it cannot go stale.
    if hidden_spawn.mutex_exists(hidden_spawn.BACKGROUND_SERVER_MUTEX):
        logger.debug("background daemon already owns the machine — not spawning")
        return None
    backend_dir = Path(__file__).resolve().parent
    if getattr(sys, "frozen", False):
        try:
            proc = hidden_spawn.Popen(
                [sys.executable, "--background-server-launch"],
                detach=True,
                cwd=str(backend_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=hidden_spawn.background_flags(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                ),
            )
        except Exception:
            logger.debug("detached background spawn failed", exc_info=True)
            return None
        return proc.pid
    if os.name == "nt":
        try:
            proc = hidden_spawn.Popen(
                _detached_launcher_cmd(backend_dir / "background_server.py"),
                detach=True,
                cwd=str(backend_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=hidden_spawn.background_flags(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                ),
            )
        except Exception:
            logger.debug("detached background spawn failed", exc_info=True)
            return None
        return proc.pid
    try:
        proc = hidden_spawn.Popen(
            [sys.executable, str(backend_dir / "background_server.py")],
            detach=True,
            cwd=str(backend_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        logger.debug("detached background spawn failed", exc_info=True)
        return None
    return proc.pid




@asynccontextmanager
async def _app_lifespan(_app: FastAPI):

    # THE CLICK'S SIDE OF THE FIGHT (one call, the whole rule is in
    # hidden_spawn's priority block): this process serves /api/preview/*, so it
    # runs at ABOVE_NORMAL while the archive's children run BELOW_NORMAL. On the
    # measured busy box (93.4 % CPU) both sides were NORMAL and 24/24 preview
    # arms missed; VODRIP_NO_PRIORITY=1 turns this off for the A/B arm.
    if hidden_spawn.raise_api_priority():
        logger.info("api priority: ABOVE_NORMAL (archive work runs BELOW_NORMAL)")

    # Owner switch (Settings > Danger Zone) is persistent: a restart must not
    # silently resume model-heavy transcription the owner paused. Chat
    # backfill, warm passes and prefetch are unaffected. Read once here so the
    # ASR gates see it from the first tick.
    try:
        from services import user_activity

        user_activity.set_transcribe_paused(bool(settings_mgr.get().transcribe_paused))
    except Exception:
        logger.debug("transcription pause seed skipped", exc_info=True)

    # Slow-disk warning sampler (services/disk_burden.py). Watches every volume
    # this app writes to, because the owner's data (`H:`, SSD) and the disk he
    # feels (`I:`, HDD) are different devices; one ioctl per volume per 5 s.
    try:
        from services import disk_burden, archive_db as _adb
        from utils import downloads_root as _downloads_root

        roots = [_adb._db_path()]
        try:
            roots.append(str(_downloads_root(settings_mgr.get())))
        except Exception:  # noqa: BLE001 - optional second volume
            logger.debug("disk burden: downloads root unavailable", exc_info=True)
        disk_burden.start([r for r in roots if r])
    except Exception:
        logger.debug("disk burden sampler skipped", exc_info=True)

    # Boot maintenance — disk hygiene (orphaned temp/preview/selfcheck
    # sweeps), archive retention, chat dedupe, FTS optimize, and the
    # embed-model warm all run on a daemon
    # thread so the server binds in ~1-2s instead of paying 12-25s of
    # housekeeping before first byte (measured 2026-08-07). Every step is
    # best-effort and/or age-guarded, so racing the first requests is safe;
    # the scheduler and worker already run post-ready as daemon threads.
    def _boot_maintenance() -> None:
        # THE FIRST DOWNLOAD POST PAID 1345 ms OF COLD START (measured on the live
        # API, 2026-11-09, millisecond-identical across two arms). The cost is not
        # the network: `_gql_headers()` reads and decrypts the cookie bridge on its
        # FIRST call — measured 4831 ms at a 60 % ceiling on this box and 1 ms on
        # the call after (twitch_gql_service.py:909), and `utils.fetch_queue_meta`
        # reaches it inside the request. One call here moves it off the click;
        # it is best-effort, so a cookie store that is not ready just skips.
        try:
            from services.twitch_gql_service import _gql_headers, warm_transport

            _gql_headers()
            # ...and the SOCKET: _gql_headers decrypts cookies but opens nothing,
            # so the first GQL call still paid the OS cert-store load + DNS + TLS
            # (the cold 3 197 ms get_clip_signed_variants_sync the owner hit on
            # the first clip after a launch). One handshake here moves it off the
            # click. Best-effort; a blocked network just skips it.
            warm_transport()
        except Exception:
            logger.debug("gql header warm skipped", exc_info=True)

        # Startup disk hygiene — sweep orphaned temp/preview/selfcheck files
        # (best-effort, never fatal; age-guarded so live session dirs survive).
        try:
            from services.disk_hygiene import run_startup_hygiene

            run_startup_hygiene()
        except Exception:
            logger.debug("startup disk hygiene skipped", exc_info=True)

        # Archive VOD retention — evict video files beyond the newest N per
        # platform (DB rows/transcripts/chat stay forever). Best-effort,
        # never fatal; runs so the UI never lists dead files.
        try:
            from services.archive_retention import enforce_archive_vod_retention

            _retention_stats = enforce_archive_vod_retention()
            if _retention_stats["deleted_files"]:
                logger.info(
                    "startup archive retention: removed %d video file(s), cleared %d row(s)",
                    _retention_stats["deleted_files"],
                    _retention_stats["cleared_rows"],
                )
        except Exception:
            logger.debug("startup archive retention skipped", exc_info=True)

        # Requeue jobs whose worker died holding the row. The stall watchdog
        # lives in the worker process and dies with it, so nothing else can
        # notice; measured 2026-11-01, two rows had been 'running' since
        # 2026-10-30 and `latest_job` skips running work, so those videos could
        # never be enqueued again. Cheap UPDATE, before any job is claimed.
        try:
            from services.archive_db import reap_orphaned_running_jobs

            _reaped = reap_orphaned_running_jobs()
            if _reaped:
                logger.info("startup: requeued %d job(s) left running by a dead worker", _reaped)
        except Exception:
            logger.debug("orphaned job reap skipped", exc_info=True)

        # Keep FTS5 search fast as the archive grows: PRAGMA optimize merges
        # fragmented FTS index b-tree pages and refreshes stats. Cheap no-op
        # when nothing is pending; no exclusive lock (safe with live readers).
        try:
            from services.archive_db import execute as _adb_execute

            # PRAGMA optimize may run ANALYZE (a WRITE on sqlite_stat1). Route
            # it through execute() so it uses the shared write connection and
            # the write lock, not a per-thread READ connection that never
            # commits. query() silently routes leading write keywords to
            # execute(), but `PRAGMA` is deliberately NOT in that pattern.
            _adb_execute("PRAGMA optimize")
        except Exception:
            logger.debug("startup fts optimize skipped", exc_info=True)

        # Start the embedder's idle reaper (only when the archive already has
        # vectors). This does NOT load the model any more: MEASURED 2026-11-28
        # on real `backend/run.py` with vectors present, ZERO requests,
        # health-200 at 107.8 MB private -> 571.6 MB one idle minute later.
        # The load is now purely lazy (first semantic search, or the embed
        # backfill when enabled) and `reap_if_idle()` gives the 378.1 MB back
        # after `_EMBED_IDLE_RELEASE_S` of no use.
        try:
            if not _no_daemons_warm_skip():
                from services.archive_embed import warmup_if_indexed

                warmup_if_indexed()
        except Exception:
            logger.debug("startup embed warm skipped", exc_info=True)

        # Collapse exact-duplicate chat rows left behind by pre-fix multi-writer
        # capture (watchdog live sink vs GQL backfill vs replay ingest writing the
        # same message at the same offset, plus the yt_live post-rename full
        # re-send).
        #
        # It runs LAST and after a delay on purpose. On this box's live archive
        # (~17M chat rows, 9.6 GB DB) a pass is minutes of reads that evicts the
        # page cache, and it used to start the instant the server bound - i.e.
        # exactly when the first clicks arrive. Measured 2026-10-20: a Twitch
        # preview click that resolves in 2.6 s in isolation answered in 7.1 s
        # inside the app, with py-spy showing this thread holding the GIL. The
        # job is idempotent and now skips outright when no chat row was written
        # since the last pass (see dedupe_messages), so deferring it costs
        # nothing but removes it from the startup click burst.
        global _chat_dedupe_done
        if not _chat_dedupe_done and not _no_daemons_warm_skip():
            _chat_dedupe_done = True
            try:
                import time as _time

                _time.sleep(_CHAT_DEDUPE_DELAY_SEC)
                from services.archive_db import dedupe_messages
                from services.user_activity import wait_until_idle

                # The owner outranks the archive here too. Measured 2026-11-19:
                # the pass that ran at boot took 73.2 s on this box's 16.2 GB
                # DB (the once-a-week deep pass) and the disk profile of that
                # window was 4 KB/op SQLite reads at 14k ops/s — the box's top
                # I/O while the first clicks were being served. A pass that
                # misses its idle window is skipped, not queued: the next boot
                # or the next idle stretch takes it, and the watermark makes
                # the routine pass O(new rows).
                if not wait_until_idle(max_wait_s=120.0, stop=_warm_shutdown):
                    if _warm_shutdown.is_set():
                        return
                    logger.info(
                        "startup chat dedupe skipped: the app was never idle "
                        "for 120 s after boot"
                    )
                    return

                _started = _time.perf_counter()
                _chat_dupes = dedupe_messages()
                logger.info(
                    "startup chat dedupe: %d duplicate row(s) removed in %.1fs",
                    _chat_dupes,
                    _time.perf_counter() - _started,
                )
            except Exception:
                logger.debug("startup chat dedupe skipped", exc_info=True)

    threading.Thread(target=_boot_maintenance, daemon=True, name="boot-maintenance").start()

    # ...and KEEP sweeping. The boot sweep was the only one, so a process that
    # stays up never reaps what it orphans (measured: ~280 MB/day of dead preview
    # session dirs, 2026-11-05). Every family it touches is age-guarded at a day
    # or more, so this costs one directory scan per six hours.
    try:
        from services.disk_hygiene import run_periodic_hygiene

        _hygiene_interval = float(os.environ.get("VODRIP_HYGIENE_INTERVAL_SEC") or 0.0)
        if _hygiene_interval <= 0.0:
            from services.disk_hygiene import HYGIENE_INTERVAL_SEC as _hygiene_interval
        threading.Thread(
            target=run_periodic_hygiene,
            kwargs={"interval": _hygiene_interval},
            daemon=True,
            name="disk-hygiene-periodic",
        ).start()
    except Exception:
        logger.debug("periodic disk hygiene not started", exc_info=True)

    # Start the resource governor on the BOOT path, not on the first
    # `/api/presence` poll: it owns the process priority class (NORMAL at rest,
    # ABOVE_NORMAL while a person waits — see resource_governor), and until its
    # sampler runs, this process keeps whatever class it inherited. Measured
    # 2026-10-30: a fresh boot sat at BELOW_NORMAL (psutil nice 16384) and the
    # preview arms paid for it.
    try:
        from services.resource_governor import get_governor

        get_governor()
    except Exception:
        logger.debug("resource governor start skipped", exc_info=True)

    def _warm_live_transport() -> None:
        """Open the YouTube live transport BEFORE the first click needs it.

        The first live resolve after a launch paid for things that are warmed
        once per process and then free forever:

        * ``youtube_auth.load_best_browser_session`` walks the installed
          browsers through ``yt_dlp.cookies.extract_cookies_from_browser`` -
          measured 2026-11-01 with cProfile on a cold process: **1 311 ms** of
          the 3 484 ms ``youtube_live_info`` call, four browsers tried in order;
        * the first InnerTube request pays DNS + TLS on a fresh connection.

        Both sat on the click path, so a live tile cost 13 031 ms end to end
        (cold API, measured through HTTP) against 797 ms once warm. This thread
        runs the same warmup that the click would do, off the request path. It
        is bounded - one settings read and, at most, ONE channel probe - and it
        never raises into the boot path.
        """
        # Cookie load + youtube_live_info probe here spawn the yt-dlp JS
        # challenge children (node/deno/bun) a daemon-free boot forbids.
        if _no_daemons_warm_skip():
            return
        try:
            s = settings_mgr.get()
            from services.youtube_auth import load_best_browser_session

            load_best_browser_session(
                getattr(s, "cookies_from_browser", None),
                getattr(s, "auto_auth", True),
            )
        except Exception:
            logger.debug("live transport warm: cookies skipped", exc_info=True)
        try:
            from routers.live import _fetch_or_cached_channel_live_payload

            for ch in (getattr(s, "saved_channels", None) or []):
                slug = (ch.get("youtubeSlug") or "").strip() if isinstance(ch, dict) else ""
                if slug:
                    _fetch_or_cached_channel_live_payload(
                        {"id": ch.get("id") or "live-warm", "youtubeSlug": slug},
                        max_age_sec=0.0,
                    )
                    break
        except Exception:
            logger.debug("live transport warm: probe skipped", exc_info=True)

    threading.Thread(
        target=_warm_live_transport, daemon=True, name="live-transport-warm",
    ).start()

    # The boot display-name warm USED TO run here: a thread that slept 2 min,
    # asked user_activity for idle, then ran 20 yt-dlp channel extractions to
    # pre-fill the chat display-name cache. Deleted 2026-11-05 on measurements,
    # not on taste:
    #   * it was the dominant cost of an idle API — 5.80 of 7.13 thread CPU-s
    #     in a 60 s window, with the stack inside an HTTP chunked read
    #     (psutil per-thread cpu_times + py-spy dump, API up ~12 min);
    #   * it could not finish the job it exists for: the unresolved backlog is
    #     >1000 chat users and each attempt costs ~8 s wall / ~1.3 CPU-s, so a
    #     20-per-boot batch is ~2 % of the queue and never catches up (measured
    #     with resolve_youtube_display_names(2) on this install: 0 resolved);
    #   * it had already frozen the app once — three py-spy dumps of an API that
    #     answered no /api/health for 300 s were all parked in this thread
    #     holding the GIL (2026-11-01, recorded below);
    #   * and it duplicated live work: the search path runs the SAME batch
    #     (routers/archive.py `_maybe_resolve_display_names`, cooldown-throttled,
    #     capped at _DISPLAY_NAME_BATCH), so the first search still fills it.
    # What was lost is bounded and calm: the very first search shows an @handle
    # for a user whose name has not resolved yet, exactly as it does for the
    # other 98 % of the queue. Do not re-add a boot-time batch here; if the
    # cache ever needs warming at scale, it must run OUT of process so it cannot
    # hold this one's GIL.

    # Clamp dangerous settings from older builds (WPC spawns headless Chrome).
    try:
        s = settings_mgr.get()
        if getattr(s, "youtube_wpc_pot", False):
            s.youtube_wpc_pot = False
            settings_mgr.save(s)
            logger.warning("youtube_wpc_pot forced off at startup (headless Chrome disabled)")
    except Exception:
        logger.debug("settings wpc clamp skipped", exc_info=True)

    def _warm_youtube() -> None:
        # MEASURED 2026-11-25: a flag-on uvicorn boot showed bun.exe/deno.exe
        # children plus youtube_live_info probes; one shared gate suppresses
        # all of the warm entry points, flag-off path stays byte-identical.
        if _no_daemons_warm_skip():
            _lifespan_ready.set()
            return
        from services.ytdlp_hls import preview_fast_only_mode

        if preview_fast_only_mode():
            logger.info("YouTube warm-up skipped (VODRIP_PREVIEW_FAST_ONLY)")
            _lifespan_ready.set()
            return
        if _warm_shutdown.is_set():
            return
        try:
            from deps import settings_mgr as _sm
            _saved = getattr(_sm.get(), "saved_channels", None) or []
            if _saved and not _warm_shutdown.is_set():
                logger.info(
                    "Daemon warm: sync-first then wave for %d saved channels",
                    len(_saved),
                )
                _warm_first_wave_sync(_saved)
                _startup_wave_warm(_saved)
        except Exception:
            logger.exception("Daemon preview warm crashed")
        finally:
            _lifespan_ready.set()

        # ASR stays out of the base process.  The optional worker downloads
        # and preloads its runtime only when an AI feature is used.
        if _warm_shutdown.is_set():
            return
        from services.youtube_pot_service import schedule_pot_service_warm
        from services.youtube_ytdlp_update import schedule_ytdlp_update_check

        schedule_pot_service_warm()
        schedule_ytdlp_update_check()
        from services.youtube_session import warm_youtube_session

        warm_youtube_session()
        s = settings_mgr.get()
        manual = bool(
            (getattr(s, "youtube_cookies_file", "") or "").strip()
            or (getattr(s, "youtube_cookies_browser", "") or "").strip()
        )
        from services.youtube_auth import refresh_youtube_cookie_cache

        refresh_youtube_cookie_cache(
            auto_auth=not manual,
            cookies_from_browser=getattr(s, "youtube_cookies_browser", "") or "",
        )

        # Live-status warm runs FIRST on its own daemon thread (see lifespan
        # _warm_live_guarded) — never inside the yt-warm daemon, which waits
        # for the sync-first-wave YouTube warm before it gets here.
        if _warm_shutdown.is_set():
            return

    # _warm_first_wave_sync is defined OUTSIDE _warm_youtube at lifespan
    # scope so both the daemon thread and the blocking lifespan warm can
    # call it.
    def _warm_first_wave_sync(saved_channels) -> None:
        """Snapshot-keyed warm of the first URL per channel, cold ones batched."""
        s = settings_mgr.get()
        if getattr(s, 'skip_youtube_startup_warm', False):
            logger.info("STARTUP_SYNC_WARM: skipped (skip_youtube_startup_warm setting)")
            return
        # Give the first clicks the machine: the sync wave is yt-dlp/InnerTube
        # work and nothing on screen waits for it. Bounded, so a warm still runs
        # when the app is simply left open.
        from services.user_activity import wait_until_idle

        wait_until_idle(max_wait_s=30.0)

        from services.preview_service import (
            mark_warmed,
            warm_youtube_resolve_only,
        )
        from services.youtube_innertube import extract_video_id
        import time as _tm

        sorted_channels: list[tuple[str, list[dict]]] = []
        for ch in saved_channels or []:
            if not isinstance(ch, dict):
                continue
            videos: list[dict] = []
            for key in ("vodVideos", "clipVideos"):
                for v in ch.get(key) or []:
                    if not isinstance(v, dict):
                        continue
                    url = v.get("url") or ""
                    if "youtube.com" not in url and "youtu.be" not in url:
                        continue
                    # MEASURED 2026-11-15: a cold Short costs exactly what a cold
                    # `/watch?v=` costs, so it is no longer discarded here. This
                    # wave warms one URL per channel of kind `vods`, which is the
                    # long-form pick; the Shorts rows are admitted to the periodic
                    # tier (`services/preview/warm.py select_youtube_warm_urls`)
                    # and the archive plan, both of which walk them per channel.
                    videos.append(v)
            videos.sort(
                key=lambda v: (
                    v.get("created_at") or v.get("published_at") or v.get("upload_date") or ""
                ),
                reverse=True,
            )
            if videos:
                sorted_channels.append((ch.get("id") or "", videos))

        if not sorted_channels:
            return

        # warm the 4 most recent saved channels only
        #
        # 4 -> 2 and KINDS -> ("vods",) on 2026-10-20. The old selection was 4
        # channels x 3 kinds = up to 12 URLs, and the per-URL cap (15s) only
        # capped the WAIT - the abandoned extract thread kept running. Measured
        # on the live app that day: every one of those warms logged
        # "STARTUP_SYNC_WARM: <url> done in 248-261s". So a boot launched ~12
        # four-minute YouTube extracts, and py-spy caught them holding the GIL
        # while a preview POST that does no work took 2.5s and /api/health went
        # silent for 18s. A warm that lands in 250s never beats the owner to the
        # click, so spending twelve of them is pure contention: two URLs keep
        # the newest VOD of the two newest channels warm for the cost of two.
        sorted_channels = sorted_channels[:2]

        # warm first-per-kind-per-channel so every tab's top row is
        # instant on click — not just the newest 2 of each channel. Matches the
        # frontend's KINDS = ['vods', 'clips', 'streams'] grouping; 'shorts'
        # live in clipVideos under YouTube-only filter (handled by clips kind).
        # Only 'vods' at boot (see above): the clips/streams tabs are warmed by
        # the frontend when they are actually opened.
        KINDS = ("vods",)
        first_urls: list[tuple[str, str]] = []
        seen_vids: set[str] = set()
        for ch_key, ch_videos in sorted_channels:
            picked: set[str] = set()
            for kind in KINDS:
                for v in ch_videos:
                    url = v.get("url") or ""
                    if not url:
                        continue
                    ckind = v.get("content_kind") or ""
                    if kind == "vods" and ckind in ("stream", "clip", "short"):
                        continue
                    if kind == "clips" and ckind != "clip":
                        continue
                    if kind == "streams" and ckind != "stream":
                        continue
                    # youtube.com / shorts / youtu.be already filtered above
                    vid = extract_video_id(url)
                    if vid and vid in seen_vids:
                        continue
                    if vid:
                        seen_vids.add(vid)
                    first_urls.append((url, ch_key))
                    picked.add(url)
                    break
        # Content key: the persisted session snapshot is written by the warm
        # itself and keyed on (video id, height), with signature expiry. If a
        # snapshot is still live on disk, the very first click reuses it; a
        # second extract at boot is pure duplicate work and was the ~10 s
        # sequential tail of every restart (measured 2026-11-26, two URLs at
        # 4.8 s and 5.3 s). Mark it warmed as well so the later wave does not
        # submit the same URL again.
        from services.preview.warm import _get_session_snapshot
        from services.youtube_innertube import extract_video_id

        cold_urls: list[tuple[str, str]] = []
        reused = 0
        for item in first_urls:
            vid = extract_video_id(item[0])
            if vid and _get_session_snapshot(vid, 360) is not None:
                mark_warmed(item[0])
                reused += 1
            else:
                cold_urls.append(item)
        first_urls = cold_urls
        logger.info(
            "STARTUP_SYNC_WARM: %d cold URL(s), %d snapshot(s) reused",
            len(first_urls), reused,
        )
        if not first_urls:
            return

        # Pre-warm the anonymous YouTube session BEFORE the extract pool: the
        # two workers would otherwise race each other on the single-flight
        # bootstrap and both stall waiting for it. This call is the leader, so
        # the extracts join its event and find the cache warm. Bounded: ~3x6s
        # worst case as leader, <=14s as follower — never blocks API readiness
        # (we run on the yt-warm daemon thread, after _lifespan_ready).
        from services.youtube_session import bootstrap_anonymous_session

        try:
            bootstrap_anonymous_session()
        except Exception:
            logger.debug("STARTUP_SYNC_WARM: anonymous session bootstrap skipped", exc_info=True)

        # Cap wall-clock per URL at ~15s: on a degraded network the light
        # extract alone can take 60s+, which pushed the startup wave to ~70s.
        # The abandoned thread keeps running in the background and still
        # lands its caches if it finishes.
        _SYNC_WARM_URL_CAP_SEC = 15.0

        def _warm_one(item: tuple[str, str]) -> bool:
            """Warm one URL. Returns False when it breached the wall-clock cap."""
            u, ch_key = item
            done = threading.Event()

            def _run() -> None:
                from deps import WARM_WORK_SEMAPHORE
                try:
                    t0 = _tm.time()
                    # warm_youtube_resolve_only does InnerTube fast pass + prog head
                    # warm + session snapshot build. The snapshot is what makes the
                    # click path skip the ~5s extract + variant-build + master work;
                    # the prog head warm serves the first 2 MiB from local disk so
                    # the browser's canplay path doesn't hit googlevideo cold.
                    with WARM_WORK_SEMAPHORE:
                        warm_youtube_resolve_only(u, prefer_height=360, channel_key=ch_key)
                    mark_warmed(u)
                    logger.info(
                        "STARTUP_SYNC_WARM: %s done in %.1fs",
                        u[:50],
                        _tm.time() - t0,
                    )
                except Exception as exc:
                    logger.warning("STARTUP_SYNC_WARM: %s failed: %s", u[:50], exc)
                finally:
                    done.set()

            threading.Thread(target=_run, daemon=True, name="yt-sync-warm-url").start()
            if not done.wait(_SYNC_WARM_URL_CAP_SEC):
                logger.warning(
                    "STARTUP_SYNC_WARM: %s still running after %.0fs — moving on",
                    u[:50],
                    _SYNC_WARM_URL_CAP_SEC,
                )
                return False
            return True

        # Bounded fan-out of the COLD urls only. The old sequential loop paid
        # one 15 s cap PER URL behind the first paint; with the disk-backed
        # snapshot key above only genuinely cold videos reach this point, and
        # a 2-wide pool finishes them in one round. `_warm_one` still caps each
        # URL at 15 s and still stops on owner activity, so nothing is throttled
        # into doing less work — the same work, once, without a serial queue.
        from services.user_activity import user_is_active as _user_active

        active = [item for item in first_urls if not _user_active()]
        if not active:
            logger.info("STARTUP_SYNC_WARM: stopping — owner is using the app")
            return
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(
            max_workers=min(2, len(active)), thread_name_prefix="yt-boot-warm"
        ) as pool:
            futures = [pool.submit(_warm_one, item) for item in active]
            for item, fut in zip(active, futures):
                if not fut.result():
                    logger.warning("STARTUP_SYNC_WARM: stopping after a slow extract")
                    break

    def _startup_wave_warm(saved_channels) -> None:
        """Wave-based warm sorted by recency, 5-per-channel per wave.

        The sync wave (first-of-kind per channel) already ran in parallel, so
        this queues the next 5 per channel onto WARM_EXECUTOR the moment the
        server starts. 5/channel covers the first screen; the long
        tail is handled by the frontend per-scroll warm.
        """
        s = settings_mgr.get()
        if getattr(s, 'skip_youtube_startup_warm', False):
            logger.info("STARTUP_WAVE: skipped (skip_youtube_startup_warm setting)")
            return

        from services.user_activity import wait_until_idle

        wait_until_idle(max_wait_s=30.0)

        from services.preview.warm import _newest_with_shorts
        from services.preview_service import (
            kickoff_youtube_warm,
            kickoff_youtube_batch_warm,
            mark_warmed,
        )

        # Collect per-channel YouTube video lists, sorted newest-first by date.
        # SHORTS ARE COLLECTED (measured 2026-11-15: a cold Short costs the same
        # as a cold `/watch?v=` and was never warmed), and `_newest_with_shorts`
        # keeps them to half the channel's slots so a shorts-heavy channel still
        # gets its videos warmed.
        sorted_channels: list[tuple[str, list[dict]]] = []
        for ch in saved_channels or []:
            if not isinstance(ch, dict):
                continue
            videos: list[dict] = []
            for key in ("vodVideos", "clipVideos"):
                for v in ch.get(key) or []:
                    if not isinstance(v, dict):
                        continue
                    url = v.get("url") or ""
                    if "youtube.com" not in url and "youtu.be" not in url:
                        continue
                    videos.append(v)
            # Sort newest-first by date
            videos.sort(
                key=lambda v: (
                    v.get("created_at") or v.get("published_at") or v.get("upload_date") or ""
                ),
                reverse=True,
            )
            videos = _newest_with_shorts(videos, 8)
            if videos:
                ch_id = ch.get("id") or ""
                sorted_channels.append((ch_id, videos))

        if not sorted_channels:
            return

        # warm the 4 most recent saved channels only
        #
        # 4 channels x 5 = 20 URLs at boot. Measured 2026-10-20: a YouTube warm
        # on this box takes ~250s, so the wave cannot beat the owner to the
        # click and its 20 concurrent extracts are what kept the API silent
        # while the page was open. 2 channels x 1 URL keeps the very first
        # click warm for the two newest channels; everything deeper is warmed
        # by the frontend when the owner actually scrolls to it.
        sorted_channels = sorted_channels[:2]

        # 8/channel matches YOUTUBE_WARM_VOD_LIMIT; deeper scroll
        # triggers the frontend per-scroll batch warm. 5 -> 1 on 2026-10-20,
        # see above: the bound belongs on how much the app does behind the
        # owner's back at boot, and 250s-per-URL means more coverage is not
        # coverage, it is contention.
        BATCH = 1
        MAX_WAVES = 1
        submitted = 0
        wave_count = 0

        for wave_idx in range(MAX_WAVES):
            wave_urls: list[tuple[str, str]] = []
            for ch_id, ch_videos in sorted_channels:
                start = wave_idx * BATCH
                for v in ch_videos[start : start + BATCH]:
                    wave_urls.append((v["url"], ch_id))
            if not wave_urls:
                break

            fresh = [(u, ck) for u, ck in wave_urls if mark_warmed(u)]

            if not fresh:
                continue

            wave_count += 1

            if wave_count <= 3 or wave_count % 15 == 0:
                logger.info(
                    "STARTUP_WAVE: wave %d firing %d URLs",
                    wave_count,
                    len(fresh),
                )

            for u, ch_id in fresh:
                try:
                    # Non-blocking: kickoff self-submits to WARM_EXECUTOR (bulk
                    # warms never touch INFO/PREVIEW pools). 360 matches the
                    # frontend fast-start click so the resolve cache hits.
                    kickoff_youtube_batch_warm(u, prefer_height=360, channel_key=ch_id)
                    submitted += 1
                except Exception as exc:
                    logger.warning("STARTUP_WAVE: submit failed for %s: %s", u[:60], exc)

        logger.info(
            "STARTUP_WAVE: done — %d URLs queued in %d waves",
            submitted,
            wave_count,
        )

    def _startup_batch_warm(urls: list) -> None:
        """Legacy helper retained for backward compat — unused by new wave path."""
        from services.preview_service import kickoff_youtube_batch_warm
        from deps import INFO_EXECUTOR, CHANNEL_EXECUTOR

        for u in urls:
            try:
                CHANNEL_EXECUTOR.submit(
                    kickoff_youtube_batch_warm,
                    u,
                    prefer_height=360,
                )
            except Exception:
                logger.debug("app: swallowed in a best-effort path", exc_info=True)

    _lifespan_ready = threading.Event()
    _warm_shutdown = threading.Event()

    def _warm_live_guarded() -> None:
        """Live-status warm — pre-populates the /api/channels/{id}/live cache
        so the first Channels-tab poll after boot hits O(1) instead of paying
        the 3-5s Kick/Twitch/YouTube extract on the request path.

        Fires FIRST on its own daemon thread — before/parallel to the yt-warm
        sync wave — and never blocks API readiness: the router serves an
        empty + schedules a background refresh for any channel this warm
        hasn't reached yet.
        """
        if _no_daemons_warm_skip():
            return
        try:
            if _warm_shutdown.wait(_LIVE_WARM_GRACE_SEC):
                return  # cold live cache is handled by the router's cold-miss path
            # The owner outranks the warm: if the app is being used right now,
            # let the click/seek finish before 39 channels of platform status
            # start competing for the same connection pool and GIL.
            from services.user_activity import wait_until_idle

            wait_until_idle(max_wait_s=10.0)
            from routers.live import warm_all_saved_channel_live_status

            warm_all_saved_channel_live_status()
        except Exception:
            logger.debug("Live status warm skipped", exc_info=True)

    def _live_preview_enabled() -> bool:
        """Is the live-preview plugin ON? plugin_registry is the only answer.

        Measured 2026-10-24: settings.plugins.plugin_live_preview was TRUE
        while legacy features["live-preview"] was FALSE. The old double check
        still had a legacy fallback; feature_registry is now a derived view of
        the plugin map, so a second answer would be a second source of truth.
        """
        try:
            from services.plugin_registry import is_enabled as _plugin_enabled

            return bool(_plugin_enabled("live-preview"))
        except Exception:
            return False

    def _live_warm_allowed() -> bool:
        return _live_preview_enabled()
    if _live_warm_allowed():
        threading.Thread(target=_warm_live_guarded, daemon=True, name="live-warm").start()
    else:
        import logging as _lg2; _lg2.getLogger(__name__).info("Live warm skipped (live-preview disabled)")

    def _warm_youtube_guarded() -> None:
        """Wrap _warm_youtube so it checks shutdown before submitting to pools."""
        try:
            if _warm_shutdown.wait(_BOOT_WARM_GRACE_SEC):
                return  # cold caches are handled by each router's cold-miss path
            _warm_youtube()
        except Exception:
            logger.exception("warm crashed")

    def _yt_warm_allowed() -> bool:
        # live-preview drives youtube warm (preview snapshots)
        return _live_preview_enabled()
    if _yt_warm_allowed():
        threading.Thread(target=_warm_youtube_guarded, daemon=True, name="yt-warm").start()
    else:
        import logging as _lg3; _lg3.getLogger(__name__).info("YouTube warm skipped (live-preview disabled)")

    # Anonymous YouTube session pre-warm. MOVED from module scope: firing it at
    # import ran it on EVERY import of `app` — including the frozen
    # supervisor's crash-restart path and every pytest collection — even
    # though the warm only matters once a server is actually serving. In the
    # lifespan it runs exactly once per real server start.
    threading.Thread(target=_warm_youtube_session, daemon=True, name="youtube-warm").start()

    # Periodic preview pre-warm: the startup wave runs once per boot and the
    # session snapshots it lands expire after 1h (and any bot-gate pause or
    # dead-video grind can leave warm dead for hours). Re-run the recent-
    # per-channel warm on a timer so warm data stays alive for the whole
    # session. Bounded: same selection + executors as the startup wave;
    # kickoff_youtube_batch_warm dedups in-flight, respects the gate pause,
    # and skip_fresh drops videos whose snapshot is still warm — so a steady
    # state pass only re-resolves the videos that actually expired.
    _YOUTUBE_PREWARM_PERIOD_SEC = 15 * 60

    def _periodic_prewarm() -> None:
        if _no_daemons_warm_skip():
            return
        from services.preview.warm import warm_youtube_recent_channels

        while not _warm_shutdown.wait(_YOUTUBE_PREWARM_PERIOD_SEC):
            try:
                s = settings_mgr.get()
                if getattr(s, "skip_youtube_startup_warm", False):
                    continue
                _saved = getattr(s, "saved_channels", None) or []
                if not _saved:
                    continue
                n = warm_youtube_recent_channels(_saved, per_channel=5, skip_fresh=True)
                if n:
                    logger.info("PERIODIC_PREWARM: refreshed %d URL(s)", n)
            except Exception:
                logger.debug("periodic prewarm skipped", exc_info=True)

    if _yt_warm_allowed():
        threading.Thread(target=_periodic_prewarm, daemon=True, name="yt-prewarm-periodic").start()

    # Continuous VOD-head refresher. The warms above are GESTURE-driven (hover,
    # channel open, grid load), so warmth followed the mouse; this keeps the
    # newest 8 rows of each platform of every saved channel warm on a timer,
    # inside the rate governor's AUTO pool, and resumes its pass across
    # restarts (`services/preview/warm_refresher` carries the measured pacing
    # table: 45 Twitch + 7 Kick captures/hour at a 6 h bound, ~40 MB/hour).
    #
    # NOT behind `_yt_warm_allowed()`: that gate is the `live-preview` plugin,
    # which owns the LIVE snapshot warm (and this box has it OFF). A Twitch/Kick
    # VOD row is not a live tile, and gating its warmth on the live plugin
    # silently does nothing while the owner's order covers every platform's
    # VOD rows. Opt out with VODRIP_VOD_WARM_REFRESH=0.
    if (not _no_daemons_warm_skip()
            and str(os.environ.get("VODRIP_VOD_WARM_REFRESH", "1")).strip() not in ("0", "false", "no")):
        from services.preview import warm_refresher

        warm_refresher.start()

    # Semantic-embedding backfill — embed transcript segments that lack a
    # vector, in the background, so the first SEMANTIC search doesn't pay
    # the inline backfill cost (up to 50k segments through ONNX on the
    # request path). Only meaningful archives trigger it (>=500 missing);
    # after a complete pass every boot finds 0 missing and exits at once.
    # VODRIP_EMBED_BACKFILL=0 opts out (tests/constrained boxes).
    # VODRIP_NO_DAEMONS=1 also opts out: this pass loads ONNX and writes
    # thousands of rows, so a "daemon-free" boot that keeps it is not
    # daemon-free (measured 2026-11-25: an idle flag-booted server ran this
    # thread at ~100% of a core and 14 MB/s of DB reads behind every latency
    # row the metric audit took).
    try:
        if (not _no_daemons_warm_skip()
                and os.environ.get("VODRIP_EMBED_BACKFILL", "1").strip() not in ("0", "false", "no")):

            def _embed_backfill_guarded() -> None:
                # The plugin flag is read PER PASS (archive_embed.backfill_allowed)
                # instead of once here: measured 2026-11-11, turning
                # `plugin_transcribe` ON in Settings did nothing until the next
                # restart and the index stayed frozen with no line saying why.
                try:
                    if _warm_shutdown.wait(_EMBED_BACKFILL_FIRST_PASS_DELAY_SEC):
                        return
                    from services.archive_embed import backfill_allowed, backfill_missing
                    from services.user_activity import wait_until_idle

                    total = 0
                    contenders = 0
                    if not backfill_allowed():
                        return
                    while not _warm_shutdown.is_set():
                        # The owner outranks the archive: read the next queue
                        # slice only when nothing is being clicked. Bounded, so
                        # an app left open with a stray request still advances.
                        if not wait_until_idle(
                            max_wait_s=300.0, stop=_warm_shutdown
                        ):
                            if _warm_shutdown.is_set():
                                return
                        done = backfill_missing(
                            interrupt=_warm_shutdown,
                            min_missing=500,
                            max_segments=_EMBED_BACKFILL_PASS_SEGMENTS,
                        )
                        if done < 0:
                            # Another process owns the queue right now. That
                            # is not an empty queue: retry a few times, then
                            # let that owner finish instead of ending this
                            # boot's backfill for good (MEASURED 2026-11-11: a
                            # reload left a dead holder's lock and coverage
                            # stayed frozen at 30.74 %).
                            contenders += 1
                            if contenders > 3:
                                break
                            if _warm_shutdown.wait(5.0):
                                return
                            continue
                        contenders = 0
                        if not done:
                            break
                        total += done
                        if not backfill_allowed():
                            break
                    if total:
                        logger.info(
                            "semantic embed backfill: %d segments embedded", total
                        )
                except Exception:
                    logger.debug("semantic embed backfill skipped", exc_info=True)

            threading.Thread(target=_embed_backfill_guarded, daemon=True, name="embed-backfill").start()
    except Exception:
        logger.debug("semantic embed backfill spawn skipped", exc_info=True)

    # Mark startup ready immediately. The YouTube warm continues in the
    # daemon thread; first clicks in the first ~15s may pay the resolve
    # cost (3-5s) instead of hitting the warm cache. Strictly better
    # than blocking the server for 16s on every boot.
    # Fill mirror plans for walled VODs from archive rows + persisted proofs.
    # Background only: boot readiness never waits on a network extraction.
    try:
        if not _no_daemons_warm_skip():
            from services.cross_platform import warm_walled_plans

            warm_walled_plans()
    except Exception:
        logger.debug("walled mirror plan warm skipped", exc_info=True)

    _lifespan_ready.set()

    # Archive chat watchdog — captures live chat into the local archive
    # while saved channels are live (polls the same live-status source as
    # the live router, starts/stops the platform chat sinks, writes rows
    # through archive_db).
    try:
        if _no_daemons_warm_skip():
            pass  # no live-capture daemon on a daemon-free boot
        else:
            from services.archive_watchdog import start_archive_watchdog

            start_archive_watchdog()
            logger.info("Archive chat watchdog started")
    except Exception:
        logger.debug("Archive chat watchdog start skipped", exc_info=True)

    # Heavy per-channel cache lifecycle (owner policy, 2026-10-20): a channel
    # removed from saved_channels keeps its instant-preview media for 48h, and
    # if that window already elapsed while the app was closed, a ONE-HOUR
    # countdown starts at boot and the files go when it expires. Re-adding the
    # channel cancels it. The sweeper thread is what makes the countdown fire
    # while the app stays open, so it starts with the other boot daemons.
    try:
        from services.heavy_cache import start_sweeper

        if start_sweeper():
            logger.info("Heavy cache sweeper started")
    except Exception:
        logger.debug("Heavy cache sweeper start skipped", exc_info=True)

    # Cookies, filled from the user's own browser at boot (owner policy,
    # 2026-10-20): a preview with no cookies comes back as a single 360 rung,
    # so the engaged 1080 tier has nothing to mux. This only fills platforms
    # that have NO cookies - it never overwrites a session the extension is
    # refreshing - and it runs on a daemon thread after the warm wave, so a
    # slow browser cannot delay a boot or a preview.
    try:
        from services.browser_cookie_import import start_importer

        if start_importer():
            logger.info("Cookie auto-import scheduled")
    except Exception:
        logger.debug("Cookie auto-import start skipped", exc_info=True)

    # Archive scheduler - proactively ingests VOD metadata for every saved
    # channel (Twitch/Kick), backfills Twitch VOD chat, fetches YouTube
    # captions/subtitles, and tops up the low-priority whisper queue. First
    # pass runs immediately at boot; later passes every ~3 min and right
    # after a channel is added (kick_scheduler_pass in routers/settings).
    #
    # Under VODRIP_NO_DAEMONS=1 it must NOT start: it is the biggest daemon in
    # the process. MEASURED 2026-11-25, a "quiet" instance booted with the flag
    # read 14.14 MB/s from the 18.9 GB archive while serving ZERO requests -
    # py-spy showed the `archive-scheduler` thread inside yt-dlp channel
    # enumeration, writing WAL pages behind every latency row this audit took.
    # That is why the flag exists; a scheduler that survives it turns every
    # measurement into a measurement of the scheduler.
    try:
        if _no_daemons_warm_skip():
            logger.info("archive scheduler skipped (VODRIP_NO_DAEMONS=1): no network ingest")
        else:
            from services.archive_scheduler import start_archive_scheduler

            start_archive_scheduler(delay=_ARCHIVE_FIRST_PASS_DELAY_SEC)
            logger.info("Archive scheduler started")
    except Exception:
        logger.debug("Archive scheduler start skipped", exc_info=True)

    # App-liveness heartbeat: stamp 'app-activity' every 30s while this
    # process lives (the request middleware also stamps on traffic). The
    # detached background daemon reads this signal to know when the app is
    # closed and it should take over; the archive worker reads it to pace
    # its YouTube chat fetches. A closed app goes stale in ~120s.
    def _app_liveness_heartbeat() -> None:
        while not _warm_shutdown.wait(30.0):
            try:
                from services import archive_db

                archive_db.worker_heartbeat("app-activity", pid=os.getpid())
            except Exception:
                logger.debug("app-activity heartbeat failed", exc_info=True)

    threading.Thread(
        target=_app_liveness_heartbeat, daemon=True, name="app-activity-hb"
    ).start()

    # Detached "slow and steady" background daemon — owns scheduler ingest,
    # live-chat capture, mention/entity scanning and disk hygiene while the
    # app is closed. Spawned at every boot; its first-wins heartbeat guard
    # exits 0 when one is already alive, so restarts never duplicate it.
    # Fire-and-forget: the daemon runs its own services, nothing to join.
    try:
        spawned_bg = _spawn_detached_background()
        if spawned_bg is not None:
            logger.info(
                "Background daemon: detached supervisor spawned (pid %s)", spawned_bg
            )
        else:
            logger.debug("background daemon spawn failed/skipped")
    except Exception:
        logger.debug("background daemon spawn skipped", exc_info=True)

    # Archive jobs use the optional ASR runtime in frozen builds. The runtime
    # is NEVER downloaded from this boot path: a frozen app that merely has
    # queued work must not trigger a multi-GB download off the critical boot
    # path (asr_runtime contract). The download happens lazily on the first
    # explicit ASR/archive request — a caption stream (routers/live.py), the
    # /api/system install endpoint, or a job enqueue/search kick
    # (routers/archive.py -> start_archive_worker). If the runtime is not yet
    # installed here, _spawn_detached_worker returns None and the jobs stay
    # queued (crash-safe) until that first explicit request installs it.
    # Source builds retain the in-process fallback.
    _inprocess_pressure_guard: dict = {"guard": None}

    def _start_inprocess_pressure_guard() -> None:
        """R2 for the IN-PROCESS archive worker (the app-lifecycle half).

        The detached child is guarded by worker_server, which owns the process
        and can terminate it. The in-process fallback has no child to signal, so
        the strongest available stop is `stop_worker()`: the worker loop leaves
        at its next check and claims nothing more. A thread already inside a
        native inference cannot be terminated without terminating the API, and
        that limit is stated in runs/TC-20261022-vodrip-vram-lifecycle.md rather
        than papered over.
        """
        if _inprocess_pressure_guard["guard"] is not None:
            return
        try:
            from services.system_pressure import PressureGuard, pressure_disabled

            if pressure_disabled():
                return

            def _on_breach(metric: str, value: float) -> None:
                try:
                    from services.archive_transcribe import stop_worker

                    stop_worker()
                    logger.warning(
                        "in-process archive worker stopped by system pressure (%s=%.0f)",
                        metric,
                        value,
                    )
                except Exception:
                    logger.exception("pressure: stop_worker failed")

            _inprocess_pressure_guard["guard"] = PressureGuard(on_breach=_on_breach).start()
        except Exception:
            logger.debug("in-process pressure guard not started", exc_info=True)

    def _boot_archive_worker() -> None:
        global _archive_worker_started
        if _warm_shutdown.wait(_BOOT_WARM_GRACE_SEC):
            return
        try:
            from services import archive_db

            # A 'running' row whose owning process is gone is reclaimed on the
            # NEXT START, not only inside a consumer's claim loop
            # (archive_transcribe._claim_next_job): with no consumer alive
            # nothing else ever looks at the row, it keeps reporting progress
            # that never moves, and it holds the transcribe cap shut.
            # Measured 2026-11-09 12:48Z-12:57Z: transcribe-kick-5a2327ef sat
            # 'running' at progress 0.1015 for 9 min with no process behind it
            # (psutil census: none) and moved only when the NEXT consumer
            # booted. Same CAS the claim uses; parks only when the relaunch
            # budget is spent.
            try:
                reclaimed = archive_db.requeue_dead_owner_jobs()
                if reclaimed:
                    logger.warning(
                        "startup: released %d 'running' row(s) whose owning "
                        "process is gone", reclaimed,
                    )
            except Exception:
                logger.debug("startup dead-owner sweep failed", exc_info=True)

            # MEASURED 2026-11-24: with VODRIP_NO_DAEMONS=1 the detached spawn
            # returns None, so the route fell through to 'inprocess' and the app
            # still became a consumer — three transcribe/download threads, two
            # ffmpeg children, 8.9 % of one core and 10.3 MB written in 45 idle
            # seconds on a stack that was declared daemon-free. The flag names
            # "no daemons"; a consumer living inside the API is one.
            if _worker_boot_route(
                spawned_pid=None,
                supervisor_alive=False,
                daemons_disabled=os.environ.get("VODRIP_NO_DAEMONS") == "1",
            ) == "skipped":
                logger.info("Archive worker boot skipped (VODRIP_NO_DAEMONS=1) — dead owners still reclaimed")
                return

            pending = archive_db.has_pending_jobs()
            spawned_pid = _spawn_detached_worker() if pending else None
            # The mutex is read AFTER the spawn attempt on purpose: when a
            # supervisor is already up, _spawn_detached_worker returns None
            # without paying a boot, and this probe is what keeps the
            # in-process consumer out of its queue.
            route = _worker_boot_route(
                spawned_pid=spawned_pid,
                supervisor_alive=_detached_supervisor_alive(),
            )
            if route == "detached":
                if spawned_pid is not None:
                    logger.info(
                        "Archive worker: detached supervisor spawned (pid %s) — "
                        "in-process worker skipped", spawned_pid,
                    )
                else:
                    logger.info(
                        "Archive worker: a detached supervisor already owns the "
                        "worker mutex — in-process worker skipped"
                    )

                def _watch_detached_worker() -> None:
                    # The detached worker exits rc 0 once the queue is drained.
                    # When it is GONE — the kernel mutex is dropped and no
                    # heartbeat lands — the in-process worker takes over so
                    # jobs enqueued at runtime (search kicks, channel sync)
                    # keep a consumer.
                    #
                    # LIVENESS IS THE MUTEX, NOT THE HEARTBEAT. worker_server
                    # boots ~1s, its child imports for ~2-6s and the child's
                    # claim-time GPU-lane measurement samples free VRAM over
                    # ~60s BEFORE the first stamp, so "the heartbeat went
                    # stale" is a 45s opinion about a process that is alive
                    # and working. Measured 2026-11-09 12:56:50Z: this
                    # watchdog started a second (in-process) consumer while
                    # supervisor pid 48556 was polling, and the next reload
                    # killed that consumer mid-job. The 120s grace below is
                    # kept for the one case the mutex cannot cover: a
                    # supervisor that died before it ever claimed the mutex.
                    start = time.monotonic()
                    seen_alive = False
                    while not _warm_shutdown.is_set():
                        if _detached_supervisor_alive():
                            seen_alive = True
                        elif archive_db.worker_live(age_s=45):
                            seen_alive = True
                        elif seen_alive or time.monotonic() - start > 120:
                            break
                        time.sleep(5)
                    if _warm_shutdown.is_set():
                        return
                    if getattr(sys, "frozen", False):
                        restarted = _spawn_detached_worker()
                        if restarted is not None:
                            logger.info(
                                "Detached ASR worker exited — restarted (pid %s)",
                                restarted,
                            )
                    else:
                        try:
                            _start_inprocess_worker = __import__(
                                "services.archive_transcribe", fromlist=["start_worker"]
                            ).start_worker
                            _start_inprocess_worker()
                            _start_inprocess_pressure_guard()
                            logger.info(
                                "Detached worker exited — in-process archive worker started"
                            )
                        except Exception:
                            logger.debug("in-process worker start failed", exc_info=True)

                threading.Thread(
                    target=_watch_detached_worker, daemon=True, name="worker-watchdog"
                ).start()
                _archive_worker_started = True
            else:
                if getattr(sys, "frozen", False):
                    logger.info(
                        "ASR runtime unavailable; archive jobs remain queued until "
                        "the runtime is installed"
                    )
                else:
                    _start_inprocess_worker = __import__(
                        "services.archive_transcribe", fromlist=["start_worker"]
                    ).start_worker
                    _start_inprocess_worker()
                    _start_inprocess_pressure_guard()
                    logger.info(
                        "Archive transcribe worker started in-process (%s)",
                        "no pending jobs — nothing to detach" if not pending else "detached spawn failed — fallback",
                    )
                    _archive_worker_started = True
        except Exception:
            logger.debug("archive worker boot skipped", exc_info=True)

    def _archive_worker_allowed() -> bool:
        # The worker is the ONLY consumer of both transcribe and 'chat' jobs
        # (the twitch/kick backfill queue). live-chat is ALWAYS_ON in
        # plugin_registry: no toggle, is_enabled() answers TRUE, so chat
        # capture can enqueue at any moment and must find a consumer. This is
        # option (a) — boot whenever the always-on consumer needs it. Cheaper
        # than option (b): no transcribe gate plus a second copy of the
        # dead-owner sweep outside the boot path, and no stranded rows.
        try:
            from services.plugin_registry import is_enabled as _plugin_enabled
            return bool(_plugin_enabled("live-chat") or _plugin_enabled("transcribe"))
        except Exception:
            return False
    if _archive_worker_allowed():
        threading.Thread(target=_boot_archive_worker, daemon=True, name="archive-worker-boot").start()

    # Entity watcher — scans new transcription segments for saved words /
    # saved channels (auto mode), once at startup then every minute.
    try:
        from services.entity_watch import start_entity_watcher

        start_entity_watcher()
        logger.info("Entity watcher started")
    except Exception:
        logger.debug("Entity watcher start skipped", exc_info=True)

    # Loop beat — one tick per second from THIS loop, read by run.py's listener
    # watchdog. It exists so the watchdog can tell a starved loop (still
    # scheduling, just late) from a dead one, instead of killing a live server
    # under load and taking every open preview session with it (measured
    # 2026-10-27 19:18:18; see services/loop_beat.py).
    import asyncio as _asyncio

    from services import loop_beat as _loop_beat

    async def _beat_loop() -> None:
        while not _warm_shutdown.is_set():
            _loop_beat.beat()
            await _asyncio.sleep(_LOOP_BEAT_INTERVAL_SEC)

    _beat_task = _asyncio.create_task(_beat_loop(), name="loop-beat")
    # A STALL OBSERVER OUTSIDE THE LOOP. When the beat goes stale it dumps every
    # thread's Python stack, which is the only way to name what held the loop:
    # the 2026-11-19 kill left no stack at all (run.py's watchdog saw silent
    # probes and beat=307->307 for 34 s, then exited the process), so the cause
    # had to be argued backwards from access lines.
    #
    # NOT `loop.set_debug(True)`. With debug on, EVERY scheduled callback
    # captures its own source traceback: `Handle.__init__` -> `extract_stack` ->
    # `linecache.checkcache`, which `stat`s every cached source file. Measured
    # 2026-11-19 05:40, in this process, with a stall dump at age 2.45 s: the
    # loop thread's own frame was inside exactly that path. A diagnostic that
    # makes the loop tens of milliseconds slower per callback is measuring
    # itself, so this file must never enable it.
    _loop_beat.install_stall_dump()
    # A SILENT LOOP NOW NAMES ITSELF. install_stall_dump only fires from the
    # loop's own timer callback, so a callback blocked for 160.9 s emits nothing
    # (MEASURED 2026-11-26: `POST /api/preview/session` answered 200 sixty
    # seconds after the client aborted, and the log holds a 160.917 s hole with
    # no Python frame). The watchdog is a plain thread: it samples the loop every
    # 250 ms and, past 1 000 ms, logs the lag and the loop thread's stack —
    # `sys._current_frames()` reaches MainThread where faulthandler's 100-thread
    # cap dropped it at 204 threads.
    _loop_beat.install_lag_watchdog()

    # One `heartbeat` row a minute in `state/preview-timing.jsonl`. The ledger
    # is the product's own evidence for every latency claim; without a stamp, a
    # writer that stopped dead is indistinguishable from a product nobody
    # clicked. See services/preview_timing.py for the measured failure it
    # answers (a live reader holding the file blocked `os.replace` and every
    # row after it was lost in silence).
    try:
        from services import preview_timing as _preview_timing

        _preview_timing.start_heartbeat()
    except Exception:
        logger.debug("preview timing heartbeat skipped", exc_info=True)

    yield
    _warm_shutdown.set()
    _beat_task.cancel()
    try:
        from services import preview_timing as _preview_timing

        _preview_timing.stop_heartbeat()
    except Exception:
        logger.debug("preview timing heartbeat stop failed", exc_info=True)
    try:
        from services.preview.warm_refresher import stop as _stop_warm_refresher

        _stop_warm_refresher()
    except Exception:
        logger.debug("vod warm refresher stop failed", exc_info=True)
    try:
        from services.asr_runtime import stop_server

        stop_server()
    except Exception:
        logger.debug("ASR runtime server stop failed", exc_info=True)
    try:
        from services.entity_watch import stop_entity_watcher

        stop_entity_watcher(timeout=5.0)
    except Exception:
        logger.debug("Entity watcher stop failed", exc_info=True)
    try:
        from services.archive_watchdog import stop_archive_watchdog

        stop_archive_watchdog(timeout=6.0)
    except Exception:
        logger.debug("Archive chat watchdog stop failed", exc_info=True)
    try:
        if _archive_worker_started and not getattr(sys, "frozen", False):
            _stop_inprocess_worker = __import__(
                "services.archive_transcribe", fromlist=["stop_worker"]
            ).stop_worker
            _stop_inprocess_worker(timeout=6.0)
    except Exception:
        logger.debug("Archive transcribe worker stop failed", exc_info=True)
    try:
        from services.shutdown_util import shutdown_downloads_and_children

        logger.info("API shutdown — cancelling downloads and killing ffmpeg children")
        shutdown_downloads_and_children()
    except Exception:
        logger.exception("shutdown during API lifespan")

    # Process-lifetime singletons (report.md #4): every module-level cache in
    # services/ is built at import, so its lifetime WAS the process — "fine for
    # a single-process server", which also meant nothing owned it and no test
    # could prove it was ever released. This loop is the owner.
    #
    # Each entry is (label, module, public dispose). Modules are resolved
    # through sys.modules so a module this boot never loaded is not imported
    # just to be cleared (the rule backend/conftest.py's
    # _close_scratch_db_handles already follows). Every dispose is idempotent,
    # which is what lets the TestClient re-enter the lifespan once per test
    # without poisoning the next one.
    #
    # NOT in this list, on purpose:
    #   os_services._CHILD_PIDS — its clear IS the kill: kill_child_processes()
    #     (already called above through shutdown_downloads_and_children) takes
    #     the pid list and then clears it, so the lifetime is owned there.
    #     Clearing the set WITHOUT killing would orphan live ffmpeg children,
    #     and clearing it again after the kill is a no-op.
    #   archive_journal.reset / rl_counter.reset — documented "tests only"; the
    #     latter would drop live rate-limit counters under a running worker.
    #   probe_gate.reset — DELETES the persisted state file, i.e. it would wipe
    #     operator rate-limit memory on every restart. Not a teardown.
    #   preview/* singletons — no public dispose, and the executors there must
    #     survive lifespan re-entry (see the LIVENESS_EXECUTOR note below).
    for _label, _mod_name, _dispose_fn in (
        ("channel_cache", "services.channel_cache", "clear"),
        ("rate_budget", "services.rate_budget", "reset"),
        ("youtube_gate", "services.yt_gate", "clear_youtube_gate"),
        ("kick_gate", "services.kick_gate", "clear_kick_gate"),
        ("youtube_live_memo", "services.live_capture", "clear_youtube_live_memo"),
        ("live_upcoming_backoff", "services.live_upcoming_backoff", "reset"),
        ("encoder_detection_cache", "services.gpu_detect", "clear_encoder_detection_cache"),
        ("archive_db_connections", "services.archive_db", "close_connections"),
        ("cookie_store_connections", "services.cookie_store", "close_connections"),
    ):
        _mod = sys.modules.get(_mod_name)
        if _mod is None:
            logger.debug("shutdown: %s never loaded — nothing to dispose", _label)
            continue
        try:
            logger.debug("shutdown: disposed %s (%s)", _label, getattr(_mod, _dispose_fn)())
        except Exception:
            logger.debug("shutdown: disposing %s failed", _label, exc_info=True)
    # NOTE: LIVENESS_EXECUTOR (import-time module global like every other
    # deps.py pool) is intentionally NEVER shut down here: the TestClient
    # re-enters the lifespan per test and a shutdown would irreversibly
    # poison GET /api/health for the rest of the pytest process ("cannot
    # schedule new futures after shutdown"). Interpreter exit reclaims the
    # 4 idle threads.


app = FastAPI(title="Kick & Twitch Downloader", version=__version__, lifespan=_app_lifespan)


class _JsonGZipMiddleware:
    """Gzip the JSON the boot actually waits on; never touch a byte stream.

    Measured 2026-10-30 on a cold browser context: `GET /api/settings` answered
    **3 237 077 bytes with no Content-Encoding** and held a socket for ~390 ms
    while the first live click was racing for one (the click's media playlist
    then spent ~890 ms in the browser's connection queue while the server had
    answered it in 110 ms). JSON this size compresses about six to one.

    The decision is made from the RESPONSE HEAD, not from a path list: a media
    route answers `206` with `Content-Range`, and compressing it rewrites
    `Content-Length` while leaving `Content-Range` alone - measured as a 100-byte
    seek answered with a gzip body and no length at all, which is corrupt for
    every consuming player (`test_json_gzip_media_bypass` pins both arms).

    Two rules keep this off the critical path:

    * the verdict is reached at `http.response.start`, so a response this
      middleware will not compress (event streams, downloads, media) has its
      headers forwarded IMMEDIATELY - deferring the start until the first body
      chunk would delay the headers of every SSE stream by up to its first
      event;
    * the compression itself runs in a worker thread. `gzip.compress` of the
      3.2 MB settings payload is tens of milliseconds of CPU, and this loop is
      the one that also serves `POST /api/preview/live`.
    """

    #: Byte-streaming endpoints: never even inspected for compression.
    # /api/health is a liveness probe: its 2.5 KB of advisory fields is not
    # worth a worker-thread gzip round trip, which queued behind the settings
    # save's own to_thread work and added hundreds of ms to the probe.
    _BYPASS = (
        "/api/preview/hls/",
        "/api/previews/",
        "/api/live/",
        "/api/downloads/",
        "/api/clips/",
        "/api/health",
    )

    def __init__(self, app, minimum_size: int = 1024) -> None:  # type: ignore[no-untyped-def]
        self.app = app
        self.minimum_size = max(0, int(minimum_size))

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if not self._wants_gzip(scope):
            await self.app(scope, receive, send)
            return

        state = {"mode": "pending", "start": {}, "chunks": []}

        async def send_wrapper(message):  # type: ignore[no-untyped-def]
            kind = message["type"]
            if kind == "http.response.start":
                if not self._compressible_response_head(message):
                    # Not ours: release the head at once and forward the rest.
                    state["mode"] = "pass"
                    await send(message)
                    return
                state["mode"] = "buffer"
                state["start"] = message
                return
            if kind != "http.response.body":
                await send(message)
                return
            if state["mode"] == "pass":
                await send(message)
                return
            body = message.get("body", b"")
            more = message.get("more_body", False)
            if more:
                # A body that streams: give back the head and everything held,
                # then forward. Never hold a stream hostage.
                state["mode"] = "pass"
                await send(state["start"])
                for held in state["chunks"]:
                    await send({"type": "http.response.body", "body": held, "more_body": True})
                state["chunks"].clear()
                await send(message)
                return
            state["chunks"].append(body)
            payload = b"".join(state["chunks"])
            state["chunks"].clear()
            state["mode"] = "pass"
            encoded = b""
            if len(payload) >= self.minimum_size:
                encoded = await asyncio.to_thread(gzip.compress, payload, 1)
            if encoded and len(encoded) < len(payload):
                headers = MutableHeaders(raw=state["start"]["headers"])
                headers["content-encoding"] = "gzip"
                headers["content-length"] = str(len(encoded))
                headers.add_vary_header("Accept-Encoding")
                await send(state["start"])
                await send({"type": "http.response.body", "body": encoded})
                return
            await send(state["start"])
            await send({"type": "http.response.body", "body": payload})

        await self.app(scope, receive, send_wrapper)

    def _compressible_response_head(self, message) -> bool:  # type: ignore[no-untyped-def]
        """A whole-body `200` of JSON or text, not already encoded."""
        if message.get("status") != 200:
            return False
        headers = Headers(raw=message.get("headers") or [])
        if headers.get("content-encoding"):
            return False
        ctype = headers.get("content-type", "")
        if ctype.startswith("text/event-stream"):
            return False
        return ctype.startswith("application/json") or ctype.startswith("text/")

    @classmethod
    def _wants_gzip(cls, scope) -> bool:  # type: ignore[no-untyped-def]
        """Only an uncompressed request that advertises gzip is a candidate."""
        if scope.get("type") != "http":
            return False
        headers = Headers(raw=scope.get("headers") or [])
        if "gzip" not in headers.get("accept-encoding", "").lower():
            return False
        if headers.get("range"):
            return False
        return not str(scope.get("path", "")).startswith(cls._BYPASS)


app.add_middleware(_JsonGZipMiddleware, minimum_size=1024)


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Record HTTP errors without changing FastAPI's response contract."""
    if exc.status_code >= 400:
        from services.error_log import record_error

        record_error(
            f"http_{exc.status_code}",
            f"{request.method} {request.url.path}: {exc.detail}",
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    """Record every uncaught server/application error into the latest-500
    ring/file (services.error_log), then return a generic 500.

    No cookie/token is logged: error_log sanitizes the message and we only
    capture the request path + method, never headers or body.
    """
    from services.error_log import record_error

    detail = f"{request.method} {request.url.path}: {exc}"
    # Do NOT leak the query string — it can carry po_tokens / cookies.
    record_error("unhandled", detail)
    logger.exception(
        "Unhandled error on %s %s",
        request.method,
        request.url.path,
        extra={"vodrip_error_recorded": True},
    )
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})

# CORS: localhost-only for this desktop app (prevents cross-origin abuse).
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost",
        "http://127.0.0.1",
        "http://[::1]",
    ],
    allow_origin_regex=r"^(http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?|chrome-extension://[a-p]{32})$",
    allow_methods=["*"],
    allow_headers=["*"],
)

# The clip-assist endpoints are called by a content script whose Origin is
# genuinely https://clips.twitch.tv, and the browser preflights them (they
# carry Content-Type: application/json). The localhost-only CORSMiddleware
# above rejects that preflight with 400 "Disallowed CORS origin" before the
# @router.options handlers in routers/twitch_clips.py can ever run.
#
# Rather than widen the global policy for every route, this narrow ASGI layer
# (registered below, so it sits OUTSIDE CORSMiddleware and sees the request
# first) answers the preflight for exactly those two paths using the same
# response the routes already define. The interception test is byte-for-byte
# CORSMiddleware's own condition — OPTIONS plus an
# Access-Control-Request-Method header — so this layer is inert for plain
# OPTIONS, for GET/POST, and for every other path: those still get the
# localhost-only policy and still 400 on a disallowed origin.
_CLIP_PREFLIGHT_PATHS = frozenset({"/api/debug/clip-events", "/api/twitch/clips/record"})


class ClipPreflightMiddleware:
    """Serve the clips.twitch.tv preflight ahead of the global CORS gate."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "OPTIONS"
            and scope["path"] in _CLIP_PREFLIGHT_PATHS
            and "access-control-request-method" in Headers(scope=scope)
        ):
            response = twitch_clips._clip_cors_preflight()
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(ClipPreflightMiddleware)

assert_ytdlp_safe()

# --- rate limiter for /api/ai/ask (10 req/min, in-memory per IP) -----------
_ASK_RATE_LIMIT = 10  # requests
_ASK_RATE_WINDOW = 60.0  # seconds
_ask_hits: dict[str, list[float]] = {}
_ask_rate_lock = threading.Lock()


def _ask_rate_ok(client_ip: str) -> bool:
    """Return True if the client IP is within the rate limit window."""
    now = time.monotonic()
    cutoff = now - _ASK_RATE_WINDOW
    with _ask_rate_lock:
        hits = _ask_hits.get(client_ip, [])
        # Prune old entries
        hits = [t for t in hits if t > cutoff]
        if len(hits) >= _ASK_RATE_LIMIT:
            _ask_hits[client_ip] = hits
            return False
        hits.append(now)
        _ask_hits[client_ip] = hits
    return True

# Two-lane activity signal (user requirement): the app's interactive lane
# stamps an 'app-activity' heartbeat (throttled, fire-and-forget — never
# adds latency to a request) that the detached archive worker reads to back
# off its paced background YouTube work while the user is actively using the
# app. When the app is closed/idle the worker ramps back to heavy volume.
_ACTIVITY_STAMP_EVERY_S = 20.0
_activity_last_stamp = 0.0
_activity_stamp_lock = threading.Lock()


def _activity_stamp_due() -> bool:
    """Claim the next stamp slot (throttled); no I/O — safe on the event loop."""
    global _activity_last_stamp
    now = time.monotonic()
    with _activity_stamp_lock:
        if now - _activity_last_stamp < _ACTIVITY_STAMP_EVERY_S:
            return False
        _activity_last_stamp = now
        return True


def _stamp_app_activity() -> None:
    try:
        from services import archive_db

        archive_db.worker_heartbeat("app-activity", pid=os.getpid())
    except Exception:
        logger.debug("app-activity stamp failed", exc_info=True)


# The stamp runs on ONE dedicated daemon thread, never on a ThreadPoolExecutor.
#
# measured 2026-11-05 11:5xZ on this box: the API on :7897 accepted a TCP connect
# in 2 ms and then answered NOTHING for 60 s - /api/health, /api/registry,
# /static/index.html and / all hung - at 0.0 % CPU and 73 threads. `py-spy dump`
# put the event loop (MainThread) inside
# `_ActivityRateLimitASGI.__call__ -> ThreadPoolExecutor.submit -> with
# self._shutdown_lock, _global_shutdown_lock`, i.e. the REQUEST PATH was blocked
# acquiring a futures lock, and `_global_shutdown_lock` is process-global in
# `concurrent.futures.thread` (shared by every pool in the process). One wedged
# executor therefore silences the whole app: no health, no preview, no UI.
#
# A fire-and-forget heartbeat must not be able to do that. This transport shares
# no lock with `concurrent.futures`: a coalescing `threading.Event` plus one
# daemon thread, so a stuck stamp write can delay the stamp and nothing else.
_ACTIVITY_STAMP_EVENT = threading.Event()


def _request_activity_stamp() -> None:
    """Ask the stamp thread to write a heartbeat; never blocks, never raises."""
    _ACTIVITY_STAMP_EVENT.set()


def _activity_stamp_loop() -> None:
    while True:
        _ACTIVITY_STAMP_EVENT.wait()
        _ACTIVITY_STAMP_EVENT.clear()
        try:
            _stamp_app_activity()
        except Exception:  # the loop must outlive any one stamp
            logger.debug("app-activity stamp loop iteration failed", exc_info=True)


threading.Thread(
    target=_activity_stamp_loop, name="app-activity-stamp", daemon=True
).start()



class _ActivityRateLimitASGI:
    """Single pure-ASGI layer: rate-limit /api/ai/ask + throttled activity stamp.

    Replaces two stacked ``BaseHTTPMiddleware`` layers. Each BaseHTTPMiddleware
    wraps the request in an anyio task group and a stream hop and breaks
    streaming passthrough; both of these are no-ops for >99% of requests, so
    the tax was pure overhead on every call. As pure ASGI this is one
    transparent passthrough that only does work on the two rare branches, and
    it passes the receive/send callables straight through (no stream hop).
    Response shapes and status codes are unchanged.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "")
        path = scope.get("path", "")
        if method == "POST" and path.rstrip("/") == "/api/ai/ask":
            client = scope.get("client")
            client_ip = client[0] if client else "unknown"
            if not _ask_rate_ok(client_ip):
                from fastapi.responses import JSONResponse as _JR

                response = _JR(
                    {"detail": "Rate limit exceeded. Try again in a minute."},
                    status_code=429,
                )
                await response(scope, receive, send)
                return
        # Throttled activity stamp: never on the event loop, never blocking.
        if _activity_stamp_due():
            _request_activity_stamp()

        # HOW MANY ARE INSIDE RIGHT NOW (2026-11-09). The warm gate's `held` cell
        # reported 20-30 s for entries that no server thread was holding (py-spy:
        # zero threads in archive_db/sqlite3 in 18 of 20 dumps), because a
        # browser-queued fetch and a server-held one look identical from the page.
        # The count is two dict operations, and the header rides on the response
        # the request was already producing - the gate diffs it against its own
        # pending map to name the real holder.
        family = services_inflight.enter(path)
        try:
            inflight_now = services_inflight.snapshot()["total"]

            async def send_with_inflight(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers") or [])
                    headers.append((b"x-vodrip-inflight", str(inflight_now).encode("latin-1")))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, receive, send_with_inflight)
        finally:
            services_inflight.exit(family)


app.add_middleware(_ActivityRateLimitASGI)

# Mount static files
# Memoized root-UI bundle: (mtime_ns, size) key -> content + SHA1 ETag, so a
# "/" hit costs one stat() instead of a read + hash of the ~1MB bundle.
_INDEX_CACHE: Dict[str, Any] = {"key": None, "etag": "", "html": ""}


static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    # index.html asks for /assets/icon.ico and /assets/icon.png. In dev Vite
    # serves those from public/, but the frozen app has no Vite: / served the
    # bundle and /static was mounted, so EVERY launch logged two 404s for the
    # favicon (measured 2026-10-15 on the installed bundle). Mounting the same
    # directory at /assets makes the links resolve where they are written -
    # index.html stays untouched and dev is unaffected.
    _assets_dir = static_dir / "assets"
    if _assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="assets")

# Include routers
app.include_router(settings.router)
app.include_router(ai.router)
app.include_router(preview.router)
app.include_router(previews.router)
app.include_router(channels.router)
app.include_router(info.router)
app.include_router(live.router)
app.include_router(downloads.router)
app.include_router(system.router)
app.include_router(archive.router)
app.include_router(entities.router)
app.include_router(cookie_bridge.router)
app.include_router(disk.router)
app.include_router(subtitles.router)
app.include_router(twitch_clips.router)
app.include_router(user_events.router)
app.include_router(research.router)
app.include_router(gallery.router)


def _warm_youtube_session() -> None:
    if _no_daemons_warm_skip():
        return
    from services.ytdlp_hls import preview_fast_only_mode

    if preview_fast_only_mode():
        logger.info("YouTube session pre-warm skipped (VODRIP_PREVIEW_FAST_ONLY)")
        return
    try:
        from services.youtube_session import warm_youtube_session

        warm_youtube_session()
        logger.info("YouTube anonymous session pre-warmed")
    except Exception:
        logger.debug("YouTube session pre-warm failed", exc_info=True)


# NOTE: _warm_youtube_session is now launched from the lifespan (see the
# "Anonymous YouTube session pre-warm" block there), NOT at module scope.


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Serve bundled UI when KICK_SERVE_UI=1; otherwise redirect to Vite (dev)."""
    serve_ui = os.environ.get("KICK_SERVE_UI", "").strip() == "1"
    ui_url = os.environ.get("KICK_UI_URL", "http://localhost:5173").strip()
    if not serve_ui:
        return HTMLResponse(
            f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0;url={ui_url}">
<title>VOD.RIP 🪦</title></head>
<body style="font-family:system-ui;background:#09090b;color:#fafafa;padding:2rem">
<p>Redirecting to the UI at <a href="{ui_url}" style="color:#53fc18">{ui_url}</a>…</p>
<p style="color:#a1a1aa;font-size:0.875rem">API is on this port ({os.environ.get("PORT", "7897")}).
Run <code>npm run dev</code> for API + UI, or set <code>KICK_SERVE_UI=1</code> after <code>npm run build-copy</code>.</p>
</body></html>""",
            headers={"Cache-Control": "no-store"},
        )
    index_file = static_dir / "index.html"
    if index_file.exists():
        # Stat-keyed memo (audit: re-reading + SHA1 of the ~1MB bundle per
        # request is wasted work; the bundle is immutable between builds).
        # unlocked module dict — worst case under a race is two
        # threads computing the same value; upgrade path: threading.Lock.
        global _INDEX_CACHE
        st = index_file.stat()
        key = (st.st_mtime_ns, st.st_size)
        if _INDEX_CACHE["key"] != key:
            content = index_file.read_text(encoding="utf-8")
            etag = '"%s"' % hashlib.sha1(content.encode("utf-8")).hexdigest()
            _INDEX_CACHE.update(key=key, etag=etag, html=content)
        etag = _INDEX_CACHE["etag"]
        # no-cache + ETag: browser keeps the 1MB single-file bundle, revalidates
        # with a cheap 304 instead of re-downloading it on every cold open.
        if request.headers.get("if-none-match") == etag:
            return Response(
                status_code=304, headers={"Cache-Control": "no-cache", "ETag": etag}
            )
        return HTMLResponse(
            _INDEX_CACHE["html"], headers={"Cache-Control": "no-cache", "ETag": etag}
        )
    return HTMLResponse(
        "<h1>Kick & Twitch Downloader</h1>"
        "<p>Frontend not found. Run <code>npm run build-copy</code> then set <code>KICK_SERVE_UI=1</code>, "
        f"or open <a href=\"{ui_url}\">{ui_url}</a>.</p>"
    )


# No `__main__` here on purpose: `backend/run.py` is the ONE entry point
# (it owns the port guard, the banner, the bind address and the listener
# watchdog). This module is imported, never executed as a script - a second
# `python app.py` entry duplicated the guard and could double-bind the port.
