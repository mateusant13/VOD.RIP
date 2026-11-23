"""
Shared application state — managers, executors, and constants.

This module is the single place where top-level singletons are created so
that every router / service can import them without circular dependency
issues.  It mirrors what used to live at the top of ``main.py``.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

from services.download_manager import DownloadManager
from services.settings import SettingsManager

# ── Application-level singletons ────────────────────────────────────────

settings_mgr = SettingsManager()
download_mgr = DownloadManager(max_workers=4)
download_mgr.apply_settings(settings_mgr)

# ── Preview manager ────────────────────────────────────────────────────
# Exported LAZILY (PEP 562) and never imported at module level here. The eager
# import closed a cycle that killed any import of `services.preview.session`
# done before `deps`: that module builds `_manager` at module scope, which
# resolves `preview_root()` -> `data_dir()` -> `from deps import settings_mgr`
# while `services.preview` is still mid-init, so the eager line asked a
# half-built package for `_manager` and raised
# `ImportError: cannot import name '_manager'`. Measured 2026-10-25 (cwd
# backend/): `py -3.11 -c "import services.preview.session"` exited 1 with
# exactly that traceback; after this change it exits 0 with rc=0 in ~1 s.
# `from deps import preview_manager` keeps working — the import system falls
# back to module `__getattr__` for a missing module attribute.
def __getattr__(name: str):
    if name == "preview_manager":
        from services.preview_service import _manager as manager

        return manager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Import side-effect: register the download manager so shutdown_util
# can cancel downloads without a circular import.
from services._app_state import set_download_manager
set_download_manager(download_mgr)

# ── Thread-pool executors ───────────────────────────────────────────────
# Metadata fetches use their own pool so hung yt-dlp downloads
# cannot starve /api/info/* and /api/channel/videos.
INFO_EXECUTOR = ThreadPoolExecutor(max_workers=24, thread_name_prefix="info")
# 16 concurrent channel extractions is over-subscription on a 20-core box: each
# one is a yt-dlp CHILD PROCESS, so the wave ran 16 python subprocesses and a
# click landing in it paid for all of them (measured 2026-11-07 with the wave
# forced 3-wide: the card took 3 113 ms and the same arm without the wave's
# competition 1 286 ms; with 16 extractions alive the preview's own 115 ms
# session creation has no free core). 6 leaves the box usable while the grid
# still fills. Override with VODRIP_CHANNEL_WORKERS for measurement.
CHANNEL_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("VODRIP_CHANNEL_WORKERS", "6") or "6")),
    thread_name_prefix="channel",
)
# User-initiated channel browsing (the clips/VOD/streams route's own platform
# fetches) gets its OWN pool, for the reason the preview split has its own:
# a click queued behind background work is indistinguishable from a slow click.
#
# MEASURED DEFECT (2026-11-20, owner: "fui clicar pra ver os clips no filtro de
# clips, e ficou carregando pra sempre"). CHANNEL_EXECUTOR is not only the
# route's fetch pool: it is also the fire-and-forget sink for this router's own
# background work, and that work is not short:
#   * `_run_original_backfill` (routers/channels.py) submits the WHOLE
#     `backfill_original_titles(limit=100)` crawl to it. Per-video cost is
#     `_original_throttle_wait()` = 1.5 s min gap, and the route fires one such
#     backfill per YouTube-bearing channel/videos response it serves. Measured
#     with the real function and only the innertube leaf stubbed
#     (runs/probe-channel-worker-evidence.py): 8 candidates = 6.0 s in ONE
#     worker; the route's limit=100 extrapolates to 76 s, with NO wait_for and
#     NO cancellation around it.
#   * `_bg_refresh` submits a full-depth walk per cold platform.
# A 51-channel grid wave (`runIncrementalChannelSync`: 3 requests per channel)
# therefore fills all 6 workers with minute-long backfills. The user's clips
# request lands in `_work_queue` and its wait_for clock starts at SUBMIT, so it
# expires having never run: measured 20 002 / 20 003 ms with 0 clips and
# "Clip fetch timed out — try again" on BOTH Kick and Twitch, versus 3 645 ms
# (Twitch) and 375 ms (Kick) standalone, and `/api/health` reporting
# `channel: {queued: 8, busy: 6, max: 6}` throughout.
#
# 6 workers, matching CHANNEL_EXECUTOR: the pool only ever serves one page-size
# fetch per platform per request, and the clips route additionally caps how
# long a platform may hold a worker (CHANNEL_RESPONSE_BUDGET_SEC below).
USER_CHANNEL_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("VODRIP_USER_CHANNEL_WORKERS", "6") or "6")),
    thread_name_prefix="channel-user",
)
# The clips click gets a THIRD pool, and this one exists because a probe
# falsified the first two.
#
# USER_CHANNEL_EXECUTOR removed the background crawl from the click's path, but
# the grid wave rides the SAME routes (`runIncrementalChannelSync`, src/App.tsx:
# 3 requests per saved channel — vods, clips, streams — capped at 2-6 in flight,
# 51 channels = 117-153 requests). Measured 2026-11-20 with 10 channels forced
# cold (runs/probe-channel-under-load.py): `channel-user: {queued: 24, busy: 6}`
# while the background pool sat at `queued: 0`. The wave does not arrive as
# "background work" on a different code path — it IS `/api/channel/clips` and
# `/api/channel/videos` — so no amount of server-side pool splitting separates
# it from the click except splitting the CLIPS route from the VODS route.
#
# It is a small pool on purpose: a clips fetch is 1-3 platform tasks per request
# (Twitch clips 3 645 ms, Kick clips 375 ms, YouTube shorts 4 847 ms warm), and
# CHANNEL_RESPONSE_BUDGET_SEC caps how long any of them can hold the answer, so
# 4 workers drain a wave's clip share without ever approaching the box's core
# budget.
CLIP_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("VODRIP_CLIP_WORKERS", "4") or "4")),
    thread_name_prefix="channel-clip",
)
# Preview operations (session create/seek/quality/stream) run on their own
# pool so the user's click is never queued behind batch warm tasks.
PREVIEW_EXECUTOR = ThreadPoolExecutor(max_workers=12, thread_name_prefix="preview")
# Media proxying - every HLS fragment, key, init segment, rewritten playlist and
# the master manifest the player pulls - runs on its OWN pool.
#
# It used to share PREVIEW_EXECUTOR with create_session, and that is a queue the
# user feels: a playing preview keeps 6-10 workers busy with upstream transfers,
# a couple of open popups fill the rest, and the next click waits behind all of
# it. Measured 2026-10-20 on the live app: POST /api/preview/session took 52.7 s
# cold for a Twitch VOD whose own resolve is 0.86 s in isolation, while the
# identical request 30 s later answered in 3.1 s. The work was never slow; it
# was queued behind segment I/O.
#
# Segment fetches are also the calls that can legitimately sit on a socket for
# a long time (a CDN stall), which is exactly what must never happen in front
# of a click. 32 workers: a browser opens ~6 connections per host and users run
# several previews at once; the work is I/O-bound and mostly waiting.
PREVIEW_STREAM_EXECUTOR = ThreadPoolExecutor(
    max_workers=32, thread_name_prefix="preview-stream"
)
# Preview panel reads may wait on SQLite's 10s busy timeout while archive
# backfill writes are active. Keep that wait isolated from metadata and
# user-facing preview pools; the FastAPI event loop must never run panel DB IO.
#
# 16, not 4. The panel is a GRID: one channel selection opens ~6 lists at once
# (one per filter x platform) and each list can wait up to the 10 s SQLite busy
# timeout. Measured 2026-11-22 with the owner's 5-popup load running: the owner's
# sweep saw `GET /api/channel/videos` hit its 20 s client timeout twice on rows
# whose own cost is 0.5-1.1 s, and a probe that filled all 4 workers measured the
# next queued panel task starting only after the blockers finished. The work is
# DB-read + one upstream list fetch, so extra workers cost memory, not CPU.
PANEL_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="panel")
# Live preview sessions (POST /api/preview/live + rotate) run on their own
# small pool: the live POST must never queue behind slow/stuck VOD
# create_session extracts on PREVIEW_EXECUTOR — the popup's stall budget is
# 8s, and live creates are pure CDN fetches (no yt-dlp), so 4 workers keep
# the badge click playable even while VOD previews are saturated.
LIVE_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="live")
# Background YouTube warm jobs (startup wave, channel-list, hover/batch).
# Dedicated pool: bulk warms must never saturate INFO_EXECUTOR (208+ queued
# startup jobs starved user clicks) and never compete with the user-facing
# preview path (PREVIEW_EXECUTOR is isolated). 8 workers: authenticated
# (cookies+POT) resolves land in ~1s, so the startup wave drains in seconds.
WARM_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="warm")
# User-intent YouTube warms (hover/scroll/paste) + their spawned head/preflight
# downloads. Separate pool so a 50+ job startup storm can never make a
# gesture warm wait minutes (observed: 12 min queue behind the storm, then the
# extract hit YouTube's bot-gate — the worst of both worlds).
GESTURE_WARM_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="warm-gesture")
# Native OS actions (Explorer, folder picker) — keep off the default pool so
# downloads/metadata work cannot queue "show in folder" behind long tasks.
OS_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="os")
# Liveness probes (/api/health _probe, /api/info, /api/asr/runtime reads) —
# the supervisor/watchdog path. Dedicated tiny pool so a burst of the app's
# own asyncio.to_thread work (every remaining to_thread site shares the
# DEFAULT executor) can never queue the health probe behind app work and
# fake a dead app (the old watchdog-restart failure class). 4 workers:
# the pool runs only sub-second reads — the multi-minute ASR install goes
# to the default pool. Module-global like every pool here: never shut down
# at request/lifespan scope; interpreter exit reclaims the idle threads.
# Context note: loop.run_in_executor does NOT copy contextvars (to_thread
# does), so no ContextVar-dependent call belongs on these endpoints.
LIVENESS_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="liveness")

# /api/health alone. It is the ONE liveness endpoint that can block for
# busy_timeout: its probe reads archive_db, and a settings save holding the
# write lock pins the shared connection for up to 10s (archive_db opens with
# timeout=10.0 / PRAGMA busy_timeout=10000). Running it off-loop stopped it
# freezing the EVENT LOOP, but it still occupied a LIVENESS worker for the
# whole spin — and with 4 workers, saturated health probes queue the
# lock-free endpoints (/api/asr/runtime is a pure filesystem stat and needs
# no lock at all) behind the very stall they exist to report. That is
# head-of-line blocking: the measured symptom was /api/asr/runtime answering
# in 1156ms against a 100ms liveness budget while it did no blocking work.
# This is the mirror of the rule already applied to the ASR install ("never
# LIVENESS: 4 install calls would saturate the 4 liveness workers and queue
# /api/health behind app work"). Same reasoning, opposite endpoint.
# Module-global, never shut down at request/lifespan scope, like every pool.
# 6 workers, not 2. Measured 2026-10-13: the API was being killed by its own
# supervisor while it was demonstrably working, and this pool was the last link.
# The busy_timeout above is 10s, so TWO concurrent WAL-busy probes occupy the
# whole pool and a third - the supervisor watchdog, or the frontend status poll -
# queues for up to 20s and reads as a dead app. Six workers absorb five
# simultaneous stalled probes and still cannot starve LIVENESS, because the pool
# is dedicated and runs only sub-second reads. The isolation argument above is
# preserved; only the depth changes. (The supervisor now also requires sustained
# silence before restarting, so the two fixes are independent.)
HEALTH_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="health")

# ── Warm-work global cap ────────────────────────────────────────────────
# Boot warm storm spans WARM(3)+GESTURE(2)+FULL(1)+ANON(2)+sync-wave(2) and
# every warm job runs a yt-dlp extract and/or an ffmpeg mux — a 50+ URL
# startup wave could otherwise run ~60 concurrent yt-dlp/ffmpeg processes on
# one user PC. Every warm _run body (warm.py, session.py prog-head warm,
# app.py sync wave) holds this semaphore around its heavy section, capping
# total warm extract/mux work at 8 regardless of which executor it lands on.
# User-click paths (create_session / PREVIEW_EXECUTOR / live paths) never
# acquire it — clicks stay responsive while the warm queue drains.
WARM_WORK_SEMAPHORE = threading.BoundedSemaphore(8)

# ── Full-mux (DISK WRITER) cap ──────────────────────────────────────────
# `WARM_WORK_SEMAPHORE` bounds the COUNT of warm jobs, not what they do: eight
# permits mean eight full-VOD muxes may run at once, each writing a
# multi-hundred-MB file through ffmpeg. Measured 2026-11-07 by the box's own
# watcher during an owner-visible stutter: `background_server.py` was the top
# disk contestant at 9.5 MB/s with 9 requests in service (>=8), and the only
# unbounded writer in this process is this path — `kickoff_youtube_full_mux_warm`
# starts one raw daemon thread per video (warm.py:981) and the semaphore above
# is the only thing standing between it and the disk.
#
# ONE mux writes at a time. A mux is a background warm whose deadline is
# "eventually": serialising it costs the WARM nothing the user can see, and it
# removes the concurrent-disk-writer class from the interactive path entirely.
FULL_MUX_SEMAPHORE = threading.BoundedSemaphore(1)

# ── Per-thread COM (Windows shell) ─────────────────────────────────────
_shell_com_local = threading.local() if os.name == "nt" else None

# ── Channel-browsing constants ─────────────────────────────────────────
# How many days back the channel browser looks by default.
CHANNEL_DAYS_DEFAULT = 14
# Hard ceiling on results per platform.
CHANNEL_LIMIT_MAX = 250
CHANNEL_CLIP_LIMIT = 25
CHANNEL_CLIP_MAX_DURATION_SEC = 60
CLIP_FETCH_TIMEOUT_SEC = 20
CHANNEL_VOD_FETCH_TIMEOUT_SEC = 20
# Ceiling on the WHOLE channel answer (clips and videos alike), and the reason
# it exists next to the per-platform CLIP_FETCH_TIMEOUT_SEC above.
#
# The per-platform timeout bounds each platform's own wait, but the three
# platform tasks run CONCURRENTLY and the route awaits all of them, so one
# starving platform (YouTube shorts: 4847 ms warm, 70.2-187.8 s cold with
# enrichment — see YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC) holds the merged answer
# for its own full budget even when Twitch and Kick already have clips in hand.
# Measured 2026-11-20 before this constant: `summit1g` on 3 platforms answered
# in 30 031 ms with 25 clips and `per_platform_errors={"YouTube": "Shorts fetch
# timed out — try again"}` — Kick and Twitch had been ready for ~25 s of it.
#
# So the route waits for the fastest platforms only and reports the rest
# honestly: whatever has answered by this deadline is merged and served, and any
# platform still running is reported in `per_platform_errors` as timed out. The
# work itself keeps running (an executor future cannot be cancelled) — this
# bounds the ANSWER, never the crawl.
#
# 10 s sits above every measured fast path (Twitch clips 3 645 ms, Kick clips
# 375 ms, YouTube shorts warm 4 847 ms) and below the frontend's own
# BACKGROUND_FETCH_TIMEOUT_MS = 20 000 (src/hooks/useChannelRefresh.ts), which
# aborts the request client-side. An answer that arrives after the client has
# given up is not an answer.
CHANNEL_RESPONSE_BUDGET_SEC = 10
# Ceiling on the user-visible wait for a YouTube channel fetch. It bounds
# ONLY the wait: the fetch runs on CHANNEL_EXECUTOR via run_in_executor, so
# when asyncio.wait_for fires the yt-dlp crawl CONTINUES in its thread (an
# executor future cannot be cancelled) — moving this number moves the error
# message, never the work. Measured 2026-10-13 against live YouTube from
# fresh processes: cold /videos delta 6.4-25.5s (n=4), big-channel deep page
# 44.4s (@jynxzi, playlistend=750), cold /shorts 70.2-187.8s (the RSS-union
# probes), warm browse 0.00ms from the L1 cache / 1.35ms from the disk index.
# NOT the launcher watchdog's number: that watchdog polls /api/info every
# 15s and restarts after 3 misses — a 45s horizon of EVENT-LOOP
# unresponsiveness — and a fetch in this pool cannot cause a miss. 30s keeps
# the user's "timed out — try again" ahead of that horizon; the invariants
# are pinned by tests/test_youtube_channel_fetch_timeout.py.
YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC = 30
# Delta refresh: after the disk index is warm, refreshes fetch only the
# newest N items per platform and merge — never the full list again.
CHANNEL_DELTA_LIMIT = 25
# Snapshot freshness windows per platform. YouTube's yt-dlp extract is the
# expensive one (4-20s, globally serialized) — it runs at most this often
# per channel in the background.
KICK_CHANNEL_FRESH_SEC = 600
TWITCH_CHANNEL_FRESH_SEC = 600
YOUTUBE_CHANNEL_FRESH_SEC = 1800

# ── Pool backlog ────────────────────────────────────────────────────────
# Every pool above exists because a MEASURED starvation event named it (the
# preview-stream split, the health split, the gesture-warm split...). None of
# them exposed its own backlog, so the first visible symptom of a saturated pool
# was always a user miss ("the click took 3 s") and the only way to tell a QUEUED
# click from a SLOW one was a thread dump. This makes the numerator readable.
_POOLS: tuple[tuple[str, "ThreadPoolExecutor"], ...] = (
    ("info", INFO_EXECUTOR),
    ("channel", CHANNEL_EXECUTOR),
    ("channel-user", USER_CHANNEL_EXECUTOR),
    ("channel-clip", CLIP_EXECUTOR),
    ("preview", PREVIEW_EXECUTOR),
    ("preview-stream", PREVIEW_STREAM_EXECUTOR),
    ("panel", PANEL_EXECUTOR),
    ("live", LIVE_EXECUTOR),
    ("warm", WARM_EXECUTOR),
    ("warm-gesture", GESTURE_WARM_EXECUTOR),
    ("os", OS_EXECUTOR),
    ("liveness", LIVENESS_EXECUTOR),
    ("health", HEALTH_EXECUTOR),
)


def executor_pressure() -> dict[str, dict[str, int]]:
    """Queued + live worker count per pool. Pure memory read, never raises.

    ``qsize`` is approximate by contract, which is enough here: the question is
    "is anything waiting behind this pool", not "how many bytes".

    ``busy`` is ``len(pool._threads)``: threads spawned and still alive. It is
    NOT "currently running a task", and that distinction bit this ticket — six
    alive workers with eight queued was read as "all six blocked by a resolver",
    when a ThreadPoolExecutor never retires an idle thread, so an IDLE pool also
    reports ``busy == max`` (measured 2026-11-20 on the live API,
    runs/probe-channel-pool.py: the idle pool reported ``{queued: 0, busy: 6,
    max: 6}`` in every sample of a 30 s run).

    The honest source for "all workers busy" is ``queued > 0``: a task is only
    queued when no thread was free to take it. Two other candidates were
    measured and REJECTED as instruments: ``_idle_semaphore._value``
    over-counts monotonically — a 4-worker pool that parked, drained and parked
    again reported ``idle_sem=5`` — and frame introspection over
    ``sys._current_frames()`` reports stale frames (4 "running" on a fully
    drained pool). ``queued`` plus the pool's own ``max`` is the pair that
    cannot lie, so that is the pair the acceptance evidence reads.
    """
    out: dict[str, dict[str, int]] = {}
    for name, pool in _POOLS:
        try:
            out[name] = {
                "queued": int(pool._work_queue.qsize()),
                "busy": len(pool._threads),
                "max": int(pool._max_workers),
            }
        except Exception:  # noqa: BLE001 - a diagnostic must never break health
            continue
    return out
