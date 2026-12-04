"""
Archive routes — read/write the local SQLite store (chat, transcripts, video
index, dedupe, job queue). Consumers: ingestion adapters (YouTube/Twitch/Kick)
and the search UI.
"""
import asyncio
import json
import logging
import math
import re
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Depends
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from services import archive_db, archive_twitch, queue_policy
from services.raw_json import raw_json
from services.search_gate import WorkGate
from services.archive_scheduler import TRANSCRIBE_PRIORITY_HIGH, _chat_job_guard


logger = logging.getLogger(__name__)


class _StreamSink:
    """NDJSON sink shared by the local search handler and its stream route."""

    def __init__(self, queue: asyncio.Queue) -> None:
        self.queue = queue
        self.loop = asyncio.get_running_loop()
        self.thread = threading.current_thread()

    def _put(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        if threading.current_thread() is self.thread:
            self.queue.put_nowait(line)
        else:
            # archive_db.search runs in a worker thread; asyncio.Queue is not
            # thread-safe, so pass flushes hop back onto the request loop.
            self.loop.call_soon_threadsafe(self.queue.put_nowait, line)

    def hits(self, source: str, rows: list[dict]) -> None:
        self._put({"kind": "hits", "source": source, "hits": rows})

    def meta(self, payload: dict) -> None:
        self._put({"kind": "meta", **payload})


def _no_stream_sink() -> None:
    return None

# Hard ceiling on ONE local /api/archive/search call. See the wait_for at the
# call site for the reasoning; the remote sibling uses 25s for a network
# round-trip, the local pass only touches a local SQLite file, so it gets a
# slightly larger budget.
_SEARCH_TIMEOUT_S = 30.0

# Search and its advisory moment pass are the only multi-second SQLite reads on
# this API. They get their own bounded pools: the loop's default pool also runs
# plugins, settings and gzip, so an unbounded burst of searches there starved
# those routes for seconds (measured 2026-11-25 at 40 users).
_SEARCH_GATE = WorkGate(2, "archive-search")
_MOMENT_GATE = WorkGate(1, "archive-moment")


def _start_frozen_archive_worker() -> None:
    """Start the optional worker after a job is queued in the frozen app."""
    if not getattr(sys, "frozen", False):
        return
    try:
        from services.asr_runtime import start_archive_worker

        start_archive_worker()
    except Exception:
        logger.warning("could not start optional archive worker", exc_info=True)
router = APIRouter(tags=["archive"])


# --- Twitch chat backfill (background) --------------------------------------

# A full 12h VOD has tens of thousands of comments; backfill_chat's default
# max_messages=200 would stop a real VOD at 200 rows (TwitchProbe-verified:
# 211 GQL pages across 6 VODs, zero 429s). Re-runs are incremental and
# idempotent (seed = MAX(messages.offset_sec)), so a big cap only ever
# fetches what is still missing.
_BACKFILL_MAX_MESSAGES = 100_000  # platform ceiling — see BACKFILL_MAX_MESSAGES

_backfill_inflight: set[str] = set()  # video_ids currently backfilling
_backfill_lock = threading.Lock()     # guards the set + throttle clock
_last_auto_kick = 0.0                 # monotonic clock of the last auto-kick
# Preview-panel progress (0..1) for in-flight runs — written by the worker
# thread after every stored page, read under the lock by the panel endpoint.
_backfill_progress: dict[str, float] = {}
_AUTO_KICK_MIN_GAP_S = 15.0           # min seconds between auto-kicks
_AUTO_KICK_LIMIT = 2                  # newest chat-less videos per search
# Completion cooldown: a chat-less VOD (comments disabled / purged) would
# otherwise be re-kicked on every search; remember recent attempts so
# auto-kick skips them for a while. Manual backfill is never throttled.
_backfill_attempted_at: dict[str, float] = {}
_BACKFILL_COOLDOWN_S = 600.0
# P2-6: consecutive failed resume attempts per video (interactive lane).
# A permanently-unresumable tail (the API answers the same service error
# at the same offset forever) must not re-kick every _BACKFILL_COOLDOWN_S
# indefinitely — after the limit the panel status goes 'idle' and the
# auto-kicks stop (manual backfill stays available). Reset on any fetch
# that actually made progress or reached a terminal state.
_backfill_failed_resumes: dict[str, int] = {}
_BACKFILL_FAILED_RESUME_LIMIT = 3
# Ceiling on concurrent auto-backfill tasks: without it a large library kicks
# one task per candidate in a single pass and every one of them downloads or
# transcribes at once (perf_offenders TASK-PER-TICK, 2026-11-08).
_BACKFILL_MAX_INFLIGHT = 4

# Transcript enrichment (search-v2): same global-throttle + per-video
# cooldown shape as chat backfill, on its OWN clock so the two halves never
# starve each other. NOT gated on worker_live(): a frozen app starts the
# optional worker itself after enqueueing (see _start_frozen_archive_worker
# and _transcribe_candidates).
_last_transcribe_kick = 0.0
_TRANSCRIBE_MIN_GAP_S = 30.0
_transcribe_attempted_at: dict[str, float] = {}
_TRANSCRIBE_COOLDOWN_S = 600.0
_TRANSCRIBE_FAILED_FRESH_S = 3600.0
_TRANSCRIBE_LIMIT = 1
# How far down the ranked candidate list the archive_path stat() probe walks
# before giving up (see _transcribe_candidates).
_TRANSCRIBE_PROBE_CAP = 10
_transcribe_lock = threading.Lock()

# YouTube chat display-name resolution: lazy, throttled, fire-and-forget.
# A USER-filter search warms the first batch of author channel ids; resolved
# names are cached in messages.display_name and matched on later searches.
# Bot-walled (503) resolutions fail inside the worker and retry next run.
_display_name_lock = threading.Lock()
_display_name_last_run: float = 0.0
_DISPLAY_NAME_COOLDOWN_S = 120.0
_DISPLAY_NAME_BATCH = 20


def _maybe_resolve_display_names() -> None:
    """Fire one bounded display-name resolution batch, at most every
    _DISPLAY_NAME_COOLDOWN_S. Never blocks the search response."""
    global _display_name_last_run
    now = time.time()
    with _display_name_lock:
        if now - _display_name_last_run < _DISPLAY_NAME_COOLDOWN_S:
            return
        _display_name_last_run = now
    threading.Thread(
        target=_resolve_display_names_worker,
        daemon=True,
        name="yt-display-names",
    ).start()


def _resolve_display_names_worker() -> None:
    try:
        from services.archive_ytdlp import resolve_youtube_display_names

        n = resolve_youtube_display_names(_DISPLAY_NAME_BATCH)
        if n:
            logger.info("resolved %d youtube chat display name(s)", n)
    except Exception:
        logger.debug("display-name resolution skipped", exc_info=True)


def _set_backfill_progress(video_id: str, progress: float) -> None:
    with _backfill_lock:
        _backfill_progress[video_id] = progress


async def _run_backfill(
    video_id: str, channel: str, seed_offset_sec: Optional[float] = None
) -> None:
    """Background task: run backfill_chat in a worker thread; drop the
    in-flight marker and stamp the completion time on exit."""
    _set_backfill_progress(video_id, 0.0)
    result = None
    try:
        result = await asyncio.to_thread(
            archive_twitch.backfill_chat,
            channel, video_id,
            max_messages=_BACKFILL_MAX_MESSAGES,
            seed_offset_sec=seed_offset_sec,
            progress_cb=lambda p: _set_backfill_progress(video_id, p),
        )
    except Exception:
        logger.exception("chat backfill failed for twitch/%s", video_id)
    finally:
        with _backfill_lock:
            _backfill_inflight.discard(video_id)
            _backfill_attempted_at[video_id] = time.monotonic()
            _backfill_progress.pop(video_id, None)
            if result is None:
                # The resume fetch failed — count it (P2-6); after
                # _BACKFILL_FAILED_RESUME_LIMIT consecutive failures the
                # panel stops polling and the auto-kicks stop.
                _backfill_failed_resumes[video_id] = (
                    _backfill_failed_resumes.get(video_id, 0) + 1
                )
            elif result.get("stopped") in ("end_of_chat", "max_messages", "already"):
                # The tail is resumable after all (or terminal) — clear the
                # failure streak. 'busy'/'queued' leave it unchanged (no
                # fetch actually ran).
                _backfill_failed_resumes[video_id] = 0
        # Bulk chat inserts leave the FTS index fragmented; merge after every
        # completed backfill (manual or auto) so searches stay fast. ONLY the
        # index the backfill wrote (`messages_fts`): a chat backfill never
        # touches `transcripts_fts`, and the merge itself is page-bounded
        # (archive_db._FTS_MERGE_PAGE_CEILING, 32 MiB) instead of the
        # whole-index 'optimize' this used to run.
        #
        # OFF THE EVENT LOOP. Measured 2026-10-13 with py-spy against a silent API
        # process, and this was the MainThread itself:
        #
        #   Thread 44784 (active): "MainThread"
        #       execute (services/archive_db.py:1760)
        #       optimize_fts (services/archive_db.py:4516)
        #       _run_backfill (routers/archive.py:172)
        #       _run (asyncio/events.py:84)
        #
        # The function already offloads the backfill with asyncio.to_thread two
        # lines above, then ran the FTS merge inline. The merge rewrites index
        # pages - millions of docs here - and on the loop that means
        # /api/health cannot answer at all until it finishes, so the supervisor
        # restarts an API that was only merging an index.
        try:
            await asyncio.to_thread(
                archive_db.optimize_fts, tables=("messages_fts",)
            )
        except Exception:
            logger.exception("fts merge failed after backfill")


def _kick_backfill(
    video_id: str,
    channel: str,
    seed_offset_sec: Optional[float] = None,
    *,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> str:
    """Start a background Twitch chat backfill; returns the status word.

    ``loop`` is supplied by the preview panel when this synchronous function
    runs in PANEL_EXECUTOR. The DB guards stay in that worker while the
    coroutine is submitted safely back to the request loop.

    'queued' — task started now; 'running' — already in flight;
    'already' — chat rows exist or a chat job (queued/running/done marker)
    already covers the video, nothing to do; 'failed' — could not start."""
    if not (channel or "").strip():
        return "failed"
    with _backfill_lock:
        if video_id in _backfill_inflight:
            return "running"
    # Shared scheduler guard: has_chat / queued / running / done (the done
    # row on a chat-less VOD is the terminal no-chat marker). retry_fresh_
    # failed=True: an explicit kick (manual endpoint, ingest, preview) is
    # the user asking NOW — a recently-failed row is retried, not ignored.
    if _chat_job_guard("twitch", video_id, retry_fresh_failed=True):
        return "already"
    with _backfill_lock:
        if video_id in _backfill_inflight:
            return "running"
        _backfill_inflight.add(video_id)
    coroutine = None
    try:
        running_loop = asyncio.get_running_loop() if loop is None else None
        coroutine = _run_backfill(
            video_id, channel, seed_offset_sec=seed_offset_sec
        )
        if loop is not None:
            asyncio.run_coroutine_threadsafe(coroutine, loop)
        elif running_loop is not None:
            running_loop.create_task(coroutine)
        return "queued"
    except Exception:
        logger.exception("could not start chat backfill for twitch/%s", video_id)
        with _backfill_lock:
            _backfill_inflight.discard(video_id)
        # If task submission failed before ownership transferred to a loop,
        # close the coroutine so the failed request does not leak it.
        if coroutine is not None:
            coroutine.close()
        return "failed"

def kick_preview_backfill(
    platform: str,
    video_id: str,
    offset_sec: Optional[float] = None,
    *,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> str:
    """Throttled single-video Twitch chat backfill on preview open.

    All validation, status, and archive reads are synchronous so callers can
    place this function in PANEL_EXECUTOR. When ``loop`` is provided, only
    coroutine submission crosses back to that event loop.

    Mirrors _maybe_auto_backfill's gates on ONE video: numeric (non-watchdog)
    id, an archived row with a channel, and the same shared auto-kick
    throttle + per-video cooldown clocks, so preview and search kicks share
    one budget. *offset_sec* (the client playhead) seeds the sweep so
    near-playhead chat arrives first (see backfill_chat). Returns the
    _kick_backfill status word
    ('queued'/'running'/'already'/'failed'), or '' when no kick applies
    (wrong platform, synthetic id, unknown video, throttled, or cooldown)."""
    global _last_auto_kick
    if (platform or "").strip().lower() != "twitch":
        return ""
    if not video_id or not re.fullmatch(r"[0-9]+", video_id):
        return ""
    row = archive_db.query(
        "SELECT channel FROM videos WHERE platform='twitch' AND video_id=?",
        (video_id,),
    )
    if not row or not (row[0]["channel"] or "").strip():
        return ""
    # A chat job already covers the video (queued/running, or the done
    # no-chat marker) — the kick would be a no-op, so don't consume the
    # shared throttle or spawn a pointless task. retry_fresh_failed=True:
    # opening the preview IS the user asking for chat now.
    if _chat_job_guard("twitch", video_id, retry_fresh_failed=True):
        return ""
    now = time.monotonic()
    with _backfill_lock:
        if now - _last_auto_kick < _AUTO_KICK_MIN_GAP_S:
            return ""
        if now - _backfill_attempted_at.get(video_id, 0.0) < _BACKFILL_COOLDOWN_S:
            return ""
        if _backfill_failed_resumes.get(video_id, 0) >= _BACKFILL_FAILED_RESUME_LIMIT:
            return ""  # P2-6: N failed resumes — no more auto-kicks
    status = _kick_backfill(
        video_id,
        row[0]["channel"],
        seed_offset_sec=offset_sec,
        loop=loop,
    )
    if status == "queued":
        with _backfill_lock:
            _last_auto_kick = now
    return status


def preview_backfill_status(platform: str, video_id: str) -> tuple[str, float]:
    """('idle' | 'running' | 'done', progress 0..1) for the preview-panel
    envelope.

    'running' also covers "kick owed": the archive could still grow — no
    rows yet, or stored rows that do NOT reach the video's end (a partial
    capture: a backfill that died mid-sweep, ran while the broadcast was
    still live, or a watchdog capture of only the watched window) — so the
    next panel poll will kick an incremental resume (the shared 15 s
    throttle + per-video 600 s cooldown bound the kick rate). 'idle' =
    nothing will come (unknown/synthetic video, or the terminal no-chat
    marker: a done job proved the API has nothing — comments disabled /
    purged) — the panel stops polling. 'done' = stored chat covers the
    whole video; the panel fetches once more."""
    if (platform or "").strip().lower() != "twitch":
        return "idle", 0.0
    if not video_id or not re.fullmatch(r"[0-9]+", video_id):
        return "idle", 0.0
    with _backfill_lock:
        if video_id in _backfill_inflight:
            return "running", _backfill_progress.get(video_id, 0.0)
    if archive_db.chat_covered("twitch", video_id):
        return "done", 1.0
    latest = archive_db.latest_job("twitch", video_id, kind="chat")
    # A TERMINAL no-chat marker wins over any queued/running duplicate. A done
    # job with no rows proved the API has nothing (purged / comments off); a
    # stale "chat-<p>-<vid>" row still sitting queued beside it must not keep
    # the panel polling "running" forever. MEASURED 2026-11-23: the same video
    # carried tw-backfill-<vid> (done) AND chat-twitch-<vid> (queued for two
    # days); latest_job picked the queued one and the panel never converged.
    if not archive_db.has_chat("twitch", video_id) and archive_db.query(
        "SELECT 1 FROM archive_jobs WHERE platform='twitch' AND video_id=? "
        "AND kind='chat' AND status='done' LIMIT 1",
        (video_id,),
    ):
        return "idle", 0.0
    if latest and latest["status"] in ("queued", "running"):
        return "running", 0.0  # a worker owns the fetch — panel stays bounded
    if latest and latest["status"] == "done" and not archive_db.has_chat("twitch", video_id):
        # Terminal no-chat marker: the backfill already proved the API has
        # nothing (comments disabled / purged) — 'idle' so the panel stops
        # polling and serves the full (empty) timeline, never re-kicking.
        return "idle", 0.0
    row = archive_db.query(
        "SELECT channel FROM videos WHERE platform='twitch' AND video_id=?",
        (video_id,),
    )
    if not row or not (row[0]["channel"] or "").strip():
        return "idle", 0.0
    # Kick owed: no rows yet, or rows short of the video's end. Unlike the
    # pre-coverage build, a recent failed attempt is NOT terminal 'idle' —
    # it keeps the panel polling and the kick's own throttle + cooldown
    # clocks bound the retry rate, so a partial capture self-heals once the
    # API recovers instead of freezing on the head window forever.
    # P2-6: EXCEPT after _BACKFILL_FAILED_RESUME_LIMIT consecutive failed
    # resumes on the same tail — the API is not recovering; stop the loop
    # (idle = the panel stops polling, auto-kicks stop).
    if _backfill_failed_resumes.get(video_id, 0) >= _BACKFILL_FAILED_RESUME_LIMIT:
        return "idle", 0.0
    return "running", 0.0


def _tokenize(text: str) -> list[str]:
    """Lowercase, non-alphanumeric split (matches the search tokenizer)."""
    return [t for t in re.split(r"[^0-9a-z]+", (text or "").lower()) if t]


def _title_relevance(q: str, title: str) -> int:
    """Count of query tokens present in the title, fuzzy-tolerant.

    A q token counts when it equals a title token or sits within a cheap
    Levenshtein distance (≤ max(1, len//5)) of one — "twitch" matches
    "twitc", "gaming" matches "gamin". Reuses archive_db._levenshtein."""
    q_tokens = _tokenize(q)
    title_tokens = _tokenize(title)
    if not q_tokens or not title_tokens:
        return 0
    score = 0
    for qt in q_tokens:
        for tt in title_tokens:
            if tt == qt:
                score += 1
                break
            if archive_db._levenshtein(qt, tt, max(1, len(qt) // 5)) is not None:
                score += 1
                break
    return score


def _maybe_auto_backfill(
    *, platform: Optional[str], channel: Optional[str], source: str,
    q: str = "", video_id: Optional[str] = None,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> list[dict]:
    """Chat half of _maybe_enrich: lazily kick chat backfill for chat-less
    Twitch VODs in scope.

    Candidates are ranked by title-token relevance to q (ties → newest
    started_at first) and the top _AUTO_KICK_LIMIT are kicked. Throttled to
    one burst per _AUTO_KICK_MIN_GAP_S; in-flight, recently-attempted and
    job-covered videos are skipped (queued/running, or the done no-chat
    marker — _chat_job_guard, the scheduler's dedupe). Returns the kicked
    rows (video_id/channel/title) so the search response can show an honest
    'Indexing…' line; the pre-v2 caller contract (return None, chat-only)
    is preserved for tests.

    With a video_id the scope is that single video only (a video-scoped
    search must never kick backfills for unrelated archive-wide VODs — the
    popup's 'Indexing N videos…' line would lie about what's being
    indexed). Non-Twitch videos resolve to no candidates."""
    global _last_auto_kick
    source_set = {s for s in source.split(",") if s}
    if "both" in source_set or not source_set:
        source_set = {"chat", "transcript", "video"}
    if "chat" not in source_set:
        return []
    if platform and "twitch" not in [
        p.strip().lower() for p in platform.split(",") if p.strip()
    ]:
        return []
    now = time.monotonic()
    with _backfill_lock:
        if now - _last_auto_kick < _AUTO_KICK_MIN_GAP_S:
            return []
    if video_id:
        rows = list(archive_db.query(
            "SELECT v.video_id, v.channel, v.title, v.started_at FROM videos v "
            "WHERE v.platform='twitch' AND v.video_id=? "
            "AND v.video_id GLOB '[0-9]*'"
            " AND NOT EXISTS (SELECT 1 FROM messages m "
            "  WHERE m.platform='twitch' AND m.video_id=v.video_id)",
            (video_id,),
        ))
    else:
        sql = (
            "SELECT v.video_id, v.channel, v.title, v.started_at FROM videos v "
            "WHERE v.platform='twitch' AND NOT EXISTS ("
            "  SELECT 1 FROM messages m WHERE m.platform='twitch' AND m.video_id=v.video_id)"
            # Watchdog rows are synthetic ('twitch-live-<channel>-<ts>'): backfill
            # needs a numeric VOD id (same gate as the manual endpoint).
            " AND v.video_id GLOB '[0-9]*'"
        )
        params: list[Any] = []
        if channel:
            slugs = [c.strip() for c in channel.split(",") if c.strip()]
            if slugs:
                sql += " AND lower(v.channel) IN (" + ",".join("?" * len(slugs)) + ")"
                params.extend(s.lower() for s in slugs)
        # Relevance is computed in Python (SQL can't score titles); the cap only
        # bounds the scan, never the final ranking.
        sql += " ORDER BY v.started_at DESC LIMIT 100"
        rows = list(archive_db.query(sql, params))
        rows.sort(key=lambda r: r["started_at"] or "", reverse=True)
        rows.sort(key=lambda r: -_title_relevance(q, r["title"] or ""))  # stable: keeps newest-first
        rows = rows[:_AUTO_KICK_LIMIT]  # impl-gate: allow-SILENT-TRUNCATION — _AUTO_KICK_LIMIT is this pass's declared per-broadcast maintenance budget, not an accidental slice
    kicked: list[dict] = []
    for r in rows:
        vid = r["video_id"]
        if not (r["channel"] or "").strip():
            continue  # nothing to backfill against without a channel
        # Scheduler guard: a chat job already covers the video (queued /
        # running, or the done no-chat marker on a chat-less VOD) — not a
        # kick candidate; a fresh failure is skipped too (same anti-hammer
        # policy as the scheduler — explicit preview/manual kicks retry).
        if _chat_job_guard("twitch", vid):
            continue
        with _backfill_lock:
            if vid in _backfill_inflight:
                continue
            if now - _backfill_attempted_at.get(vid, 0.0) < _BACKFILL_COOLDOWN_S:
                continue
            if _backfill_failed_resumes.get(vid, 0) >= _BACKFILL_FAILED_RESUME_LIMIT:
                continue  # P2-6: N failed resumes — no more auto-kicks
            if len(_backfill_inflight) >= _BACKFILL_MAX_INFLIGHT:
                break  # ceiling reached: the next pass picks the rest up
            _backfill_inflight.add(vid)
            kicked.append(r)
        backfill = _run_backfill(vid, r["channel"] or "")
        if loop is not None:
            # Off-loop enrichment: create_task is not thread-safe, but this
            # bridge is, and keeps the kick on the request loop.
            asyncio.run_coroutine_threadsafe(backfill, loop)
        else:
            asyncio.get_running_loop().create_task(backfill)
    if kicked:
        with _backfill_lock:
            _last_auto_kick = now
    return kicked


def _transcribe_candidates(
    *, platform: Optional[str], channel: Optional[str], q: str
) -> list[dict]:
    """YouTube/Twitch/Kick videos in scope without transcripts, ranked by title
    relevance then duration (shortest first — fast feedback), top-1.

    Eligibility: no transcript rows, not a live placeholder, no terminal
    verdict, no queued/running transcribe job, latest job not failed-within-1h,
    and (YouTube only) a ready row whose file is still on disk. Twitch/Kick
    rows are eligible with NO local file and status='known' — the worker pulls
    their audio at job time. A frozen app starts the optional worker
    immediately after enqueueing the job.
    """
    if platform:
        plats = {p.strip().lower() for p in platform.split(",") if p.strip()}
        if plats and not plats.intersection({"youtube", "twitch", "kick"}):
            return []
    # ENQUEUE AND CONSUME MUST READ THE SAME PERMISSION. A queued row nothing
    # will ever claim is worse than an honest refusal: `/api/archive/jobs`
    # labels exactly these rows "feature transcribe-vod is off, so no worker
    # consumes this queue" (this file, ~line 1437). MEASURED 2026-11-20 on the
    # live archive: 621 twitch + 111 kick + 50 youtube transcribe rows queued,
    # the oldest from 2026-10-04, attempts 0, no consumer — every one of them
    # produced by a producer that never asked queue_policy first.
    if not queue_policy.auto_transcribe_enabled():
        return []
    now = time.monotonic()
    with _transcribe_lock:
        if now - _last_transcribe_kick < _TRANSCRIBE_MIN_GAP_S:
            return []
    sql = (
        "SELECT v.platform, v.video_id, v.channel, v.title, v.duration_sec, v.archive_path "
        "FROM videos v WHERE v.platform IN ('youtube','twitch','kick') "
        # A Twitch/Kick VOD has NO local file until the worker pulls it
        # (`_prefetch_twitch_kick_audio` downloads at job time), and its row
        # stays status='known' — so the old `status='ready' AND archive_path
        # IS NOT NULL` pair excluded EVERY Twitch/Kick VOD from this path.
        # MEASURED 2026-11-20: `?q=mandy&platform=twitch&channel=alanzoka&
        # source=transcript` answered 0 hits and 0 enriching while the archive
        # held 4 862 twitch + 299 kick rows, and `SELECT COUNT(*) FROM
        # transcripts` was 10 719 363 rows, 100 % of them platform='youtube'.
        # YouTube keeps its predicate: its captionless route wants a ready file.
        "AND ((v.platform = 'youtube' AND v.status='ready' "
        "      AND v.archive_path IS NOT NULL AND v.archive_path != '') "
        "     OR v.platform IN ('twitch','kick')) "
        f"AND NOT {archive_db.live_placeholder_sql('v.video_id')} "
        # Terminal verdicts (DRM/deleted/sub-only -> 'blocked', instrumental ->
        # 'music') can never produce a transcript: enqueuing them re-queues dead
        # work the worker only resolves as done.
        "AND COALESCE(v.transcript_kind,'') NOT IN ('blocked','music') "
        "AND NOT EXISTS (SELECT 1 FROM transcripts t "
        "  WHERE t.platform=v.platform AND t.video_id=v.video_id)"
    )
    params: list[Any] = []
    if channel:
        slugs = [c.strip() for c in channel.split(",") if c.strip()]
        if slugs:
            sql += " AND lower(v.channel) IN (" + ",".join("?" * len(slugs)) + ")"
            params.extend(s.lower() for s in slugs)
    # Shortest-first SQL scan; final rank re-sorts by relevance in Python.
    sql += " ORDER BY v.duration_sec ASC LIMIT 50"
    rows = list(archive_db.query(sql, params))
    # Batch the per-candidate probes (were 2 queries EACH — an N+1 of up to
    # 100 SELECTs per search when the worker is live): transcript coverage
    # and the latest transcribe job, both read-only filters with identical
    # per-video semantics. Job ids are unique per video
    # ("transcribe-<platform>-<vid>"), so per-video "latest" is well-defined.
    vids = [r["video_id"] for r in rows]
    try:
        from deps import settings_mgr  # lazy: mirrors captions_cover

        subtitles_first = bool(getattr(settings_mgr.get(), "yt_subtitles_first", True))
    except Exception:
        subtitles_first = True
    covered: set[str] = set()
    latest_by_vid: dict[str, dict] = {}
    if vids:
        if subtitles_first:
            covered = {
                r["video_id"] for r in archive_db.query(
                    "SELECT DISTINCT video_id FROM transcripts "
                    "WHERE platform IN ('youtube','twitch','kick') AND video_id IN ("
                    + ",".join("?" * len(vids)) + ")",
                    vids,
                )
            }
        for r in archive_db.query(
            "SELECT * FROM archive_jobs WHERE platform IN ('youtube','twitch','kick') "
            "AND video_id IN (" + ",".join("?" * len(vids)) + ") AND kind='transcribe'",
            vids,
        ):
            cur = latest_by_vid.get(r["video_id"])
            if cur is None or r["created_at"] > cur["created_at"]:
                latest_by_vid[r["video_id"]] = dict(r)
    fresh_cutoff = datetime.now(timezone.utc) - timedelta(seconds=_TRANSCRIBE_FAILED_FRESH_S)
    out: list[dict] = []
    for r in rows:
        vid = r["video_id"]
        if now - _transcribe_attempted_at.get(vid, 0.0) < _TRANSCRIBE_COOLDOWN_S:
            continue
        if vid in covered:
            continue
        latest = latest_by_vid.get(vid)
        if latest and latest["status"] in ("queued", "running"):
            continue
        if latest and latest["status"] == "failed":
            try:
                fresh = datetime.fromisoformat(latest["updated_at"]) > fresh_cutoff
            except (TypeError, ValueError):
                fresh = True  # unparseable timestamp — treat as fresh failure
            if fresh:
                continue  # failed < 1h ago — do not re-enqueue forever
        out.append(r)
    out.sort(key=lambda r: r["duration_sec"] or 0.0)  # stable: duration tiebreak
    out.sort(key=lambda r: -_title_relevance(q, r["title"] or ""))  # relevance first
    # The disk probe runs LAST and bounded. archive_path lives on a network/
    # spinning-disk volume, so Path().is_file() is a real stat() per row —
    # up to 50 of them in the request path to pick the ONE row this function
    # returns. Probe down the ranked list only until _TRANSCRIBE_LIMIT
    # candidates survive; a vanished file still falls through to the
    # next-best one, so the outcome is unchanged and the stat count is capped
    # by _TRANSCRIBE_PROBE_CAP instead of the SQL LIMIT.
    picked: list[dict] = []
    for r in out[:_TRANSCRIBE_PROBE_CAP]:
        # A local file is only REQUIRED where the audio can only come from disk
        # (YouTube's captionless route). Twitch/Kick have no file at claim time
        # by design; the worker pulls the audio itself, so a missing path is
        # not a failure and the row must survive this probe. Without this arm
        # every Twitch/Kick row that reached here was dropped, which is why a
        # transcript search for a Twitch channel enqueued nothing at all.
        if r["platform"] == "youtube" or (r["archive_path"] or "").strip():
            if not (r["archive_path"] or "").strip() or not Path(r["archive_path"]).is_file():
                continue  # file gone — whisper would fail immediately
        picked.append(r)
        if len(picked) >= _TRANSCRIBE_LIMIT:
            break
    return picked


def _maybe_enrich(
    *, platform: Optional[str], channel: Optional[str], source: str, q: str,
    video_id: Optional[str] = None,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> list[dict]:
    """Targeted background enrichment for the search scope.

    Chat half: kick chat backfill for chat-less Twitch VODs (existing
    behavior + title-relevance ordering; single-video scope when the search
    is video-scoped). Transcript half: enqueue ONE transcribe job for the
    best eligible YouTube video. The route awaits this OFF the event loop:
    its indexed SELECTs cost ~1.2 s cold on the real archive, which used to
    hold up every cheap endpoint during a search burst. Returns what was
    actually kicked as the response's 'enriching' list
    ({platform, video_id, kind, channel, title}); empty when idle."""
    enriching: list[dict] = []
    source_set = {s for s in source.split(",") if s}
    if "both" in source_set or not source_set:
        source_set = {"chat", "transcript", "video"}
    if "chat" in source_set:
        for r in _maybe_auto_backfill(
            platform=platform, channel=channel, source=source, q=q,
            video_id=video_id, loop=loop,
        ):
            enriching.append({
                "platform": "twitch",
                "video_id": r["video_id"],
                "kind": "chat",
                "channel": r["channel"] or "",
                "title": r["title"] or "",
            })
    if "transcript" in source_set:
        for r in _transcribe_candidates(platform=platform, channel=channel, q=q):
            job_id = f"transcribe-{r['platform']}-{r['video_id']}"
            try:
                # Transcript searches are the user actively asking for
                # whisper work -> top priority (the worker's ORDER BY
                # priority DESC picks these before the scheduler's
                # background queue).
                archive_db.enqueue_job(
                    job_id, "transcribe", r["platform"], r["video_id"],
                    priority=TRANSCRIBE_PRIORITY_HIGH,
                )
            except sqlite3.IntegrityError:
                # Already queued (scheduler or an earlier search) — bump it
                # to the front so this search's transcript still jumps the
                # queue.
                archive_db.execute(
                    "UPDATE archive_jobs SET priority = ? "
                    "WHERE id = ? AND status = 'queued'",
                    (TRANSCRIBE_PRIORITY_HIGH, job_id),
                )
                continue
            with _transcribe_lock:
                _last_transcribe_kick = time.monotonic()
                _transcribe_attempted_at[r["video_id"]] = time.monotonic()
            enriching.append({
                "platform": r["platform"],
                "video_id": r["video_id"],
                "kind": "transcribe",
                "channel": r["channel"] or "",
                "title": r["title"] or "",
            })
    return enriching


def _require_platform(platform: str) -> str:
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail=f"platform must be one of {archive_db.PLATFORMS}")
    return p


def _is_iso_date(value: str) -> bool:
    """True for a real calendar date in strict YYYY-MM-DD (2026-02-30 is
    rejected). The regex gate matters: Python 3.11's date.fromisoformat()
    also accepts 'YYYYMMDD', which SQLite's date() silently turns into NULL
    and would make searches return 0 hits instead of a 400."""
    import re
    from datetime import date

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date(int(value[0:4]), int(value[5:7]), int(value[8:10]))
        return True
    except ValueError:
        return False


@router.get("/api/archive/videos")
def archive_videos(
    platform: str | None = None,
    channel: str | None = None,
    video_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
):
    videos = archive_db.list_videos(platform, channel, video_id, limit, offset)
    # Age-gated videos show WHY they have no captions and what would fix it.
    # The marker alone (captions_unavailable_at) is indistinguishable from an
    # ordinary "no captions" verdict, which is what made the age-gate loop
    # invisible to the user — the stored kind is what separates them, and it
    # lives on the row, so this still answers after a restart. `code` is the
    # stable contract; `reason` is the sentence derived from it.
    parked = _age_parked_map()
    if parked:
        for v in videos:
            code = parked.get(str(v.get("video_id") or ""))
            if code:
                v["captions_parked_reason_code"] = code
                v["captions_parked_reason"] = _age_gate_park_text(code)
    return {"videos": videos}


@router.get("/api/archive/video-index")
def archive_video_index(platform: str | None = None):
    """The search popup's title/channel map, WITHOUT the 27-column payload.

    MEASURED 2026-11-14: `ArchiveSearchPopup` fetched `/api/archive/videos`
    on every open to build a `platform:video_id -> row` map and derive the
    channel dropdown — 21 627 rows / 17.1 MB / 1.8-3.5 s per open, of which
    it read five fields. This returns exactly those five.

    MEASURED 2026-11-28, 46 941 rows on this box: 1 064 ms p50, of which the
    Python row->dict->jsonable_encoder->json.dumps path was ~840 ms and the
    SQL ~140 ms. The aggregation now happens in SQLite
    (`json_group_array`/`json_object`), so the handler hands one string
    straight to the response: 191 ms p50, byte-identical output. The ORDER BY
    stays inside the subquery, which is what pins the array order.
    """
    if platform:
        platform = _require_platform(platform)
    where = ""
    params: list = []
    if platform:
        where = " WHERE platform = ?"
        params.append(platform)
    sql = (
        "SELECT json_group_array(json_object("
        "'platform', platform, 'video_id', video_id, 'channel', channel,"
        " 'title', title, 'canonical_key', canonical_key)) "
        "FROM (SELECT platform, video_id, channel, title, canonical_key"
        f" FROM videos{where} ORDER BY started_at DESC)"
    )
    # The aggregate answers one row holding the whole array; over zero videos
    # that value is `[]` on SQLite 3.43 and NULL before 3.44, so it is wrapped
    # as a string either way. `raw_json` would re-serialize the array a second
    # time, which is the exact cost this route just removed.
    rows = archive_db.query(sql, params)
    return Response(
        content='{"videos":' + ((rows[0][0] if rows else None) or "[]") + "}",
        media_type="application/json",
    )


@router.get("/api/archive/sample-text")
def archive_sample_text():
    """One real chat row + one real transcript cue for the Settings preview.

    Read-only, cached 60s in-process; an empty archive answers with nulls.
    """
    return archive_db.sample_text()


# --- real channel avatars ----------------------------------------------------
# One GET per popup load, not one per row. The cache is keyed on the SORTED
# channel set so two callers listing the same channels in a different order
# share one answer; a TTL of 60s bounds staleness when a channel changes its
# picture.
AVATAR_MAX_CHANNELS = 60
AVATAR_CACHE_TTL_S = 60.0
_avatar_cache: dict[tuple[str, ...], tuple[float, list[dict]]] = {}
_avatar_cache_lock = threading.Lock()


def _avatar_key(channels: list[str]) -> tuple[str, ...]:
    return tuple(sorted({
        c.strip().lower().lstrip("@") for c in channels if c and c.strip()
    }))[:AVATAR_MAX_CHANNELS]


def _avatar_items(channels: list[str]) -> list[dict]:
    key = _avatar_key(channels)
    if not key:
        return []
    now = time.monotonic()
    with _avatar_cache_lock:
        hit = _avatar_cache.get(key)
        if hit and now - hit[0] < AVATAR_CACHE_TTL_S:
            return [
                {"channel": item["channel"], "avatars": dict(item["avatars"])}
                for item in hit[1]
            ]
    items = archive_db.channel_avatars(list(key))
    with _avatar_cache_lock:
        _avatar_cache[key] = (now, items)
        for old_key, (stamp, _) in list(_avatar_cache.items()):
            if now - stamp >= AVATAR_CACHE_TTL_S:
                _avatar_cache.pop(old_key, None)
    return items


@router.get("/api/archive/channel-avatars")
def archive_channel_avatars(
    channels: str = Query("", description="comma-separated channel names"),
):
    """Only channels with a REAL captured avatar; max 60 per call."""
    return {"items": _avatar_items([part for part in channels.split(",")])}


@router.delete("/api/archive/channel-avatars")
def archive_channel_avatars_invalidate(body: dict):
    """Forget the OLD handle's photo after a platform slug edit.

    The frontend re-fetches the new key; without deleting the row the old
    URL would be served again the next time that handle is looked up.
    """
    channels = [str(c) for c in (body.get("channels") or []) if str(c).strip()]
    platform = body.get("platform")
    removed = archive_db.delete_channel_avatars(channels, platform)
    stale = {archive_db._avatar_channel_key(c) for c in channels}
    stale.discard("")
    with _avatar_cache_lock:
        for key in list(_avatar_cache):
            if stale.intersection(key):
                _avatar_cache.pop(key, None)
    return {"removed": removed}


@router.post("/api/archive/videos")
def archive_videos_upsert(video: dict):
    try:
        archive_db.upsert_video(video)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"missing required field: {exc}") from exc
    if (video.get("status") or "") == "ready":
        archive_db.maybe_enqueue_transcribe(
            str(video.get("platform") or ""),
            str(video.get("video_id") or ""),
            archive_path=video.get("archive_path"),
        )
    return {"ok": True}


_SEMANTIC_REASON_TEXT = {
    "embedder_missing": "the embedder model is not installed",
    "embedder_unloadable": "the embedder model is installed but failed to load",
    "embedder_unavailable": "the embedder cannot produce a query vector",
    "query_embed_failed": "the embedder failed to produce a query vector",
    "passage_embed_failed": "the embedder failed on the transcript batches",
    "empty_index": "the archive holds no embedded transcript segments yet",
    "matrix_unavailable": "the vector matrix could not be loaded",
    "matrix_scope_mismatch": "the vector matrix raced a concurrent write",
    "time_budget_exceeded": "the concept pass exceeded its time budget",
    "no_transcript_source": "semantic mode only covers transcripts (source=chat/video has none)",
    "search_timeout": "the search timed out before the concept pass finished",
    "status_unavailable": "the semantic index state could not be read",
    "model_changed_reembed_required": (
        "the stored vectors were built by a different embedder, so they cannot "
        "be ranked against this one; the corpus needs a re-embed"
    ),
    "semantic_pass_failed": "the concept pass failed",
    "semantic_unavailable": "the concept pass is unavailable",
}


def _semantic_refusal(state: dict[str, Any], reason: str) -> JSONResponse:
    """503 body for a semantic request the concept pass cannot serve.

    ``detail`` is the HUMAN sentence and the only string a generic client
    reads (``formatApiDetail`` stringifies objects, so a nested detail
    would land in the UI banner as raw JSON); ``semantic`` is the
    machine-readable block — reason, model and index state — so a caller
    sees "33.5 % and frozen in 2026-08-17" instead of 30 lexical rows
    wearing a semantic label.
    """
    index = state.get("index") or {}
    why = _SEMANTIC_REASON_TEXT.get(reason, _SEMANTIC_REASON_TEXT["semantic_unavailable"])
    text = (
        f"Semantic search is unavailable: {why} ({state.get('model') or 'unknown model'}). "
        f"Index: {index.get('indexed', 0)}/{index.get('transcripts', 0)} segments "
        f"({float(index.get('coverage_fraction') or 0.0) * 100:.1f} %), "
        f"head id {index.get('head_id', 0)}"
    )
    if index.get("as_of"):
        text += f", vectors frozen {index['as_of']}"
    backfill = index.get("backfill") or {}
    if backfill.get("detail"):
        # WHY coverage is where it is: "disabled by feature transcribe-vod",
        # "running (cursor N of M)" or "stalled: cursor N, no completed cycle".
        text += f"; {backfill['detail']}"
    return JSONResponse(
        status_code=503,
        content={
            "detail": text + ".",
            "semantic": {
                "served": False,
                "reason": reason,
                "matches": 0,
                "model": state.get("model"),
                "model_available": bool(state.get("available")),
                "index": index,
            },
        },
    )


@router.get("/api/archive/search")
async def archive_search(
    # Annotated + a plain Python default, NOT `= Query(...)`: the test suite
    # awaits this handler directly, and a `Query` marker is truthy, so every
    # omitted parameter arrived as an object. Measured 2026-11-19: a direct
    # `await archive_search(q=..., source=...)` saw `semantic` as
    # `Query(False)` (truthy) and the endpoint answered a 503 semantic
    # refusal — a JSONResponse where the caller expected a dict.
    q: Annotated[str, Query()] = "",
    platform: str | None = None,
    channel: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    kind: str | None = None,
    source: str = "both",
    video_id: str | None = None,
    lang: str | None = None,
    username: str | None = None,
    # Ceiling matches the UI's documented literal-search cap (300 rows, a
    # full scroll of variety) with headroom for a narrower, hand-made call.
    # It used to be 100000, which made archive_db.fetch = limit*3 = 300k rows
    # PER TABLE per pass (a full bm25 rank + sort) and serialised the whole
    # thing as JSON on every keystroke.
    limit: Annotated[int, Query(ge=1, le=1000)] = 20,
    hint: Annotated[bool, Query()] = True,
    semantic: Annotated[bool, Query()] = False,
    # Defaults mirror archive_db.search(): an omitted mode is 'broad' (fuzzy
    # expansion), NOT the old exact-phrase default.
    mode: Annotated[str, Query()] = "broad",
    # Opt-in (C-S5): how much of the archive the transcript index covers. The
    # UI asks once on mount, not per keystroke - the COUNT is cached for 60 s,
    # but it is still a 19k-row aggregate and does not belong in a typing path.
    coverage: Annotated[bool, Query()] = False,
    _stream_sink: Any = Depends(_no_stream_sink),
):
    # FastAPI resolves Depends at request time; direct handler tests pass no
    # sink and would otherwise see the unevaluated Depends marker here.
    sink = _stream_sink if isinstance(_stream_sink, _StreamSink) else None
    on_batch = (
        (lambda kind, rows: sink.hits(kind, rows))
        if sink is not None else None
    )

    def _finish(payload):
        if sink is None:
            return payload
        # A refusal is a JSONResponse, not a dict. Spreading it into the NDJSON
        # meta line raised `TypeError: 'JSONResponse' object is not a mapping`,
        # so the panel showed that sentence instead of the 503's own detail
        # (measured 2026-11-24: semantic search with no embedded segments).
        if isinstance(payload, JSONResponse):
            try:
                body = json.loads(bytes(payload.body).decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                body = {"detail": "semantic search is unavailable"}
            sink.meta(body if isinstance(body, dict) else {"detail": str(body)})
            return None
        sink.meta(payload)
        return None
    # Semantic (embedding) search is expensive per candidate — its cap stays
    # tight. Literal-word queries may page through every match ("infinite
    # results"): the frontend asks for a large limit and renders incrementally.
    mode = mode.strip().lower()
    if mode not in ("exact", "broad", "semantic"):
        mode = "broad"
    if mode == "semantic":
        semantic = True
    if semantic:
        limit = min(limit, 100)
    # platform/kind accept comma-separated lists ("twitch,kick").
    for p in (platform or "").split(","):
        if p.strip():
            _require_platform(p)
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value and not _is_iso_date(value):
            raise HTTPException(status_code=400, detail=f"{label} must be YYYY-MM-DD")
    _KIND_OK = set(archive_db.KINDS) | {"video"}
    bad_kinds = [
        k for k in (k.strip().lower() for k in (kind or "").split(","))
        if k and k not in _KIND_OK
    ]
    if bad_kinds:
        raise HTTPException(status_code=400, detail=f"kind must be one of {archive_db.KINDS}")
    # source restricts the content kinds searched: 'both' (default) = all,
    # or a comma-joined subset of chat/transcript/video ("video,transcript"
    # — the FE's multi-select source chips). 'video' = local video-title
    # matches only. channel accepts comma-separated slugs ("a,b" → IN
    # match) but never empty segments.
    source = (source or "both").strip().lower()
    source_tokens = [s for s in source.split(",") if s]
    if not source_tokens:
        source_tokens = ["both"]
    bad_sources = [s for s in source_tokens if s not in ("both", "chat", "transcript", "video")]
    if bad_sources:
        raise HTTPException(
            status_code=400,
            detail="source must be one of both, chat, transcript, video (or a comma-joined subset)",
        )
    # Normalize: 'both' (or any mixture containing it) means everything.
    if "both" in source_tokens:
        source = "both"
    if channel and any(not s.strip() for s in channel.split(",")):
        raise HTTPException(status_code=400, detail="channel must be non-empty slugs")
    # `lang` IS VALIDATED HERE, NOT DOWNSTREAM. Measured 2026-11-15 (search
    # audit F10): `_append_content_filters` handles ONLY pt/es/en and silently
    # matches no branch for anything else, so `?lang=pt-BR` returned UNFILTERED
    # results with HTTP 200 -- a filter the caller asked for and did not get,
    # which reads as "no pt-BR rows exist" instead of "your parameter was
    # ignored". BCP-47 region tags are the common spelling of the same language,
    # so the primary subtag is what the filter means.
    if lang:
        _lang_primary = lang.strip().lower().split("-")[0].split("_")[0]
        if _lang_primary not in ("pt", "es", "en"):
            raise HTTPException(
                status_code=400,
                detail="lang must be one of pt, es, en (a region tag like pt-BR is accepted)",
            )
        lang = _lang_primary
    # username narrows to one or more chat authors — comma-separated
    # ("a,b" → OR set, '@' tolerated per token — YouTube stores the
    # @handle; Twitch/Kick store the displayed name). The chat-source
    # coercion happens inside archive_db.search(). With an empty q the
    # search becomes a pure author-history query, so at least one of
    # q/username must be present.
    username = (username or "").strip()
    un_tokens = [t.lstrip("@") for t in username.split(",") if t.strip()]
    if username and any(len(t) > 120 for t in un_tokens):
        raise HTTPException(status_code=400, detail="username too long")
    if not un_tokens:
        username = ""
    if not q.strip() and not username:
        raise HTTPException(status_code=400, detail="q or username required")
    if len(q) > 500:
        # Bound the fuzzy-expansion work: the FE never sends queries this
        # long, and an unbounded q (pasted novels, fuzzers) multiplies the
        # per-token vocab scans, the FTS5 phrase/AND MATCH sizes, and the
        # title pass (O(q_tokens × videos × title_tokens)).
        raise HTTPException(status_code=400, detail="q too long (max 500 characters)")
    if q.strip() and len(q.strip()) < 2:
        # A 1-char query is not a search: nothing ranks on it, and it is the
        # single most expensive shape this endpoint accepts. In EXACT mode the
        # phrase pass has no token to rank by, so FTS5 walks that token's
        # entire postings list before LIMIT can stop. MEASURED 2026-11-10 on
        # the live archive (25.6M chat / 5.86M transcript rows, cold read-only
        # connection): '"a"' alone costs 16.1 s on transcripts_fts and 19.6 s
        # on messages_fts per MATCH pass. Warm through this endpoint the same
        # query still costs 4.7 s (q=a&mode=exact&source=transcript,chat)
        # against a 347 ms p50 over 24 real queries, and with a channel filter
        # 7.5 s — i.e. the ceiling is approached by a request that can never
        # return a meaningful page. The UI refuses to send it
        # (ArchiveSearchPopup gates on `query.trim().length < 2`) and the
        # deep-search sibling already enforces this floor (len(query) < 2 →
        # 400), so the plain search endpoint was the only door that accepted it.
        raise HTTPException(status_code=400, detail="q needs at least 2 characters")
    # channel_hint: search() understands a leading channel-slug token (see
    # archive_db.search) and reports the matched slug through the out-param.
    # hint=False (UI dismissed the chip) disables the whole implicit-scope
    # pass — pass no out-param so search() never applies it.
    hint_box: list[str] = []
    # Semantic mode must not lie: probe the concept path BEFORE the lexical
    # work, and refuse with a distinct status + the index state when the
    # embedder cannot produce a query vector. MEASURED 2026-11-10: with the
    # model absent (and 33.5 % of segments indexed, head id 2 113 135), this
    # endpoint answered 200 with 30 lexical hits, none flagged `semantic`,
    # every one score=1.5 — a lexical answer labelled "semantic".
    _semantic_sink: dict[str, Any] = {}
    sem_state: dict[str, Any] = {}
    if semantic:
        # CHEAP GATE FIRST, ONE FULL PROBE. `semantic_status()` costs four
        # aggregates over the 1.79 M-row archive (`COUNT(*) FROM transcripts`
        # 0.11 s warm / 0.85 s cold, measured 2026-11-10) and this handler used
        # to pay it TWICE per search: once here, before the first `await` (i.e.
        # blocking the loop) and again at the tail. The gate below is the
        # memoized O(1) model probe the concept pass itself starts with, so the
        # expensive block is paid exactly once — at the tail, AFTER the inline
        # backfill, where it is also FRESH: `tests/test_archive_search_robust.py
        # ::test_semantic_mode_with_stub_embedder_marks_hits` pins `head_id > 0`
        # and `coverage_fraction == 1.0` from vectors this very request wrote.
        from services import archive_embed as _semantic_embed

        if not _semantic_embed.model_available():
            # The REFUSAL body carries the index block (the sentence the owner
            # reads says "Index: X/Y segments"), so this rare path pays the full
            # probe once instead of twice.
            try:
                sem_state = await asyncio.to_thread(archive_db.semantic_status)
            except Exception:  # noqa: BLE001 - the probe is advisory, never fatal
                logger.debug("semantic_status failed", exc_info=True)
                sem_state = {"available": False, "reason": "status_unavailable", "index": {}}
            if not sem_state.get("available"):
                return _finish(_semantic_refusal(
                    sem_state, sem_state.get("reason") or "embedder_unavailable"
                ))
    # Bounded twice: wait_for caps what the CALLER waits; _SEARCH_GATE caps how
    # many SQLite passes run at once and coalesces identical ones. wait_for
    # only stops the waiter either way, but the work now occupies a private
    # pool instead of the default pool that serves plugins/settings/gzip.
    def _search_work():
        # Out-params belong to the shared pass, not to one caller's response:
        # replay them below so every waiter sees the same hint/semantic verdict.
        shared_hint: list[str] = []
        shared_sem: dict[str, Any] = {}
        rows = archive_db.search(
            q,
            platform=platform or None,
            channel=channel or None,
            date_from=date_from,
            date_to=date_to,
            kind=kind or None,
            source=source,
            video_id=video_id or None,
            lang=lang or None,
            limit=limit,
            semantic=semantic,
            mode=mode,
            _channel_hint_out=shared_hint if hint else None,
            username=username or None,
            _semantic_out=shared_sem,
            on_batch=on_batch,
        )
        return rows, (shared_hint[0] if shared_hint else None), shared_sem

    search_key = (
        str(archive_db._db_path()), q, platform or None, channel or None,
        date_from, date_to, kind or None, source, video_id or None, lang or None,
        limit, semantic, mode, username or None, bool(hint),
        id(sink) if sink is not None else None,
    )
    try:
        hits, shared_hint, shared_sem = await asyncio.wait_for(
            _SEARCH_GATE.run(search_key, _search_work),
            timeout=_SEARCH_TIMEOUT_S,
        )
        hits = list(hits)
    except asyncio.TimeoutError:
        # Graceful, same style as the remote path: the FE surfaces `error` as
        # a retryable banner, never a 500. A semantic request cannot answer
        # that way — an empty hit list under `mode=semantic` is the same lie
        # this route refuses below, so it gets the distinct status instead.
        logger.warning("archive search timed out after %ss (q=%r mode=%s)", _SEARCH_TIMEOUT_S, q[:80], mode)
        if semantic:
            # A refusal body carries the index block; this path never computed
            # it (the gate above is the cheap model probe).
            if not sem_state:
                try:
                    sem_state = await asyncio.to_thread(archive_db.semantic_status)
                except Exception:  # noqa: BLE001 - advisory, never fatal
                    logger.debug("semantic_status failed", exc_info=True)
            return _finish(_semantic_refusal(sem_state, "search_timeout"))
        return _finish({
            "hits": [],
            "enriching": [],
            "error": "Search took too long — narrow it with a channel, date or kind filter.",
        })
    if shared_hint:
        hint_box.append(shared_hint)
    _semantic_sink.update(shared_sem)
    channel_hint = hint_box[0] if hint_box else None
    # Targeted enrichment: lazily kick chat backfill / enqueue transcribe
    # jobs for videos in scope. Its indexed SELECTs and job INSERT used to run
    # inline on the event loop (1.2 s cold on the real archive); off-loop so a
    # burst of searches cannot hold up the cheap routes. The explicit channel
    # param wins over the hint for scoping.
    enriching: list[dict] = []
    try:
        from deps import settings_mgr  # lazy: keeps routers.archive import-light

        smart_enrich = bool(getattr(settings_mgr.get(), "archive_smart_enrich", True))
    except Exception as exc:  # noqa: BLE001 - unknown setting → default on
        # The fallback is `True`, so a broken settings file does not skip
        # enrichment, it KEEPS it: transcribe/backfill jobs the user may have
        # turned off get enqueued anyway. A silent switch of a side effect is
        # not a no-op, so it is a warning — with the exception TYPE and the
        # reason, never the settings payload itself.
        logger.warning(
            "archive search: smart_enrich settings unreadable (%s) — defaulting "
            "to enrich ON; enrichment side effects stay armed",
            type(exc).__name__,
        )
        smart_enrich = True
    if smart_enrich and q.strip():
        # Empty q = author-history mode: never let enrichment kick a
        # transcribe/backfill job as a side effect of a pure username query.
        enriching = await asyncio.to_thread(
            _maybe_enrich,
            platform=platform or None,
            channel=channel or channel_hint,
            source=source,
            q=q,
            video_id=video_id or None,
            loop=asyncio.get_running_loop(),
        )
    if enriching:
        threading.Thread(
            target=_start_frozen_archive_worker,
            daemon=True,
            name="archive-worker-kick",
        ).start()
    resp: dict[str, Any] = {"hits": hits, "enriching": enriching}
    # Clue-bag moments: a handful of half-remembered words ('mandy', 'pia',
    # 'mentira') should point at the STRETCH of video where they pile up, not
    # just the single best row.
    #
    # WHY ITS OWN POOL (measured 2026-11-20): clustering the visible hit list
    # is free but blind — the list is capped ~3 rows per video, so the 5-term
    # bag 'mandy pia mentira examinar culpa' returned 0 hits and 0 moments
    # while the archive demonstrably held the cluster. One bounded FTS pass
    # (ARCHIVE-MOMENT-POOL, 4000 rows, 2 tables) fixed it: pool 2377 rows in
    # 9.0 s cold, 44 moments ranked in 0.03 s, and the top moment is
    # 7740-7920 s with 4 of the 5 terms. The pool never feeds `hits`, so the
    # page size and the visible ordering are unchanged.
    #
    # Bounded by wait_for for the same reason the search itself is: the pool
    # is advisory, and a thrashing archive must not park the request. A
    # timeout answers with the free clustering of the hits instead.
    if len(set(await asyncio.to_thread(archive_db._fold_tokens, q))) > 1:
        moments: list[dict] = []
        pool = list(hits)
        # Only pay for the pool when the PAGE is thin. That is the exact case
        # the ranking failed ('mandy pia mentira examinar culpa' -> 2 hits),
        # and clustering the page itself is free. A healthy page already has
        # the clusters in it, so the extra FTS pass would buy nothing and cost
        # up to the timeout. Threshold is _MOMENT_POOL_MIN_HITS.
        thin_page = len(hits) < archive_db._MOMENT_POOL_MIN_HITS
        try:
            pool = await asyncio.wait_for(
                _MOMENT_GATE.run(
                    (str(archive_db._db_path()), q, platform or None,
                     channel or channel_hint, source, video_id or None),
                    archive_db.collect_moment_pool,
                    q,
                    platform=platform or None,
                    channel=channel or channel_hint,
                    source=source,
                    video_id=video_id or None,
                ),
                timeout=archive_db._MOMENT_QUERY_TIMEOUT_S,
            ) if thin_page else pool
        except asyncio.TimeoutError:
            logger.info("moment pool timed out after %ss (q=%r) — clustering the page instead",
                        archive_db._MOMENT_QUERY_TIMEOUT_S, q[:60])
        except Exception:  # noqa: BLE001 - the pool is advisory, never fatal
            logger.debug("moment pool failed", exc_info=True)
        try:
            moments = await asyncio.to_thread(archive_db.rank_moments, pool or hits, q)
            # A moment built from our own live CAPTURE carries a synthetic id
            # with no URL; remap it onto the canonical VOD sibling (+ offset
            # shift) so the click actually plays. Measured 2026-11-20: the
            # alanzoka cluster sat on `twitch-live-alanzoka-1794997474000`
            # whose sibling `2932200023` starts 7 s later — without this the
            # moment button was a no-op in the browser.
            moments = await asyncio.to_thread(archive_db.resolve_moment_targets, moments)
        except Exception:  # noqa: BLE001 - ranking is advisory, never fatal
            logger.debug("moment ranking failed", exc_info=True)
        resp["moments"] = moments
    if semantic:
        # The pass reports what actually ran. No `served` -> no hit list.
        if not _semantic_sink.get("served"):
            if not sem_state:
                try:
                    sem_state = await asyncio.to_thread(archive_db.semantic_status)
                except Exception:  # noqa: BLE001 - advisory, never fatal
                    logger.debug("semantic_status failed", exc_info=True)
            return _finish(_semantic_refusal(
                sem_state, _semantic_sink.get("reason") or "semantic_unavailable"
            ))
        # Every served semantic answer carries the index state: indexed
        # segments, coverage fraction, head id and the matrix snapshot date,
        # so "33.5 % and frozen 2026-08-17" is visible instead of implied.
        # THE ONE FULL PROBE of this request, taken HERE: after the concept
        # pass's inline backfill, so `head_id`/`coverage_fraction` describe the
        # snapshot the hits were ranked against.
        if not sem_state:
            try:
                sem_state = await asyncio.to_thread(archive_db.semantic_status)
            except Exception:  # noqa: BLE001 - advisory, never fatal
                logger.debug("semantic_status failed at the tail", exc_info=True)
                sem_state = {}
        resp["semantic"] = {
            "served": True,
            "reason": None,
            "matches": int(_semantic_sink.get("matches") or 0),
            "model": sem_state.get("model"),
            "model_available": bool(sem_state.get("available")),
            "index": sem_state.get("index") or {},
        }
    if coverage:
        # Same "answer what you can see, and say what you cannot" rule as the
        # coverage field in docs/transcript-pipeline-design.md (C-S5).
        try:
            _t0 = time.perf_counter()
            resp["coverage"] = await asyncio.to_thread(archive_db.transcript_coverage)
        except Exception as exc:  # noqa: BLE001 - coverage is advisory, never fatal
            # `{}` reads as "no transcripts exist", which is the opposite of
            # what happened. Say which is which: the operation, the exception
            # type and the reason (the aggregate holds no user payload).
            logger.warning(
                "archive search: transcript_coverage failed (%s: %s); "
                "answering coverage=empty — the archive is NOT empty",
                type(exc).__name__, exc,
            )
            resp["coverage"] = {}
        else:
            # One success line per coverage read, with the elapsed ms: the
            # baseline a degraded answer (`coverage=empty`) can be compared to.
            _elapsed_ms = (time.perf_counter() - _t0) * 1000.0
            logger.info(
                "archive search: transcript_coverage ok in %.1f ms "
                "(%d of %d video(s) transcribed) elapsed_ms=%.1f",
                _elapsed_ms,
                int(resp["coverage"].get("with_transcript") or 0),
                int(resp["coverage"].get("videos") or 0),
                _elapsed_ms,
            )
    if channel_hint:
        resp["channel_hint"] = channel_hint
    if username:
        _maybe_resolve_display_names()
    return _finish(resp)


@router.get("/api/archive/search/stream")
async def archive_search_stream(request: Request):
    """Batched NDJSON sibling of ``/api/archive/search``.

    Same handler, same validation, same memoised query internals — the only
    difference is the sink: each search pass is flushed as soon as it answers
    instead of waiting for the whole envelope. Lines are one JSON object each:
    ``{"kind":"hits","source":...,"hits":[...]}``, then ``kind:"meta"`` with
    the usual envelope, then ``kind:"remote"`` when the caller supplied a
    YouTube handle. That last line reuses the existing ``archive_search_remote``
    handler — the frontend makes no second remote request.
    """
    qp = request.query_params

    def _bool(name: str, default: bool = False) -> bool:
        raw = qp.get(name)
        return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")

    def _int(name: str, default: int) -> int:
        try:
            return int(qp.get(name, default))
        except (TypeError, ValueError):
            return default

    queue: asyncio.Queue = asyncio.Queue()
    sink = _StreamSink(queue)
    q = qp.get("q", "")
    remote_channel = (qp.get("remote_channel") or "").strip()
    kwargs = dict(
        q=q,
        platform=qp.get("platform") or None,
        channel=qp.get("channel") or None,
        date_from=qp.get("date_from") or None,
        date_to=qp.get("date_to") or None,
        kind=qp.get("kind") or None,
        source=qp.get("source", "both"),
        video_id=qp.get("video_id") or None,
        lang=qp.get("lang") or None,
        limit=max(1, min(_int("limit", 20), 1000)),
        hint=_bool("hint", True),
        semantic=_bool("semantic", False),
        mode=qp.get("mode", "broad"),
        coverage=_bool("coverage", False),
        username=qp.get("username") or None,
        _stream_sink=sink,
    )

    async def run() -> None:
        try:
            await archive_search(**kwargs)
            if q.strip() and remote_channel:
                remote = await archive_search_remote(
                    q=q, channel=remote_channel, limit=20,
                )
                queue.put_nowait(json.dumps(
                    {"kind": "remote", **remote}, ensure_ascii=False,
                ) + "\n")
        except Exception as exc:  # noqa: BLE001 - a stream must always close
            logger.debug("archive search stream failed: %s", exc, exc_info=True)
            sink.meta({"error": str(exc)})
        finally:
            queue.put_nowait(None)

    async def lines():
        task = asyncio.create_task(run())
        while True:
            line = await queue.get()
            if line is None:
                break
            yield line
        await task

    return StreamingResponse(
        lines(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/archive/search/remote")
async def archive_search_remote(
    q: str = Query(..., min_length=1),
    channel: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=50),
):
    """Channel-scoped YouTube title search (remote fallback).

    The local archive only indexes the newest ~100 uploads per saved channel
    (the panel fetch cap), so old series are unreachable locally. This runs
    the channel's own YouTube search tab via yt-dlp and returns flat hits in
    the archive-search hit shape (kind='youtube'). Fetch failures return
    [] + error (never a 500) — the UI surfaces it as a note.

    Gating contract lives in the FE (ArchiveSearchPopup): it only calls this
    endpoint for unfiltered queries on a saved channel with a YouTube handle;
    the backend intentionally does not re-check those conditions."""
    from deps import settings_mgr  # lazy: keeps routers.archive import-light

    handle: Optional[str] = None
    try:
        saved = settings_mgr.get().saved_channels or []
    except Exception:
        saved = []
    target = channel.strip().lower()
    for entry in saved:
        if not isinstance(entry, dict):
            continue
        slugs = [str(entry.get(k) or "").strip() for k in ("kickSlug", "twitchSlug", "youtubeSlug")]
        if any(s.lower() == target for s in slugs if s):
            handle = str(entry.get("youtubeSlug") or "").strip() or None
            break
    if not handle:
        return {"hits": [], "error": f"'{channel}' has no YouTube handle — set one on this channel's card (pencil / Edit button → channel links)"}
    from services.youtube_service import search_channel_videos_sync
    from deps import INFO_EXECUTOR

    try:
        items = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                INFO_EXECUTOR, search_channel_videos_sync, handle, q, max(1, min(int(limit), 50))
            ),
            timeout=25,
        )
    except asyncio.TimeoutError:
        return {"hits": [], "error": "YouTube search timed out — try again"}
    except Exception as exc:
        logger.debug("remote search failed: %s", exc)
        return {"hits": [], "error": "YouTube search failed"}
    hits = [
        {
            "kind": "youtube",
            "platform": "youtube",
            "video_id": v["id"],
            "offset_sec": 0,
            "text": v["title"],
            "score": 1.0,
            "lang": None,
            "channel": v.get("channel") or handle,
            "title": v["title"],
            "date": v.get("created_at"),
            "video_kind": "vod",
            "duration_sec": v.get("duration"),
            "duration_string": v.get("duration_string"),
            "thumbnail_url": v.get("thumbnail_url"),
        }
        for v in items
    ]
    return {"hits": hits, "error": None}


MAX_CANONICAL_CHAT_WINDOW_MEMBERS = 8
MAX_CHAT_WINDOW_RESPONSE_BYTES = 1_048_576
MAX_CHAT_ORACLE_TEXT_BYTES_PER_ROW = 8_192


@router.get("/api/archive/videos/{platform}/{video_id}/chat")
def archive_chat_window(
    platform: str,
    video_id: str,
    offset: float = 0.0,
    half: float = 30.0,
    limit: Annotated[int, Query(ge=1, le=50_000)] = archive_db.CHAT_FROM_OFFSET_LIMIT,
    offsets: str | None = None,
    max_response_bytes: Annotated[int | None, Query(ge=256, le=MAX_CHAT_WINDOW_RESPONSE_BYTES)] = None,
):
    """Chat for the video's whole canonical dedupe group, merged by offset.

    half > 0 → the classic ±half nearby window across at most
    MAX_CANONICAL_CHAT_WINDOW_MEMBERS, merged and sliced to a global maximum
    of CHAT_WINDOW_HALF_LIMIT rows; `truncated` reports either member or row
    caps. half <= 0 → "from offset onward" per member, merged by
    offset_sec (member order breaks equal-offset ties) and sliced to
    `limit` rows — truncated reports the cut. Pagination is a per-platform
    keyset: the response's `next_offsets` carries each member's last
    delivered offset_sec, and the next request echoes them back as
    `offsets` ("platform:sec,platform:sec"); members absent from the map
    resume from the global `offset`. platform/video_id stay on every row so
    the client can filter per platform. Single-platform groups behave
    exactly like the pre-group endpoint (one member, offsets map has one
    entry). Opt-in nearby oracle responses set `max_response_bytes` (256 to
    1,048,576) to receive compact UTF-8 JSON with explicit provenance and
    truncation reasons. The byte budget is rejected for full-history windows;
    full-history requests refuse canonical groups larger than the same
    eight-member source bound."""
    _require_platform(platform)
    nearby = half is not None and half > 0
    if max_response_bytes is not None:
        max_response_bytes = int(max_response_bytes)
        if not 256 <= max_response_bytes <= MAX_CHAT_WINDOW_RESPONSE_BYTES:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_max_response_bytes",
                    "min": 256,
                    "max": MAX_CHAT_WINDOW_RESPONSE_BYTES,
                },
            )
    if max_response_bytes is not None and not nearby:
        raise HTTPException(
            status_code=422,
            detail={"code": "byte_budget_requires_nearby_window", "parameter": "half"},
        )
    if nearby:
        members = archive_db.chat_group_members(
            platform, video_id, limit=MAX_CANONICAL_CHAT_WINDOW_MEMBERS,
        )
        group_truncated = len(members) > MAX_CANONICAL_CHAT_WINDOW_MEMBERS
        members = members[:MAX_CANONICAL_CHAT_WINDOW_MEMBERS]
    else:
        members = archive_db.chat_group_members(
            platform, video_id, limit=MAX_CANONICAL_CHAT_WINDOW_MEMBERS,
        )
        if len(members) > MAX_CANONICAL_CHAT_WINDOW_MEMBERS:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "canonical_group_member_limit_exceeded",
                    "max_members": MAX_CANONICAL_CHAT_WINDOW_MEMBERS,
                    "discovered_at_least": MAX_CANONICAL_CHAT_WINDOW_MEMBERS + 1,
                },
            )
        group_truncated = False
    platforms = [m["platform"] for m in members]
    # Per-member resume offsets ("twitch:100.5,kick:20"); unknown platforms
    # are dropped, malformed segments ignored — absent members use `offset`.
    resume: dict[str, float] = {}
    if offsets:
        for seg in offsets.split(","):
            seg = seg.strip()
            if ":" not in seg:
                continue
            p, _, raw = seg.partition(":")
            if p in resume or p not in platforms:
                continue
            try:
                resume[p] = float(raw)
            except ValueError:
                continue
    order = {(m["platform"], m["video_id"]): i for i, m in enumerate(members)}
    if nearby:
        cap = min(max(1, int(limit)), archive_db.CHAT_WINDOW_HALF_LIMIT)
        window: list[dict] = []
        truncated = group_truncated
        any_cut = False
        text_projection_cap = None
        if max_response_bytes is not None:
            # Bound SQLite's text projection as well as the final wire body.
            # Leave a small per-row floor so a tiny response budget can still
            # expose useful text from the first few rows.
            text_projection_cap = max(
                64,
                min(
                    MAX_CHAT_ORACLE_TEXT_BYTES_PER_ROW,
                    max_response_bytes // max(1, cap * len(members)),
                ),
            )
        for m in members:
            if text_projection_cap is None:
                msgs, cut = archive_db.chat_window(
                    m["platform"], m["video_id"], offset, half, cap,
                )
            else:
                msgs, cut = archive_db.chat_window(
                    m["platform"], m["video_id"], offset, half, cap,
                    max_text_bytes=text_projection_cap,
                )
            window.extend(msgs)
            any_cut = any_cut or cut
            truncated = truncated or cut
        window.sort(key=lambda r: (r["offset_sec"], order[(r["platform"], r["video_id"])]))
        truncated = truncated or len(window) > cap
        if max_response_bytes is not None:
            reasons: set[str] = set()
            if group_truncated:
                reasons.add("canonical_member_limit")
            if any_cut:
                reasons.add("per_member_row_limit")
            if len(window) > cap:
                reasons.add("global_row_limit")

            payload: dict[str, Any] = {
                "messages": [],
                "truncated": bool(reasons),
                "truncation_reasons": sorted(reasons),
                "platforms": platforms,
                "next_offsets": {},
                "provenance": {
                    "source": "archive.messages",
                    "requested_video": {"platform": platform, "video_id": video_id},
                    "window": {"offset_sec": offset, "half_sec": half},
                    "canonical_members": [
                        {"platform": m["platform"], "video_id": m["video_id"]}
                        for m in members
                    ],
                    "member_limit": MAX_CANONICAL_CHAT_WINDOW_MEMBERS,
                    "row_limit": cap,
                    "response_byte_limit": max_response_bytes,
                    "db_text_projection_bytes_per_row": text_projection_cap,
                    "omitted_message_fields": [
                        "user_id", "display_name", "badges", "emotes", "color",
                    ],
                    "serialized_bytes": 0,
                },
            }

            def render_bounded_payload() -> bytes:
                provenance = payload["provenance"]
                body = b""
                for _ in range(4):
                    body = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":"),
                    ).encode("utf-8")
                    size = len(body)
                    if provenance["serialized_bytes"] == size:
                        return body
                    provenance["serialized_bytes"] = size
                return json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8")

            body = render_bounded_payload()
            if len(body) > max_response_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "response_byte_budget_too_small",
                        "max_response_bytes": max_response_bytes,
                    },
                )

            for source_row in window[:cap]:
                text = str(source_row.get("text") or "")
                text_bytes = text.encode("utf-8")
                row_has_db_text_truncation = bool(source_row.get("text_truncated"))
                had_delivered_db_text_truncation = "db_text_projection_limit" in reasons
                if row_has_db_text_truncation:
                    reasons.add("db_text_projection_limit")
                    payload["truncation_reasons"] = sorted(reasons)
                    payload["truncated"] = True
                row = {
                    "id": source_row["id"],
                    "platform": source_row["platform"],
                    "video_id": source_row["video_id"],
                    "offset_sec": source_row["offset_sec"],
                    "username": source_row.get("username") or "",
                    "text": text,
                    "spam_count": source_row.get("spam_count"),
                    "ts": source_row.get("ts"),
                    "text_bytes_original": int(source_row.get("text_bytes_original") or len(text_bytes)),
                    "text_bytes_returned": len(text_bytes),
                    "text_truncated": bool(source_row.get("text_truncated")),
                    "username_truncated": bool(source_row.get("username_truncated")),
                    "timestamp_truncated": bool(source_row.get("timestamp_truncated")),
                }
                payload["messages"].append(row)
                body = render_bounded_payload()
                if len(body) <= max_response_bytes:
                    continue

                payload["messages"].pop()
                reasons.update(("serialized_byte_budget", "message_text_clipped"))
                payload["truncated"] = True
                payload["truncation_reasons"] = sorted(reasons)
                full_text = row["text"]
                row["text"] = ""
                row["text_bytes_returned"] = 0
                row["text_truncated"] = True
                payload["messages"].append(row)
                if len(render_bounded_payload()) > max_response_bytes:
                    payload["messages"].pop()
                    if row_has_db_text_truncation and not had_delivered_db_text_truncation:
                        reasons.discard("db_text_projection_limit")
                        payload["truncation_reasons"] = sorted(reasons)
                    break

                low, high = 0, len(full_text)
                best = 0
                while low <= high:
                    middle = (low + high) // 2
                    row["text"] = full_text[:middle]
                    row["text_bytes_returned"] = len(row["text"].encode("utf-8"))
                    if len(render_bounded_payload()) <= max_response_bytes:
                        best = middle
                        low = middle + 1
                    else:
                        high = middle - 1
                row["text"] = full_text[:best]
                row["text_bytes_returned"] = len(row["text"].encode("utf-8"))
                body = render_bounded_payload()
                if len(body) > max_response_bytes:
                    payload["messages"].pop()
                break

            payload["truncation_reasons"] = sorted(reasons)
            payload["truncated"] = bool(reasons) or len(payload["messages"]) < len(window)
            body = render_bounded_payload()
            if len(body) > max_response_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={"code": "response_byte_budget_too_small", "max_response_bytes": max_response_bytes},
                )
            return Response(content=body, media_type="application/json")
        return {"messages": window[:cap], "truncated": truncated, "platforms": platforms, "next_offsets": {}}
    cap = max(1, int(limit))
    delivered, truncated = archive_db.chat_group_window(
        members, offset, resume, cap,
    )
    truncated = truncated or group_truncated
    next_offsets: dict[str, float] = {}
    for m in members:
        own = [r for r in delivered if r["platform"] == m["platform"]]
        next_offsets[m["platform"]] = (
            own[-1]["offset_sec"] if own else resume.get(m["platform"], offset)
        )
    return {"messages": delivered, "truncated": truncated, "platforms": platforms, "next_offsets": next_offsets}


@router.get("/api/archive/dedupe")
def archive_dedupe():
    # content_groups: byte-identical media files (SHA-256) shared by >= 2
    # rows — the content-dedup layer, distinct from canonical_key groups.
    return raw_json({"groups": archive_db.dedupe_view(),
                     "content_groups": archive_db.content_duplicates()})


@router.post("/api/archive/jobs/clear")
def archive_jobs_clear():
    n = archive_db.clear_finished_jobs()
    return {"ok": True, "cleared": n}


@router.get("/api/archive/jobs")
def archive_jobs(limit: int = Query(50, ge=1, le=500)):
    jobs = archive_db.list_jobs(limit)
    if jobs:
        # Progress UI (QueueTab polls this every 3s): enrich each row with
        # the video's display title — the jobs table stores only ids, and
        # the videos row may be absent (cleaned or never indexed). One
        # batched lookup; a per-row N+1 on a poll would be silly. Display
        # title prefers the WS-4 original (non-auto-translated) copy, the
        # same rule search hits use.
        pairs = [(j["platform"], j["video_id"]) for j in jobs]
        placeholders = ", ".join("(?, ?)" for _ in pairs)
        titles = {
            (r["platform"], r["video_id"]): r["title"]
            for r in archive_db.query(
                "SELECT platform, video_id, "
                "COALESCE(NULLIF(original_title, ''), title) AS title "
                f"FROM videos WHERE (platform, video_id) IN ({placeholders})",
                [v for p in pairs for v in p],
            )
        }
        for j in jobs:
            j["title"] = titles.get((j["platform"], j["video_id"]), "")
    # A QUEUE WITH NO CONSUMER MUST SAY SO. Measured 2026-11-15: with
    # `features["transcribe-vod"]` false the boot gate starts no worker, yet
    # search enrichment and the scheduler kept enqueueing — `/api/archive/jobs`
    # then returned 50 rows as `queued` with `error: null`, `attempts: 0` and a
    # heartbeat 30 minutes old. The QueueTab polls this every 3 s and rendered
    # them as work in progress; nothing would ever pick them up. `blocked`
    # names the reason on the rows themselves, where the reader already looks.
    # The gate rides on the envelope as well as the rows, because the worst
    # case is the EMPTY list: with the plugin off nothing is queued, so the row
    # -level flag had nothing to attach to and the panel showed a calm "no
    # background jobs" while nothing could ever run.
    gate = None
    try:
        from services import queue_policy

        gate = queue_policy.transcribe_gate()
    except Exception:  # noqa: BLE001 - reporting must never fail the list
        logger.debug("transcribe gate lookup failed for the jobs list", exc_info=True)
    if gate and not gate["enabled"]:
        message = (
            "plugin transcribe is off, so no worker consumes this queue"
            if gate["reason"] == "plugin_off"
            else "autonomous transcription is off in settings, so nothing is queued"
        )
        for j in jobs:
            # This gate is specific to autonomous transcription. Twitch/live
            # chat has its own ALWAYS_ON capability and can be consumed by the
            # archive worker even when the transcribe plugin is disabled.
            # Applying it to every queue row made chat backfills look blocked
            # while the preview-panel backfill path was actively fetching.
            if j.get("status") == "queued" and j.get("kind") == "transcribe":
                j["blocked"] = message
    return {"jobs": jobs, "transcribe_gate": gate}


@router.post("/api/archive/jobs")
def archive_jobs_enqueue(job: dict):
    job_id = str(job.get("id") or "").strip()
    kind = str(job.get("kind") or "").strip()
    platform = str(job.get("platform") or "").strip()
    video_id = str(job.get("video_id") or "").strip()
    if not (job_id and kind and video_id):
        raise HTTPException(status_code=400, detail="id, kind and video_id required")
    _require_platform(platform)
    # Optional priority (the caller may ask for a tier explicitly); omitted
    # or unparseable keeps the historical default of 0 rather than 400ing a
    # client that never knew the field existed.
    try:
        priority = int(job.get("priority", 0))
    except (TypeError, ValueError):
        priority = 0
    try:
        archive_db.enqueue_job(job_id, kind, platform, video_id, priority=priority)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"job {job_id} already exists") from None
    threading.Thread(
        target=_start_frozen_archive_worker,
        daemon=True,
        name="archive-worker-kick",
    ).start()
    return {"ok": True, "id": job_id}


# --- user control over the queue -----------------------------------------
# The asymmetry this closes: per-DOWNLOAD pause/resume/cancel existed
# (download_manager), while a TRANSCRIPTION had no controls at all — the
# only job endpoints were list / enqueue / clear. A user watching a
# 13-hour VOD had no way to say "not that one" or "do this one next".
#
# Every action is refused with 409 when the job is not in a state it can act
# on (running, done, failed). A RUNNING job is deliberately NOT preemptable:
# the executor is mid-decode and killing it would throw away the in-flight
# chunk, so pause/cancel/prioritise only apply to queued and paused rows.
def _job_or_409(job_id: str) -> dict:
    job = archive_db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    return job


def _applied_or_409(job_id: str, applied: bool, action: str) -> dict:
    if applied:
        return {"ok": True, "id": job_id, "status": action}
    job = _job_or_409(job_id)
    raise HTTPException(
        status_code=409,
        detail=(
            f"cannot {action} job {job_id}: it is {job['status']} "
            "(running jobs are never preempted)"
        ),
    )


@router.post("/api/archive/jobs/{job_id}/pause")
def archive_job_pause(job_id: str):
    return _applied_or_409(job_id, archive_db.pause_job(job_id), "paused")


@router.post("/api/archive/jobs/{job_id}/resume")
def archive_job_resume(job_id: str):
    return _applied_or_409(job_id, archive_db.resume_job(job_id), "resumed")


@router.post("/api/archive/jobs/{job_id}/cancel")
def archive_job_cancel(job_id: str):
    return _applied_or_409(job_id, archive_db.cancel_job(job_id), "cancelled")


@router.post("/api/archive/jobs/{job_id}/priority")
def archive_job_priority(job_id: str, body: dict):
    """Re-prioritise a queued/paused job.

    Accepts a raw integer (0/100/200/300 — queue_policy's named tiers) or a
    tier NAME, so a client can say what it MEANS ('focus', 'preview',
    'search', 'background') instead of hardcoding a magic number. Unknown
    names fall back to the raw value, then to 400 if neither parses."""
    tier = str(body.get("tier") or "").strip().lower()
    tiers = {
        "background": queue_policy.PRIORITY_BACKGROUND,
        "search": queue_policy.PRIORITY_SEARCH,
        "preview": queue_policy.PRIORITY_PREVIEW,
        "focus": queue_policy.PRIORITY_FOCUS,
    }
    if tier in tiers:
        priority = tiers[tier]
    else:
        raw = body.get("priority", tier or None)
        try:
            priority = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="priority must be an integer or a tier name "
                       "(background/search/preview/focus)",
            ) from None
    return _applied_or_409(
        job_id, archive_db.set_job_priority(job_id, priority), "reprioritised"
    )


@router.post("/api/archive/focus")
async def archive_focus_stamp(body: dict):
    """Record that the user is interacting with an item right now.

    The worker consults this BEFORE claiming a transcribe job: while a focus
    is live, the focused VOD gets the transcribe queue and the others wait
    (chat/events keep draining). The record expires on its own after
    queue_policy.FOCUS_TTL_S, so a client that never sends a release — a
    closed tab, a crashed renderer — cannot wedge the queue.

    An empty body (or a missing video_id) RELEASES the focus, which is the
    natural 'the user navigated away' signal."""
    platform = str(body.get("platform") or "").strip().lower()
    video_id = str(body.get("video_id") or "").strip()
    # OFF THE EVENT LOOP. This route is `async def`, so its body runs on the
    # asyncio loop, and every archive_db call here is BLOCKING sqlite on the
    # shared write connection. Measured 2026-10-13 with py-spy against a live
    # hung process - the stack was unambiguous:
    #
    #   MainThread:
    #       execute (services/archive_db.py:1742)
    #       clear_user_focus (services/archive_db.py:3504)
    #       archive_focus_stamp (routers/archive.py:1280)
    #
    # while EVERY background thread (boot-maintenance, archive-watchdog,
    # archive-scheduler, app-activity-hb, entity-watcher, app-activity_0) sat on
    # the same archive_db.execute line waiting for the write lock. One blocked
    # sync call here froze the loop for the whole busy_timeout, /api/health could
    # not answer, and the supervisor killed an API that was merely waiting on its
    # own database - which the owner experienced as previews that never load.
    # run_in_executor is the pattern the rest of this router already uses.
    loop = asyncio.get_running_loop()
    if not video_id or platform not in archive_db.PLATFORMS:
        await loop.run_in_executor(None, archive_db.clear_user_focus)
        return {"ok": True, "focus": None}
    await loop.run_in_executor(
        None, archive_db.set_user_focus, platform, video_id
    )
    # Bump the focused item's job to the focus tier so it also wins the
    # priority ordering against older queued work. Never touches a running
    # job (set_job_priority refuses) — a running job is already past the
    # claim decision, which is the no-preemption invariant.
    try:
        await loop.run_in_executor(
            None,
            archive_db.set_job_priority,
            f"transcribe-{platform}-{video_id}",
            queue_policy.PRIORITY_FOCUS,
        )
    except Exception:
        logger.debug("focus priority bump skipped", exc_info=True)
    return {"ok": True, "focus": {"platform": platform, "video_id": video_id}}



from pydantic import BaseModel


class ChatExportRequest(BaseModel):
    platform: str
    video_id: str
    start_sec: float | None = None
    end_sec: float | None = None
    full: bool = True


@router.post("/api/archive/chat/export")
def export_chat(body: ChatExportRequest):
    from services.download_sidecars import write_chat_sidecar
    from utils import download_kind_dir
    from deps import settings_mgr

    _require_platform(body.platform)
    opts = settings_mgr.get()
    dest_dir = download_kind_dir(opts, "chat")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{body.platform}-{body.video_id}.chat.txt"
    start = None if body.full else body.start_sec
    end = None if body.full else body.end_sec
    path = write_chat_sidecar(
        str(dest), body.platform, body.video_id, start_sec=start, end_sec=end,
    )
    if not path:
        raise HTTPException(status_code=404, detail="No chat history for this video")
    return {"path": path}


# --- Deep channel-transcript search (background sweep jobs) -----------------

# Searches the TRANSCRIPTS of every video of a channel (uploads + shorts +
# streams), not just titles. It is deliberately a job, not a request: a full
# sweep walks the channel tabs, skips videos already covered by the transcript
# cache, and fetches only what is missing — bounded concurrency (2) and
# yt-dlp pacing (1.5s) per the repo's YouTube bot-gate discipline. Fetched
# transcripts are written through to the same archive_db.transcripts cache the
# rest of the app uses (and mirrored into the subtitles LRU), so a second
# query on the same channel never re-downloads captions.

_DEEP_JOB_CAP = 50
_DEEP_TAB_LIMIT = 1000  # per-tab enumeration ask (== playlist ceiling)
# Hard cap on the DEDUPED merged enumeration across all three tabs. The
# sweep pages each tab past the first window (see _deep_enumerate) so a
# channel with >1000 uploads searchable deep is walked exhaustively up to
# this bound; truncation is reported honestly when the merge exceeds it.
_DEEP_ENUM_MAX = 5000
# Aggregate result bounds: _deep_match_chat/_deep_match_titles each stop at
# their per-source cap (chat / titles independently), and the job's combined
# `results` list stops adding beyond the total cap. Without these a sweep
# could emit one hit per matching message over up to _DEEP_ENUM_MAX videos
# with NO bound — a hot chat-heavy channel would accumulate an unbounded
# results list that the ~2s status poll then copies + JSON-serves every poll.
_DEEP_SOURCE_RESULT_CAP = 2000
_DEEP_TOTAL_RESULT_CAP = 10000
_DEEP_SNIPPET_PAD = 120
_DEEP_FETCH_CONCURRENCY = 2
_DEEP_MIN_GAP_S = 1.5  # mirrors archive_ytdlp._ORIGINAL_MIN_GAP_S
_DEEP_SQL_CHUNK = 500
_DEEP_RUNNING_CAP = 2  # concurrent sweeps across ALL channels (bot-gate discipline)
# Max concurrent channel caption-ingest pumps (channel-add + scheduler).
_DEEP_CAPTION_PUMP_CAP = 2
# Caption-ingest persistent cursor: keep the per-channel cursor fresh every
# N videos so a crash/restart loses at most that many caption fetches.
_DEEP_CURSOR_EVERY = 20
# Scope refresh TTL for the caption-ingest cursor store: the scheduler pass
# re-enumerates a channel's tabs at most once per interval, so a long
# backlog never re-crawls all three tabs on every 180s pass.
_DEEP_ENUM_CACHE_TTL_S = 180.0

_deep_jobs: dict[str, dict] = {}
_deep_jobs_lock = threading.Lock()
# Lazy deep_jobs-table ensure (per resolved DB path so a test that rebinds
# VODRIP_ARCHIVE_DB still creates the table on its fresh scratch DB).
_deep_jobs_tables_ok: set[str] = set()
# Per-channel in-memory enumerate cache (monotonic ts, items, truncated).
# Up to 1000 rows per channel, and the TTL was only consulted on a HIT — a
# channel swept once and never again kept its list for the process lifetime
# (audit 2026-11-01, P2). Pruned on write.
_deep_enumerate_cache: dict[str, tuple[float, list[dict], bool]] = {}
_DEEP_ENUM_CACHE_MAX = 64


def _prune_deep_enumerate_cache(now: float) -> None:
    """Drop expired channel lists, then oldest-first past the cap."""
    for _k, _row in list(_deep_enumerate_cache.items()):
        if now - _row[0] >= _DEEP_ENUM_CACHE_TTL_S:
            _deep_enumerate_cache.pop(_k, None)
    while len(_deep_enumerate_cache) > _DEEP_ENUM_CACHE_MAX:
        _deep_enumerate_cache.pop(
            min(_deep_enumerate_cache, key=lambda k: _deep_enumerate_cache[k][0]),
            None,
        )
# Per-channel caption-ingest locks: settings channel-add and the scheduler
# pass may race on the same channel's cursor — serialize the sweep pump.
_caption_ingest_locks: dict[str, threading.Lock] = {}
_caption_ingest_locks_guard = threading.Lock()
# Fetch pacing is GLOBAL, not per-job: two sweeps from two clients must
# still start yt-dlp calls >=_DEEP_MIN_GAP_S apart. Closure-local pace
# would let each job blast YouTube independently.
_deep_pace = {"last": 0.0}
_deep_pace_lock = threading.Lock()
# Global count of concurrently-RUNNING channel caption-ingest pumps
# (channel-add + scheduler). Bounded so a burst of channel-adds can't blast
# the bot gate; the per-channel pump lock already prevents same-channel
# races, this caps cross-channel parallelism on top.
_caption_pump_active = 0
_caption_pump_active_lock = threading.Lock()

def _deaccent(text: str) -> str:
    """casefold + strip combining marks (á→a, ç→c) for accent-insensitive match."""
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )


def _deaccent_map(text: str) -> tuple[str, list[int]]:
    """Like ``_deaccent`` but also returns an offset map: index in the
    deaccented string -> index in the ORIGINAL ``text``.

    NFKD casefold is not always length-preserving (ß→ss), so a match found
    over the deaccented string cannot be blindly re-sliced on the original —
    the offsets must be carried back through this map."""
    import unicodedata

    out: list[str] = []
    map_: list[int] = []
    for i, c in enumerate(text):
        for d in unicodedata.normalize("NFKD", c.casefold()):
            if not unicodedata.combining(d):
                out.append(d)
                map_.append(i)
    return "".join(out), map_


def _deep_snippet(text: str, start: int, end: int) -> str:
    """±_DEEP_SNIPPET_PAD window around the match, ellipsised at each cut."""
    lo = max(0, start - _DEEP_SNIPPET_PAD)
    hi = min(len(text), end + _DEEP_SNIPPET_PAD)
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    return prefix + text[lo:hi].strip() + suffix


def _deep_match_segments(raw_query: str, segments: list[tuple[float, str]]) -> list[dict]:
    """EVERY occurrence of the query in (start_sec, text) segments.

    LITERAL substring match over the deaccented/casefolded text (never
    regex — pt-BR queries like 'R$ 10' or '$100' must match literally, and
    no path may run a user-supplied pattern with the GIL held). Match
    offsets are mapped back to ORIGINAL text indices so the snippet keeps
    the accent characters; ts is the segment start in seconds. Returns one
    hit per occurrence (a caption may contain the query multiple times) —
    there is no per-video result cap: a deep query must surface every match
    it is asked about."""
    q = _deaccent(raw_query.strip())
    if not q:
        return []
    out: list[dict] = []
    for start_sec, text in segments:
        deaccented, offmap = _deaccent_map(text)
        idx = deaccented.find(q)
        while idx >= 0:
            # Map the match span back to original-text indices (the map is
            # monotone non-decreasing; end-offset is the char AFTER the
            # match).
            orig_start = offmap[idx]
            orig_end = offmap[idx + len(q) - 1] + 1
            out.append(
                {"ts": int(start_sec), "snippet": _deep_snippet(text, orig_start, orig_end)}
            )
            # Advance past this match so overlapping repeats (e.g. "aaa" in
            # "aaaa") still count each occurrence.
            idx = deaccented.find(q, idx + len(q))
    return out


def _deep_match_chat(raw_query: str, video_ids: list[str]) -> tuple[list[dict], bool]:
    """Query matches against archived CHAT messages of the swept videos.

    Plain chunked SELECT over the messages table (owned/compatible with the
    archive_db API — we call the public query() only, never its internals).
    Returns (hits, capped): one hit {"video_id", "ts", "snippet",
    "source": "chat"} per message whose text contains the query as a
    deaccented substring (a message counts as a single hit; its whole text
    is the snippet). Matching STOPS at _DEEP_SOURCE_RESULT_CAP, with
    `capped` True when the bound was reached — the caller surfaces it as
    truncated_results so a hot chat-heavy channel can't accumulate an
    unbounded hit list.
    """
    q = _deaccent(raw_query.strip())
    if not q or not video_ids:
        return [], False
    hits: list[dict] = []
    for i in range(0, len(video_ids), _DEEP_SQL_CHUNK):
        chunk = video_ids[i : i + _DEEP_SQL_CHUNK]
        ph = ",".join("?" * len(chunk))
        for r in archive_db.query(
            "SELECT video_id, offset_sec, text FROM messages "
            f"WHERE platform='youtube' AND video_id IN ({ph})",
            chunk,
        ):
            if len(hits) >= _DEEP_SOURCE_RESULT_CAP:
                return hits, True
            text = str(r["text"] or "")
            if q in _deaccent(text):
                hits.append({
                    "video_id": str(r["video_id"] or ""),
                    "ts": int(float(r["offset_sec"] or 0.0)),
                    "snippet": _deep_snippet(text, 0, len(text)),
                    "source": "chat",
                })
    return hits, len(hits) >= _DEEP_SOURCE_RESULT_CAP


def _deep_match_titles(raw_query: str, video_ids: list[str]) -> tuple[list[dict], bool]:
    """Query matches against video TITLES of the swept videos.

    Matches the deaccented concatenation of `title` and `original_title`
    (covers non-YT-dlp ingest that stored the raw uploader title separately).
    Returns (hits, capped): one hit {"video_id", "ts": 0, "snippet",
    "source": "title"} per matching video. First-placed because it neither
    needs a fetch nor a transcript — it always answers from the videos
    table. Matching STOPS at _DEEP_SOURCE_RESULT_CAP (a huge channel whose
    every title matches must not grow an unbounded list).
    """
    q = _deaccent(raw_query.strip())
    if not q or not video_ids:
        return [], False
    hits: list[dict] = []
    for i in range(0, len(video_ids), _DEEP_SQL_CHUNK):
        chunk = video_ids[i : i + _DEEP_SQL_CHUNK]
        ph = ",".join("?" * len(chunk))
        for r in archive_db.query(
            "SELECT video_id, title, original_title FROM videos "
            f"WHERE platform='youtube' AND video_id IN ({ph})",
            chunk,
        ):
            if len(hits) >= _DEEP_SOURCE_RESULT_CAP:
                return hits, True
            title = f"{str(r['title'] or '')} {str(r['original_title'] or '')}".strip()
            if title and q in _deaccent(title):
                hits.append({
                    "video_id": str(r["video_id"] or ""),
                    "ts": 0,
                    "snippet": _deep_snippet(title, 0, len(title)),
                    "source": "title",
                })
    return hits, len(hits) >= _DEEP_SOURCE_RESULT_CAP


def _deep_enumerate(handle: str) -> tuple[list[dict], bool, int]:
    """All channel videos (uploads+shorts+streams), newest-first, deduped.

    Seam for tests. Returns (items, truncated, enumerated_total): *items* is
    the deduped newest-first list (capped at _DEEP_ENUM_MAX), *truncated* is
    True when any tab failed, any window saturated its bound, or the merged
    set exceeded the hard cap (a partial sweep must never claim full
    coverage), and *enumerated_total* is the deduped merged COUNT BEFORE the
    hard-cap cut — consumers use it to report how far the crawl really got.

    Pagination: each tab is paged in _DEEP_TAB_LIMIT windows via the
    guarded flat extract's `start` offset (playlist_items window starting at
    `start+1`). A saturated window (raw crawl == the window bound) MAY have
    more pages behind it, so the walk pages forward; it STOPS when a window
    reports `saturated == False` (the tab is genuinely exhausted — a fully
    covered by the pages walked so far). Because a first saturated window is
    resolved by a later covered window, truncation is NOT set merely for
    seeing saturation — it is set only when the walk cannot cover the whole
    tab: a window errored, or the merged crawl hit the hard _DEEP_ENUM_MAX
    cap while a tab still reported saturation (the while-else below).

    The saturation asked for is the RAW crawl bound (list_order >=
    playlistend), not the show-more `has_more`: this sweep asks at the
    1000-row ceiling, where has_more is force-False by design (a deeper ask
    could never serve new rows) and would otherwise hide truncation.

    Governor: every window is admitted against the learned YouTube budget by
    the chokepoint itself (list_channel_videos_sync, source="auto"), which is
    where the single token per window is drawn. A refused window stops the
    WHOLE enumeration rather than the current tab: the pool is platform-wide,
    so continuing would pay the bounded wait once per remaining tab/window and
    stall the scheduler that drives this pass. A stop is reported as truncated
    — the next pass re-crawls from a fresh cursor.
    """
    from services import youtube_service
    from services.youtube_service import list_channel_videos_sync

    # The governor's refusal class, borrowed from the chokepoint that owns the
    # gate. Resolved here (not imported directly) so this file keeps working
    # if the governor module is unavailable.
    refusal = youtube_service._governor_refusal()
    governor_stop = False
    merged: dict[str, dict] = {}
    truncated = False
    for tab in ("videos", "shorts", "streams"):
        offset = 0
        while offset < _DEEP_ENUM_MAX:
            try:
                rows, _has_more, saturated = list_channel_videos_sync(
                    handle,
                    _DEEP_TAB_LIMIT,
                    start=offset,
                    playlist=tab,
                    enrich=False,
                    return_has_more=True,
                    return_crawl_saturation=True,
                    # This is the sweep's own background crawl, so it opts into
                    # the AUTO pool: it may pace a bounded wait rather than
                    # fail fast. A USER caller (the channel panel) does not.
                    source="auto",
                )
            except refusal as exc:
                # Budget exhausted — stop the WHOLE enumeration, not just this
                # tab. The pool is platform-wide, so the remaining tabs and
                # windows would each pay the bounded wait again: three tabs x
                # N windows is exactly the 20x-stall a batch loop must not do.
                # Coverage is honestly partial and the next pass re-crawls.
                #
                # No acquire() here on purpose: the ONE token for this window
                # was already drawn inside list_channel_videos_sync. This is
                # loop control only — gating the operation again from the
                # caller would double-charge the same logical walk.
                logger.info("deep enumerate stopped by the rate governor: %s", exc)
                truncated = True
                governor_stop = True
                break
            except Exception as exc:
                logger.debug("deep enumerate tab %s window %s failed: %s", tab, offset, exc)
                # A window that errored yielded NOTHING — the result set is
                # silently incomplete; report it as truncated (honest
                # partial) and stop paging this tab.
                truncated = True
                break
            for v in rows:
                vid = str(v.get("id") or "").strip()
                if vid and vid not in merged:
                    merged[vid] = v
            if len(merged) >= _DEEP_ENUM_MAX:
                # Hard cap — the tab (or cross-tab merge) has more we did
                # not crawl. Honest partial.
                truncated = True
                break
            if not bool(saturated):
                break  # tab exhausted: fully covered by pages walked
            offset += _DEEP_TAB_LIMIT
        else:
            # while exited at the offset cap while the tab NEVER reported
            # non-saturated — deeper windows exist beyond the cap we did
            # not crawl. Truncated.
            truncated = True
        if governor_stop:
            break
    items = list(merged.values())

    def _ts(v: dict) -> float:
        raw = str(v.get("created_at") or "")
        try:
            return datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return 0.0

    items.sort(key=_ts, reverse=True)
    enumerated_total = len(items)
    return items, truncated, enumerated_total


def _deep_fetch_transcript(video_id: str) -> dict:
    """One caption fetch for the sweep; returns the subtitles payload.

    Seam for tests. Raises on transport/bot-gate failure (the runner
    classifies); an empty ``rows``/has_subtitles=False is a NO-CAPTIONS
    verdict, not an error."""
    from routers.subtitles import _fetch_subtitles, _subtitle_langs_default

    langs = [x.strip() for x in _subtitle_langs_default().split(",") if x.strip()]
    return _fetch_subtitles(f"https://www.youtube.com/watch?v={video_id}", langs)


def _deep_store_transcript(video_id: str, payload: dict) -> list[tuple[float, str]]:
    """Write-through the fetched captions into the shared transcript cache.

    Same table/lang semantics as the ingest path (insert_transcript), plus
    the subtitles LRU mirror (set for empty verdicts too) — the durable
    cache is the DB. Returns the (start_sec, text) segments for matching."""
    rows = [r for r in (payload.get("rows") or []) if (r.get("text") or "").strip()]
    segments: list[tuple[float, str]] = []
    # Mirror into the subtitles LRU BEFORE the no-captions early return, so
    # an empty verdict (rows==[], has_subtitles=False) is cached server-side
    # too — otherwise /subtitles re-fetches a video the sweep already probed
    # (the DB holds no row to short-circuit on). Best-effort; the DB is the
    # cache of record for real transcripts.
    try:
        from routers.subtitles import _MISS, _subs_cache

        if _subs_cache.get(video_id) is _MISS:
            _subs_cache.put(video_id, payload)
    except Exception:
        logger.debug("archive: swallowed in a best-effort path", exc_info=True)
    if not rows:
        return segments
    try:
        archive_db.insert_transcript(
            "youtube",
            video_id,
            [
                {
                    "seg_idx": i,
                    "start_sec": float(r.get("offset_sec") or 0.0),
                    "end_sec": float(
                        rows[i + 1].get("offset_sec")
                        if i + 1 < len(rows)
                        else (float(r.get("offset_sec") or 0.0) + 2.0)
                    ),
                    "text": str(r.get("text") or ""),
                }
                for i, r in enumerate(rows)
            ],
            lang=payload.get("lang"),
        )
    except Exception as exc:
        logger.debug("deep transcript cache write failed for %s: %s", video_id, exc)
    return [(float(r.get("offset_sec") or 0.0), str(r.get("text") or "")) for r in rows]




def _deep_covered_ids(video_ids: list[str]) -> tuple[set[str], set[str]]:
    """Batched pre-skip probe: (has_transcript, fresh no-captions marker).

    Two IN-chunk SELECTs total — never per-video existence checks (an
    800-video sweep would issue 800 round-trips otherwise)."""
    covered: set[str] = set()
    marked: set[str] = set()
    now = datetime.now(timezone.utc)
    # An age gate is terminal in this product: retrying would spend the
    # user's stored cookies on an age-restricted video, so the park never
    # expires. Ordinary no-captions verdicts still use the freshness window.
    try:
        from services.archive_db import CAPTIONS_PARK_AGE_GATE_KINDS

        age_park_kinds = frozenset(CAPTIONS_PARK_AGE_GATE_KINDS)
    except Exception:  # noqa: BLE001 — older DB module: TTL behaviour only
        age_park_kinds = frozenset()
    for i in range(0, len(video_ids), _DEEP_SQL_CHUNK):
        chunk = video_ids[i : i + _DEEP_SQL_CHUNK]
        ph = ",".join("?" * len(chunk))
        for r in archive_db.query(
            f"SELECT DISTINCT video_id FROM transcripts WHERE platform='youtube' AND video_id IN ({ph})",
            chunk,
        ):
            covered.add(str(r["video_id"]))
        for r in archive_db.query(
            "SELECT video_id, captions_unavailable_at, captions_unavailable_kind "
            "FROM videos "
            f"WHERE platform='youtube' AND video_id IN ({ph}) AND captions_unavailable_at IS NOT NULL",
            chunk,
        ):
            # Age-gate parks never expire — no stored cookies are spent on
            # an age-restricted video, signed in or not.
            if str(r["captions_unavailable_kind"] or "") in age_park_kinds:
                marked.add(str(r["video_id"]))
                continue
            try:
                if now - datetime.fromisoformat(str(r["captions_unavailable_at"])) < timedelta(
                    seconds=_deep_marker_fresh_s()
                ):
                    marked.add(str(r["video_id"]))
            except (TypeError, ValueError):
                logger.debug("archive: swallowed in a best-effort path", exc_info=True)  # unparseable stamp — treat as absent (retry once)
    return covered, marked


def _deep_marker_fresh_s() -> float:
    from services.archive_scheduler import CAPTIONS_UNAVAILABLE_FRESH_S

    return float(CAPTIONS_UNAVAILABLE_FRESH_S)


def _deep_seed_video_rows(handle: str, videos: list[dict]) -> None:
    """Ensure every swept video has a videos row so the no-captions marker
    (UPDATE-only) can stick on it and hits carry title/date. Only missing
    ids are upserted — archive fields are never touched either way.

    The missing rows go out in ONE batched upsert (archive_db executemany in
    a single transaction), not one INSERT per video: a 2005-video sweep used
    to pay 2005 round-trips (~6.6s) before it could start fetching captions."""
    ids = [str(v.get("id") or "") for v in videos if v.get("id")]
    existing: set[str] = set()
    for i in range(0, len(ids), _DEEP_SQL_CHUNK):
        chunk = ids[i : i + _DEEP_SQL_CHUNK]
        ph = ",".join("?" * len(chunk))
        for r in archive_db.query(
            f"SELECT video_id FROM videos WHERE platform='youtube' AND video_id IN ({ph})",
            chunk,
        ):
            existing.add(str(r["video_id"]))
    missing: list[dict] = []
    for v in videos:
        vid = str(v.get("id") or "")
        if not vid or vid in existing:
            continue
        kind = {"video": "vod", "short": "short", "stream": "stream"}.get(
            str(v.get("content_kind") or ""), "vod"
        )
        missing.append({
            "platform": "youtube",
            "video_id": vid,
            "channel": str(v.get("channel") or handle),
            "title": str(v.get("title") or ""),
            "kind": kind,
            "started_at": v.get("created_at"),
            "duration_sec": v.get("duration"),
            "duration_string": v.get("duration_string"),
            "views": v.get("views"),
            "thumbnail_url": v.get("thumbnail_url"),
        })
    if not missing:
        return
    try:
        archive_db.upsert_channel_videos_bulk(missing)
    except Exception as exc:
        logger.debug("deep seed batch failed (%d rows): %s", len(missing), exc)


# --- deep_jobs persistence table --------------------------------------------
#
# One table backs BOTH consumers of the same monotonic caption work — deep
# channel-search sweeps (kind='deep') and the channel-add/scheduler caption
# ingest (kind='caption'). A cursor = index into the deduped newest-first
# enumerated video list: the index of the next video to process. Persisting
# it lets a restart resume mid-sweep instead of re-crawling every caption.
# The table lives OUTSIDE archive_db.SCHEMA (that file is SearchFix's) — we
# create it additively/idempotently through the app's schema-ready EXECUTE
# path, so it needs no schema migration hook.
_DEEP_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS deep_jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'deep',
    handle TEXT NOT NULL,
    handle_norm TEXT NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL,
    scanned INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    cursor INTEGER,
    truncated INTEGER NOT NULL DEFAULT 0,
    no_transcript INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    age_parked INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _ensure_deep_jobs_table() -> None:
    """Lazy-create deep_jobs on the resolved DB path. Keyed per DB path so a
    test that rebinds VODRIP_ARCHIVE_DB to a fresh scratch DB still gets the
    table (an unconditional module-global cache would skip it).

    age_parked is added ADDITIVELY for a deep_jobs table created before this
    column existed (CREATE TABLE IF NOT EXISTS is a no-op on it): a sweep
    parked its videos into the video rows regardless, so the count has to land
    somewhere durable too, or a recovered job reports 0 — the exact hole this
    column closes. Pre-existing rows default to 0 (that run's per-run count was
    never persisted; the per-video parks themselves are intact and reported
    through /api/archive/videos)."""
    path = str(archive_db._db_path())
    if path in _deep_jobs_tables_ok:
        return
    archive_db.execute(_DEEP_JOBS_DDL)
    try:
        cols = {str(r["name"]) for r in archive_db.query("PRAGMA table_info(deep_jobs)")}
        if "age_parked" not in cols:
            archive_db.execute(
                "ALTER TABLE deep_jobs ADD COLUMN age_parked INTEGER NOT NULL DEFAULT 0"
            )
    except sqlite3.Error as exc:
        logger.debug("deep_jobs age_parked migration failed: %s", exc)
    _deep_jobs_tables_ok.add(path)
    # A fresh process must not inherit an earlier process's 'running' cursors
    # as if a thread owned them — the same lazy point the table is created at
    # (see _deep_reap_stale_caption_cursors).
    _deep_reap_stale_caption_cursors()


# This process's own start, the reference point the restart-safe caption
# reaper compares a cursor's `updated_at` against. A cursor touched inside this
# process's lifetime can still have a live pump thread; one whose last write
# PREDATES this process cannot — the thread that wrote it is gone.
_ARCHIVE_ROUTER_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


def _deep_reap_stale_caption_cursors() -> int:
    """Close `kind='caption'` cursors whose pump thread died with an earlier process.

    RESTART-SAFE predicate: `updated_at` < this process's start. A live pump
    rewrites its row at the end of every pass and every `_DEEP_CURSOR_EVERY`
    videos inside one, so a cursor owned by a running thread always carries an
    `updated_at` inside the process lifetime and is LEFT ALONE. The row keeps
    `scanned`/`cursor` (the pump resumes from `cursor`, not from `status`), and
    a cursor that already reached its total is closed as 'done' — the repo's
    resumable vocabulary for a stopped deep row is 'interrupted', so no new
    status value is introduced.

    MEASURED 2026-11-09 on the live archive: 15 of 16 caption cursors were
    'running' with an `updated_at` older than the process; six sat at
    scanned == total, and ten froze inside the same 33 minutes (one process
    death, not ten per-channel failures). `_deep_mark_orphaned` deliberately
    refuses this family, and the reason it gives — a live cursor is owned by a
    pump thread — is exactly what the timestamp predicate now proves.

    Idempotent: a second call matches nothing. The caller must have created the
    table (`_ensure_deep_jobs_table` is the only caller, right after DDL).
    """
    try:
        cur = archive_db.execute(
            "UPDATE deep_jobs SET status = CASE "
            "WHEN total > 0 AND scanned >= total THEN 'done' ELSE 'interrupted' END "
            "WHERE kind='caption' AND status='running' AND updated_at < ?",
            (_ARCHIVE_ROUTER_STARTED_AT,),
        )
        reaped = int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001 — startup bookkeeping must never break the router
        logger.debug("caption cursor reap failed: %s", exc)
        return 0
    if reaped:
        logger.info(
            "closed %d orphaned caption-ingest cursor(s) from an earlier process",
            reaped,
        )
    return reaped


def _deep_jobs_put(row: dict) -> None:
    """Upsert one deep_jobs row (deep-store cursor/resume state)."""
    _ensure_deep_jobs_table()
    archive_db.execute(
        """INSERT INTO deep_jobs
             (id, kind, handle, handle_norm, query, status, scanned, total,
              cursor, truncated, no_transcript, error, age_parked, started_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             kind=excluded.kind, handle=excluded.handle,
             handle_norm=excluded.handle_norm, query=excluded.query,
             status=excluded.status, scanned=excluded.scanned,
             total=excluded.total, cursor=excluded.cursor,
             truncated=excluded.truncated, no_transcript=excluded.no_transcript,
             error=excluded.error, age_parked=excluded.age_parked,
             updated_at=excluded.updated_at""",
        (
            row.get("id", ""), row.get("kind", "deep"),
            row.get("handle", ""), row.get("handle_norm", ""),
            row.get("query", ""), row.get("status", "running"),
            int(row.get("scanned", 0)), int(row.get("total", 0)),
            row.get("cursor"), int(row.get("truncated", 0)),
            int(row.get("no_transcript", 0)), row.get("error"),
            int(row.get("age_parked", 0)),
            row.get("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds")),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
    )


def _deep_jobs_caption_get(handle_norm: str) -> Optional[dict]:
    """Current caption-ingest cursor row for a channel (latest by updated_at),
    or None — the channel has no captured cursor yet (enumerate fresh)."""
    _ensure_deep_jobs_table()
    rows = archive_db.query(
        """SELECT id, handle, handle_norm, query, status, scanned, total, cursor,
                  truncated, no_transcript, error, started_at, updated_at
           FROM deep_jobs WHERE kind='caption' AND handle_norm=?
           ORDER BY updated_at DESC LIMIT 1""",
        (handle_norm,),
    )
    return dict(rows[0]) if rows else None


def _deep_caption_lock(handle_norm: str) -> threading.Lock:
    """Per-channel pump lock (settings channel-add may race the scheduler
    pass on the same channel's cursor)."""
    with _caption_ingest_locks_guard:
        return _caption_ingest_locks.setdefault(handle_norm, threading.Lock())


# --- caption ingest (channel-add / scheduler) ------------------------------

def _deep_caption_created_key(v: dict) -> tuple[int, str]:
    """Sort key for the caption pump's OLDEST-FIRST walk: the ISO created_at
    (lexicographically comparable when present), missing mapped to the
    smallest sentinel so an unknown-date video is treated as OLDEST and
    processed first. Stable sorting keeps the enumerate's within-tab order
    for equal dates."""
    created = str(v.get("created_at") or "")
    return (0 if not created else 1, created)


def _run_channel_caption_ingest(
    handle: str, *, budget: Optional[int] = None
) -> dict:
    """Pump one channel's caption ingest forward from its persistent cursor.

    Scope = the FULL enumerated uploads+shorts+streams list (a fresh cursor
    enumerates all three tabs once; an existing cursor reuses the cached
    enumerate). Each pass processes up to *budget* videos that are not
    covered (_youtube_covered), respecting the global pace/gate, advancing
    the deep_jobs cursor so the next pass (or a post-restart resume)
    continues exactly where this one stopped. Shorts are NOT skipped a
    priori — they may carry captions worth archiving.

    Runs on a worker thread (never the event loop). Returns a stats dict.
    """
    norm = _deep_handle_norm(handle)
    lock = _deep_caption_lock(norm)
    with lock:
        from services import yt_gate

        now = time.monotonic()
        cached = _deep_enumerate_cache.get(norm)
        if cached is None or now - cached[0] >= _DEEP_ENUM_CACHE_TTL_S:
            # THE ENUMERATE IS THE EXPENSIVE HALF (measured 2026-10-30, §80.2).
            # py-spy's GIL holder was `_deep_enumerate` → `_union_rss_shorts` →
            # yt-dlp, and it runs BEFORE the per-video loop — so the owner gate
            # inside that loop never protected it. A pass that starts while the
            # owner is clicking must not begin a three-tab enumeration at all.
            # Nothing is marked: the cache stays cold and the next quiet pass
            # enumerates normally.
            if _owner_is_active():
                _row = _deep_jobs_caption_get(norm)
                return {
                    "scanned": 0,
                    "no_transcript": 0,
                    "processed": 0,
                    "cursor": int(_row.get("cursor") or 0) if _row else 0,
                }
            try:
                raw_videos, truncated, _enumerated_total = _deep_enumerate(handle)
            except Exception as exc:
                logger.debug("caption ingest enumerate failed for %s: %s", handle, exc)
                return {"scanned": 0, "no_transcript": 0, "error": str(exc)[:200]}
            # OLDEST-FIRST for the pump (the raw _deep_enumerate is
            # newest-first, suited to the deep-search sweep that pre-receives
            # its whole id set — but this pump's persistent cursor is a
            # monotonic resume index that REQUIRES append-only ordering: a
            # newest-first sequence PREPENDS new uploads, which would land
            # them BELOW a stale cursor forever (they'd never be captioned),
            # and a cursor==len would no-op the pump permanently. Sorting
            # oldest-first (append-only) means every new upload lands at the
            # TAIL, so a resume with cursor < len always reaches it. Stable;
            # a missing created_at is treated as OLDEST (processed first).
            videos = sorted(raw_videos, key=_deep_caption_created_key)
            _prune_deep_enumerate_cache(now)
            _deep_enumerate_cache[norm] = (now, videos, bool(truncated))
        else:
            videos, truncated = cached[1], cached[2]

        # One-time migration note: cursors persisted before the oldest-first
        # flip were indexes INTO the raw newest-first sequence, so after the
        # flip their positions shift once. That re-scan is cheap because the
        # covered-set probe (_deep_covered_ids) and the no-captions marker
        # short-circuit videos that already have transcripts/markers — no
        # remote fetch happens for already-processed videos, only the local
        # existence probe.

        if not videos:
            return {"scanned": 0, "no_transcript": 0, "truncated": False}

        row = _deep_jobs_caption_get(norm)
        cursor = int(row.get("cursor") or 0) if row else 0
        cursor = max(0, min(cursor, len(videos)))

        _deep_seed_video_rows(handle, videos)
        ids = [str(v.get("id") or "") for v in videos]
        # Age-gated parks are terminal: no un-park before the covered probe.
        covered, _marked = _deep_covered_ids(
            ids[cursor:] if cursor < len(ids) else []
        )

        from services.archive_scheduler import _youtube_covered

        budget = _yt_default_budget() if budget is None else int(budget)
        spawned_budget = max(0, budget)
        processed = 0
        no_transcript = 0
        idx = cursor
        while idx < len(videos) and processed < spawned_budget:
            # Bot-gate freeze: park (do NOT burn budget, do NOT advance the
            # cursor) until the freeze lifts — a gated pump would otherwise
            # fail every fetch fast behind the wall and either pile markers
            # or walk the cursor past videos it never actually captioned.
            # The scheduler picks the channel up again once the gate clears.
            if yt_gate.youtube_gate_active():
                break
            # OWNER-FIRST (measured 2026-10-30, §80.1). The scheduler yields
            # between CHANNELS (`_owner_took_over`), but one channel's pump is
            # minutes of yt-dlp — and py-spy caught this very loop holding the
            # API process's CPU while the owner was clicking:
            #
            #   Thread (active+gil): "channel_1"
            #     traverse_obj (yt_dlp\utils\traversal.py:239)
            #     probe (backend\services\youtube_service.py:433)
            #     _union_rss_shorts (backend\services\youtube_service.py:496)
            #
            # Same contract as the bot-gate break above: park, do NOT burn budget,
            # do NOT advance past the video that was not processed. The next pass
            # resumes on it.
            if _owner_is_active():
                break
            v = videos[idx]
            vid = str(v.get("id") or "")
            if vid and vid not in covered:
                if not _youtube_covered(vid):
                    ok = _paced_caption_fetch(vid, handle)
                    if not ok and yt_gate.youtube_gate_active():
                        # A gate-classified fetch failure parks the pump and,
                        # crucially, does NOT advance idx/processed — the
                        # cursor stays on this unprocessed video so a later
                        # pass (or the scheduler, once the gate clears)
                        # retries it instead of permanently skipping it.
                        break
                    processed += 1
                    if not ok:
                        no_transcript += 1
                else:
                    covered.add(vid)
            idx += 1
            if (idx - cursor) % _DEEP_CURSOR_EVERY == 0:
                _deep_jobs_put({
                    "id": f"caption-{norm}", "kind": "caption",
                    "handle": handle, "handle_norm": norm, "query": "",
                    "status": "running", "scanned": idx,
                    "total": len(videos), "cursor": idx,
                    "truncated": int(bool(truncated)),
                    "no_transcript": no_transcript, "error": None,
                })
        _deep_jobs_put({
            "id": f"caption-{norm}", "kind": "caption",
            "handle": handle, "handle_norm": norm, "query": "",
            # A pass that reached the end of the enumerated scope CLOSES the
            # cursor instead of leaving it 'running' (MEASURED 2026-11-09: six
            # live cursors sat at scanned == total, finished and never
            # closed). A budget-limited pass keeps 'running': more is due.
            "status": "done" if idx >= len(videos) else "running",
            "scanned": idx, "total": len(videos),
            "cursor": idx, "truncated": int(bool(truncated)),
            "no_transcript": no_transcript, "error": None,
        })
        return {
            "scanned": idx - cursor,
            "processed": processed,
            "no_transcript": no_transcript,
            "truncated": bool(truncated),
            "cursor": idx,
        }


def _owner_is_active() -> bool:
    """True when the owner is using the app right now (sampled, never awaited)."""
    try:
        from services.user_activity import user_is_active

        return bool(user_is_active())
    except Exception:  # noqa: BLE001 — pacing must never break an ingest
        return False


def _yt_default_budget() -> int:
    from services.archive_scheduler import _yt_ingest_budget

    return int(_yt_ingest_budget())


# --- age-gated caption park (terminal) --------------------------------------
#
# An age-gated video is a TERMINAL no-captions verdict for VOD.RIP: using the
# user's signed-in cookies to pass the gate risks their account, so the app
# parks it once and never retries it with those cookies. This is not the
# IP-level bot gate: the refusal text contains the gate's "sign in to confirm"
# marker, so yt_gate.classify_youtube_gate_error claims it and lands in the
# branch that deliberately writes NO per-video marker ("IP state, not a
# verdict about the video"). Correct for a bot wall, fatal here: the same
# video was re-attempted on an endless ~30-minute loop (33 identical
# rate-limit events in 24h, all naming one video).
#
# The park is read from the video row, never from a process-lifetime set: an
# earlier version kept {video_id: reason} in a module dict, so the UI rendered
# the parked state until the app restarted and then silently forgot it (and
# reported age_parked 0 for every DB-recovered job). The marker row is the only
# state; the sentence the UI shows is derived from the stored code below.

def _age_gate_park_code() -> str:
    """WHICH age-gate park this is, as a persisted code.

    The two codes record what the session probe said at park time; neither one
    promises a remedy. The user-facing reason is the same plain skip for both
    (see _age_gate_park_text), and no code re-arms the video. A CODE, not a
    sentence: this value lands in videos.captions_unavailable_kind and the UI
    derives its text from it at read time.
    """
    try:
        from services.youtube_session import youtube_session_configured

        configured = bool(youtube_session_configured())
    except Exception:
        # A failed probe must never claim "you are signed in".
        configured = False
    if not configured:
        return archive_db.CAPTIONS_PARK_AGE_GATE_NO_SESSION
    return archive_db.CAPTIONS_PARK_AGE_GATE_SESSION_REJECTED


def _age_gate_park_text(code: str) -> str:
    """The plain user-facing reason for a persisted age-gate park.

    One reason for both codes: VOD.RIP does not use stored cookies to pass an
    age gate, signed in or not, so there is no sign-in or re-capture remedy to
    describe. Derived from the STORED code, never from a fresh probe, so the
    text matches the row the UI is showing.
    """
    return (
        "Age-restricted video — skipped so your account/cookies are not used. "
        "VOD.RIP does not use stored cookies for age-restricted videos."
    )


def _park_age_gated(video_id: str) -> str:
    """Park one age-gated video: per-video marker + the user-facing reason.

    The marker (captions_unavailable_at) plus its age-gate classification is
    what terminates the retry AND what makes the park durable: the sweep's
    covered/marked probe (_deep_covered_ids) and the scheduler's
    _youtube_covered both pre-skip a fresh marker, so the video is attempted
    once and then left alone — and the UI can still say WHY after a restart,
    because the state it reads is the row, not a process-lifetime set. Returns
    the reason for the caller to surface."""
    code = _age_gate_park_code()
    vid = str(video_id or "")
    try:
        archive_db.mark_captions_unavailable("youtube", vid, kind=code)
    except Exception:
        logger.debug("age-gate park marker failed for %s", vid, exc_info=True)
    logger.info("youtube %s age-gated — parked (cookies not used)", vid)
    return _age_gate_park_text(code)


def _age_parked_map(*, fresh_only: bool = True) -> dict[str, str]:
    """{video_id: park code} straight from the video rows.

    The park is PERSISTED, so this is the same set before and after a restart
    and for a job recovered from the database. fresh_only honours the same
    cooldown the sweep does: a stamp older than the no-captions freshness
    window is not reported as a park, because the ordinary marker is a
    re-attempt candidate. The covered-set probe still holds the age-gate kind
    permanently, so an expired stamp is not re-fetched either."""
    try:
        rows = archive_db.age_gate_parked_videos(
            "youtube",
            fresh_seconds=_deep_marker_fresh_s() if fresh_only else None,
        )
    except Exception:
        logger.debug("age-parked read failed", exc_info=True)
        return {}
    return {r["video_id"]: r["kind"] for r in rows}




def _age_parked_snapshot() -> dict[str, str]:
    """{video_id: reason} for the parked age gates, for the API surface.

    Derived from the persisted marker rows, so it survives a restart: the old
    process-lifetime set made the UI forget the park (and the count) the moment
    the app restarted. Reason text is derived from the stored code."""
    return {
        vid: _age_gate_park_text(code) for vid, code in _age_parked_map().items()
    }


def _paced_caption_fetch(video_id: str, handle: str) -> bool:
    """One paced caption fetch+store for the channel caption ingest.

    Returns True when a transcript (>=1 segment) was stored, False on a
    no-captions verdict or failure (the failure stamps the negative marker
    so it is not re-fetched for a day). Bot-gate classification mirrors the
    deep-search worker: transport errors are stamped; IP-gate errors park
    and are NOT stamped as video verdicts; an age gate is parked terminally
    (see the note above _park_age_gated)."""
    from services import yt_gate
    from services.youtube_diag import is_age_gate_error

    with _deep_pace_lock:
        now = time.monotonic()
        start_at = max(now, _deep_pace["last"] + _DEEP_MIN_GAP_S)
        _deep_pace["last"] = start_at
    while time.monotonic() < start_at:
        time.sleep(0.1)
    try:
        payload = _deep_fetch_transcript(video_id)
    except Exception as exc:
        # Age gate BEFORE the gate classifier: its text contains the bot
        # gate's "sign in to confirm" marker, so the classifier would claim
        # it and this video would be re-attempted forever.
        if is_age_gate_error(exc):
            _park_age_gated(video_id)
            return False
        if yt_gate.classify_youtube_gate_error(exc):
            yt_gate.note_youtube_gate(
                str(exc)[:200], surface="captions", origin="auto",
            )
            return False
        try:
            archive_db.mark_captions_unavailable("youtube", video_id)
        except Exception:
            logger.debug("archive: swallowed in a best-effort path", exc_info=True)
        return False
    segments = _deep_store_transcript(video_id, payload)
    if segments:
        try:
            archive_db.clear_captions_unavailable("youtube", video_id)
        except Exception:
            logger.debug("archive: swallowed in a best-effort path", exc_info=True)
        return True
    try:
        archive_db.mark_captions_unavailable("youtube", video_id)
    except Exception:
        logger.debug("archive: swallowed in a best-effort path", exc_info=True)
    return False


def _start_caption_ingest_channel(handle: str) -> None:
    """Fire-and-forget a channel's caption-ingest pump (channel-add path)."""
    global _caption_pump_active
    if not handle or not str(handle).strip():
        return
    # Bot-gate freeze: skip — the scheduler picks this channel up again once
    # the gate clears (mirror archive_scheduler._ingest_youtube). Starting a
    # pump now would fail every fetch fast behind the wall.
    from services.yt_gate import youtube_gate_active

    if youtube_gate_active():
        return
    # Cross-channel pump cap: skip when _DEEP_CAPTION_PUMP_CAP pumps are
    # already running (the per-channel pump lock still prevents races on the
    # SAME channel; this bounds parallel channels so a burst of channel-adds
    # can't blast the gate). The saved-caption sweep is drained in later
    # passes by the scheduler.
    with _caption_pump_active_lock:
        if _caption_pump_active >= _DEEP_CAPTION_PUMP_CAP:
            return
        _caption_pump_active += 1

    def _pump() -> None:
        try:
            _run_channel_caption_ingest(str(handle).strip())
        finally:
            with _caption_pump_active_lock:
                global _caption_pump_active
                _caption_pump_active = max(0, _caption_pump_active - 1)

    threading.Thread(
        target=_pump,
        daemon=True, name=f"caption-ingest-{_deep_handle_norm(str(handle))[:12]}",
    ).start()


def _deep_set(job: dict, **fields: Any) -> None:
    with _deep_jobs_lock:
        job.update(fields)
        if fields.get("status") not in (None, "running"):
            # Every terminal transition unparks: a paused-then-cancelled
            # (or done/errored) job must never serve stale paused=true.
            ev = job.get("paused")
            if ev is not None:
                ev.clear()


def _run_deep_job(job_id: str, handle: str, query: str) -> None:
    """Sweep thread body: enumerate -> batch pre-skip -> cached matches ->
    paced 2-way caption fetches -> write-through -> match. Per-video errors
    skip+count; only a total enumeration failure errors the job."""
    from services import yt_gate
    from services.youtube_diag import is_age_gate_error

    with _deep_jobs_lock:
        job = _deep_jobs.get(job_id)
    if job is None:
        return
    cancel: threading.Event = job["cancel"]
    results: list[dict] = []
    counters = {"scanned": 0, "no_transcript": 0, "age_parked": 0}
    counters_lock = threading.Lock()
    # Persisted cursor: how far _scanned_ (so a post-restart resume, or a
    # status poll that finds no in-memory job, recovers a truthful position).
    # Throttled to _DEEP_CURSOR_EVERY rows so a long backlog never writes the
    # table on every single video.
    _last_persisted_scanned = 0

    def _bump(scanned: int = 0, missing: int = 0) -> None:
        """Counters are touched by both fetch workers — `+=` on a shared dict
        is not atomic, so the update is serialised."""
        with counters_lock:
            counters["scanned"] += scanned
            counters["no_transcript"] += missing

    def _bump_age_parked() -> None:
        """Videos parked this sweep because YouTube age-gated them. Counted
        separately from no_transcript so the UI can say WHY they have no
        captions (credentials, not "nothing to archive")."""
        with counters_lock:
            counters["age_parked"] += 1

    def _persist() -> None:
        """Best-effort deep_jobs upsert for THIS sweep (id = job_id). Called
        throttled from the scan loops and unconditionally at every terminal
        transition and after enumerate, so a crash/restart loses at most a
        _DEEP_CURSOR_EVERY window of cursor progress (transcripts themselves
        are already persisted via _deep_store_transcript)."""
        try:
            with _deep_jobs_lock:
                _scanned, _no_transcript = counters["scanned"], counters["no_transcript"]
                _age_parked_n = counters["age_parked"]
                _total = job.get("total", 0)
                _trunc = int(bool(job.get("truncated", False)))
                _status = job.get("status", "running")
                _err = job.get("error")
            _deep_jobs_put({
                "id": job_id, "kind": "deep",
                "handle": handle, "handle_norm": _deep_handle_norm(handle),
                "query": query, "status": _status,
                "scanned": _scanned, "total": _total, "cursor": _scanned,
                "truncated": _trunc, "no_transcript": _no_transcript,
                # Persisted next to its sibling per-run counters: the parks
                # themselves are on the video rows, but a per-RUN count is not
                # reconstructible from them (they outlive the run, are shared
                # with other sweeps, and are cleared on release) — so it is
                # stored where no_transcript already lives, not in a
                # process-lifetime set.
                "age_parked": _age_parked_n,
                "error": _err,
            })
        except Exception as exc:
            logger.debug("deep persist failed %s: %s", job_id, exc)

    def _flush() -> None:
        nonlocal _last_persisted_scanned
        with counters_lock, _deep_jobs_lock:
            job["scanned"] = counters["scanned"]
            job["no_transcript"] = counters["no_transcript"]
            job["age_parked"] = counters["age_parked"]
            job["truncated_results"] = _truncated_results
            job["results"] = list(results)
        # Throttle the persisted cursor to _DEEP_CURSOR_EVERY scanned rows;
        # terminal transitions call _persist() directly (unthrottled) right
        # before they flip job status.
        if job["scanned"] - _last_persisted_scanned >= _DEEP_CURSOR_EVERY:
            _last_persisted_scanned = job["scanned"]
            _persist()

    paused: threading.Event = job["paused"]

    def _wait_pause() -> bool:
        """Park while the sweep is paused. Cancel still wins: the loop
        re-checks cancel so a paused sweep stays cancellable."""
        while paused.is_set() and not cancel.is_set():
            time.sleep(0.2)
        return not cancel.is_set()

    def _wait_gate() -> bool:
        """Park while the IP-level bot gate is frozen. False = cancelled."""
        while yt_gate.youtube_gate_active() and not cancel.is_set():
            time.sleep(2.0)
        return not cancel.is_set()

    def _wait_pace() -> bool:
        """Serialise fetch STARTS at >=_DEEP_MIN_GAP_S apart across ALL
        sweeps (2 workers may overlap in flight, but YouTube never sees
        back-to-back starts — even from a second concurrent job)."""
        deadline = 0.0
        with _deep_pace_lock:
            now = time.monotonic()
            start_at = max(now, _deep_pace["last"] + _DEEP_MIN_GAP_S)
            _deep_pace["last"] = start_at
            deadline = start_at
        while time.monotonic() < deadline:
            if cancel.is_set():
                return False
            time.sleep(0.1)
        return not cancel.is_set()

    def _add_result(v: dict, m: dict) -> None:
        hit = {
            "id": str(v.get("id") or ""),
            "title": str(v.get("title") or ""),
            "url": str(v.get("url") or f"https://www.youtube.com/watch?v={v.get('id')}"),
            "date": (str(v.get("created_at") or "")[:10] or None),
            "ts": m["ts"],
            "snippet": m["snippet"],
            "source": m.get("source", "transcript"),
        }
        kind = str(v.get("content_kind") or "").strip()
        if kind:
            # Same vocabulary as the videos.kind rows the unified search
            # ships (vod, not video) — the FE kind chips compose over it.
            hit["video_kind"] = {"video": "vod"}.get(kind, kind)
        if len(results) >= _DEEP_TOTAL_RESULT_CAP:
            _set_truncated_results(True)
            return
        results.append(hit)

    def _add_source_hits(videos_by_id: dict[str, dict], source: tuple[list[dict], bool]) -> None:
        """Chat/title hits carry only video_id; resolve them to the swept
        video dict (fallback: an empty video stub) so _add_result can ship
        a uniform hit shape. `source` is the matcher's (hits, capped) pair;
        a capped source flags the job's results as truncated."""
        hits, capped = source
        if capped:
            _set_truncated_results(True)
        for m in hits:
            if len(results) >= _DEEP_TOTAL_RESULT_CAP:
                _set_truncated_results(True)
                return
            vid = m.get("video_id") or ""
            v = videos_by_id.get(vid) or {"id": vid, "title": None, "url": None, "created_at": None}
            _add_result(v, m)

    _truncated_results = False

    def _set_truncated_results(flag: bool) -> None:
        nonlocal _truncated_results
        if flag:
            _truncated_results = True

    try:
        videos, truncated, enumerated_total = _deep_enumerate(handle)
        if not _wait_pause():
            _deep_set(job, status="cancelled")
            _persist()
            return
        if not videos:
            _deep_set(job, status="error", error="channel enumeration returned no videos")
            _persist()
            return
        with _deep_jobs_lock:
            job["total"] = len(videos)
            job["truncated"] = bool(truncated)
            job["enumerated_total"] = enumerated_total
        _deep_seed_video_rows(handle, videos)
        _persist()  # record total/enumerated_total up front
        ids = [str(v.get("id") or "") for v in videos]
        videos_by_id = {
            str(v.get("id") or ""): v
            for v in videos
            if str(v.get("id") or "")
        }
        covered, marked = _deep_covered_ids(ids)

        # Pass 0 — titles + chat. Run ONCE over the FULL swept id set (not
        # just the uncached tail): a query present only in a title or in a
        # chat message must hit even when the video's transcript is already
        # cached or entirely absent. Both are pure DB reads (no fetch, no
        # transcript) so they bound the query's recall without cost.
        if not cancel.is_set() and _wait_pause():
            _add_source_hits(videos_by_id, _deep_match_titles(query, ids))
            _add_source_hits(videos_by_id, _deep_match_chat(query, ids))
            _flush()

        # Early exit: Pass 0 already hit the per-source result cap. Fetching
        # transcripts for the remaining videos would only add more hits beyond
        # the cap — the UI already shows truncated_results, so stop here.
        if _truncated_results:
            _deep_set(job, status="done")
            _persist()
            return

        # Pass 1 — cached transcripts: match straight from the DB, zero
        # network. Marker-fresh videos are pre-skipped and counted.
        #
        # Restart-resume is handled by transcript persistence + the covered
        # probe below: a prefix the prior run already stored is `covered`
        # here, so pass 1 re-matches its cached segments (cheap DB read, the
        # ephemeral hits are rebuilt fresh) and pass 2 never re-fetches it —
        # only genuinely-uncovered videos hit the network. The persisted
        # `resume_cursor` is what status recovery reports (see
        # archive_search_deep_status).
        to_fetch: list[dict] = []
        for v in videos:
            if cancel.is_set() or not _wait_pause():
                break
            vid = str(v.get("id") or "")
            if not vid:
                continue
            if vid in marked:
                _bump(1, 1)
                continue
            if vid not in covered:
                to_fetch.append(v)
                continue
            segments = [
                (float(r.get("start_sec") or 0.0), str(r.get("text") or ""))
                for r in archive_db.transcript_for("youtube", vid)
            ]
            _bump(1, 0 if segments else 1)
            for m in _deep_match_segments(query, segments):
                _add_result(v, m)
        _flush()

        # Pass 2 — the uncached tail: paced, 2-concurrent caption fetches.
        def _handle_video(v: dict) -> None:
            vid = str(v.get("id") or "")
            if cancel.is_set() or not vid:
                return
            if not _wait_pause():
                return
            if not _wait_gate() or not _wait_pace():
                return
            try:
                payload = _deep_fetch_transcript(vid)
            except Exception as exc:
                # Age gate FIRST, and terminal. Its text contains the bot
                # gate's "sign in to confirm" marker, so classify_youtube_gate_error
                # claims it and the branch below (correctly, for an IP bot wall)
                # writes NO per-video marker — which re-attempted this one video
                # every ~30 min for 24h straight. Retrying an age-gated video
                # never succeeds without cookies, so park it reversibly and do
                # not spend a second attempt or a pace slot on it.
                if is_age_gate_error(exc):
                    _park_age_gated(vid)
                    _bump_age_parked()
                    _bump(1, 1)
                    _flush()
                    return
                if yt_gate.classify_youtube_gate_error(exc):
                    yt_gate.note_youtube_gate(
                        str(exc)[:200], surface="captions", origin="auto",
                    )
                    # The IP is gated — not this video. Do NOT stamp the
                    # marker; park until the freeze lifts, then retry once.
                    # (A genuine bot wall only: the age gate, which IS a
                    # per-video verdict, returned above.)
                    # A paused sweep must not burn a pace slot here either.
                    if _wait_pause() and _wait_gate() and _wait_pace():
                        try:
                            payload = _deep_fetch_transcript(vid)
                        except Exception as exc2:
                            logger.debug("deep fetch retry failed %s: %s", vid, exc2)
                            if yt_gate.classify_youtube_gate_error(exc2):
                                # STILL gated — this is IP state, not a
                                # verdict about the video. Do not poison it
                                # with a 24h marker; leave it for a later
                                # sweep (the freeze is recorded instead).
                                yt_gate.note_youtube_gate(
                                    str(exc2)[:200], surface="captions", origin="auto",
                                )
                                _bump(1, 0)
                                _flush()
                                return
                            _bump(1, 1)
                            archive_db.mark_captions_unavailable("youtube", vid)
                            _flush()
                            return
                    else:
                        return
                else:
                    logger.debug("deep fetch failed %s: %s", vid, exc)
                    # Failed fetches get the same negative marker as
                    # no-captions verdicts — a re-sweep must pre-skip them
                    # (marker expiry re-tests them after a day).
                    _bump(1, 1)
                    archive_db.mark_captions_unavailable("youtube", vid)
                    _flush()
                    return
            segments = _deep_store_transcript(vid, payload)
            _bump(1, 0 if segments else 1)
            _flush()
            if segments:
                archive_db.clear_captions_unavailable("youtube", vid)
            else:
                archive_db.mark_captions_unavailable("youtube", vid)
            for m in _deep_match_segments(query, segments):
                _add_result(v, m)

        with ThreadPoolExecutor(max_workers=_DEEP_FETCH_CONCURRENCY) as pool:
            futures = [pool.submit(_handle_video, v) for v in to_fetch]
            for f in futures:
                try:
                    f.result()
                except Exception as exc:
                    logger.debug("deep worker video failed: %s", exc)
                if cancel.is_set():
                    break
        _flush()
        if cancel.is_set():
            _deep_set(job, status="cancelled")
        else:
            _deep_set(job, status="done")
        _persist()
    except Exception as exc:
        logger.warning("deep search job %s failed: %s", job_id, exc)
        _flush()
        _deep_set(job, status="error", error=str(exc)[:300])
        _persist()


class DeepSearchRequest(BaseModel):
    channel: str
    query: str


def _deep_prune_locked() -> None:
    """Keep at most _DEEP_JOB_CAP jobs — oldest FINISHED first (never evict
    a running sweep)."""
    if len(_deep_jobs) <= _DEEP_JOB_CAP:
        return
    finished = sorted(
        (jid for jid, j in _deep_jobs.items() if j["status"] != "running"),
        key=lambda jid: _deep_jobs[jid]["started_at"],
    )
    for jid in finished[: max(0, len(_deep_jobs) - _DEEP_JOB_CAP)]:
        _deep_jobs.pop(jid, None)


def _deep_handle_norm(handle: str) -> str:
    """Normalization used to key one-channel-per-run dedupe: case- and
    @-insensitive ('@Whindersson' == 'whindersson')."""
    return str(handle or "").strip().lstrip("@").casefold()


def _deep_running_count_locked() -> int:
    return sum(1 for j in _deep_jobs.values() if j["status"] == "running")


def _deep_join_running_locked(norm: str) -> Optional[str]:
    """job_id of a RUNNING in-process sweep for this normalized channel, or
    None when none is live. Caller holds _deep_jobs_lock."""
    for jid, existing in _deep_jobs.items():
        if existing["status"] == "running" and existing.get("handle_norm") == norm:
            return jid
    return None


def _deep_start_db(norm: str, query: str) -> tuple[int, int, int, int]:
    """DB work for a deep-sweep start, run OFF the event loop (to_thread):
    ensure the table, find a stale 'running' row to resume, and finalize
    stale siblings. Returns (resume_cursor, resume_scanned,
    resume_no_transcript, resume_total) — all 0 when nothing to resume.

    Finalize rule: a crashed sweep must not leave a permanently-'running'
    row that a later start would resurrect forever. When resuming from row
    R, siblings (same handle_norm+query, still 'running', id<>R) become
    'interrupted'; when starting WITHOUT a resume row, every still-'running'
    row for that handle+query becomes 'interrupted' (the fresh job writes its
    own row)."""
    _ensure_deep_jobs_table()
    prev = archive_db.query(
        """SELECT id, scanned, total, cursor, no_transcript
           FROM deep_jobs WHERE kind='deep' AND handle_norm=? AND query=?
             AND status='running' ORDER BY updated_at DESC LIMIT 1""",
        (norm, query),
    )
    prev_id = str(prev[0]["id"]) if prev else ""
    if prev_id:
        archive_db.execute(
            """UPDATE deep_jobs SET status='interrupted'
               WHERE kind='deep' AND handle_norm=? AND query=?
                 AND status='running' AND id<>?""",
            (norm, query, prev_id),
        )
    else:
        archive_db.execute(
            """UPDATE deep_jobs SET status='interrupted'
               WHERE kind='deep' AND handle_norm=? AND query=?
                 AND status='running'""",
            (norm, query),
        )
    if not prev:
        return 0, 0, 0, 0
    return (
        int(prev[0]["cursor"] or 0),
        int(prev[0]["scanned"] or 0),
        int(prev[0]["no_transcript"] or 0),
        int(prev[0]["total"] or 0),
    )


def _deep_status_from_db(job_id: str) -> list:
    """Status-endpoint DB fallback (run off the event loop via to_thread):
    ensure the table + read the row. Kept OUT of _deep_jobs_lock so a poll
    never serializes behind a busy DB.

    `kind='deep'` is part of the lookup, not decoration: deep_jobs also holds
    the channel caption-ingest cursors (kind='caption', 16 rows on the live
    archive), whose status='running' is owned by a pump thread this endpoint
    knows nothing about. Without the filter a poll for a caption id would
    report it as a search sweep and _deep_mark_orphaned would flip a live
    cursor to 'interrupted'."""
    _ensure_deep_jobs_table()
    return archive_db.query(
        """SELECT id, status, scanned, total, cursor, truncated,
                  no_transcript, error, age_parked
           FROM deep_jobs WHERE id=? AND kind='deep' LIMIT 1""",
        (job_id,),
    )


def _deep_mark_orphaned(job_id: str) -> None:
    """Flip a persisted 'running' deep row to 'interrupted'.

    A 'running' row with no entry in this process's _deep_jobs has no thread
    behind it: the sweep writes 'running' only from the thread that owns the
    dict entry, and that entry is never removed while the sweep runs
    (_deep_prune_locked never evicts a running job). So the only way to see
    one is a restart/reload that killed the thread — MEASURED 2026-11-09: a
    `--reload` cycle mid-sweep left a row at scanned=489/839 'running' and
    the status endpoint kept reporting `running` with `results: []` forever
    while /cancel answered 404 (it only looked in the in-memory dict). The
    row now reports the truth and becomes clearable/resumable again."""
    try:
        archive_db.execute(
            "UPDATE deep_jobs SET status='interrupted' WHERE id=? AND kind='deep' AND status='running'",
            (job_id,),
        )
    except sqlite3.Error as exc:
        logger.debug("deep orphan flip failed %s: %s", job_id, exc)


@router.post("/api/archive/search/deep")
async def archive_search_deep_start(body: DeepSearchRequest):
    """Start a deep transcript sweep for one channel; returns {job_id}."""
    from deps import settings_mgr  # lazy: keeps routers.archive import-light

    channel = str(body.channel or "").strip()
    query = str(body.query or "").strip()
    if not channel:
        raise HTTPException(status_code=400, detail="channel is required")
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="query needs at least 2 characters")

    handle: Optional[str] = None
    try:
        saved = settings_mgr.get().saved_channels or []
    except Exception:
        saved = []
    target = channel.lower()
    for entry in saved:
        if not isinstance(entry, dict):
            continue
        slugs = [str(entry.get(k) or "").strip() for k in ("kickSlug", "twitchSlug", "youtubeSlug")]
        if any(s.lower() == target for s in slugs if s):
            handle = str(entry.get("youtubeSlug") or "").strip() or None
            break
    if not handle:
        # Not a saved channel (or the FE sent a raw handle) — sweep the
        # string as a YouTube handle/@handle directly.
        handle = channel

    norm = _deep_handle_norm(handle)
    job_id = uuid.uuid4().hex
    # One sweep per channel: a second POST for a handle that already has a
    # RUNNING in-process sweep joins it instead of piling a duplicate
    # download (the sweep matches every cached transcript anyway, so the
    # running job will serve this query too). This in-memory check runs
    # BEFORE the DB resume lookup so an already-running sweep never re-reads
    # (and then finalizes) its own persisted row.
    with _deep_jobs_lock:
        joined = _deep_join_running_locked(norm)
        if joined is not None:
            return {"job_id": joined, "joined": True}
        # Global cap: concurrent sweeps across DIFFERENT channels are
        # still bounded (bot-gate discipline; pace is shared anyway).
        if _deep_running_count_locked() >= _DEEP_RUNNING_CAP:
            raise HTTPException(
                status_code=409,
                detail="deep search capacity reached — cancel a running sweep first",
            )
    # Restart-resume: a prior sweep that died mid-run persisted its cursor
    # (kind='deep', same channel+query, still 'running'). Re-hydrate it so
    # the status poll recovers the position and the fresh sweep skips the
    # already-scanned prefix instead of re-fetching/re-scanning it. The
    # transcripts themselves survive restart already; cursor resume avoids
    # even re-reading their cached segments for the covered prefix. DB work
    # runs OFF the event loop (to_thread) — sync sqlite must never run on
    # the loop (the same rule F5 fixed for the _deep_seed path).
    try:
        resume_cursor, resume_scanned, resume_no_transcript, resume_total = (
            await asyncio.to_thread(_deep_start_db, norm, query)
        )
    except Exception as exc:
        logger.debug("deep resume lookup failed: %s", exc)
        resume_cursor = resume_scanned = resume_no_transcript = resume_total = 0

    job = {
        "status": "running",
        "error": None,
        "scanned": resume_scanned,
        "total": resume_total,
        "no_transcript": resume_no_transcript,
        "age_parked": 0,
        "truncated": False,
        "truncated_results": False,
        "results": [],
        "resume_cursor": resume_cursor,
        "paused": threading.Event(),
        "cancel": threading.Event(),
        "started_at": time.monotonic(),
        "handle_norm": norm,
    }
    with _deep_jobs_lock:
        _deep_jobs[job_id] = job
        _deep_prune_locked()
    threading.Thread(
        target=_run_deep_job, args=(job_id, handle, query), daemon=True,
        name=f"deep-search-{job_id[:8]}",
    ).start()
    return {"job_id": job_id}


@router.get("/api/archive/search/deep/{job_id}")
async def archive_search_deep_status(job_id: str):
    """Progress + results for a deep sweep (FE polls this every ~2s)."""
    with _deep_jobs_lock:
        job = _deep_jobs.get(job_id)
        if job is None:
            job = None  # fall through to the DB recovery below
        else:
            snapshot = {
                "status": job["status"],
                "paused": job["status"] == "running" and job["paused"].is_set(),
                "scanned": job["scanned"],
                "total": job["total"],
                "no_transcript": job["no_transcript"],
                # Videos YouTube age-gated (parked: no captions without a
                # signed-in session) — the why behind some of no_transcript,
                # with the remedy in /api/archive/videos.
                "age_parked": int(job.get("age_parked") or 0),
                "truncated": job["truncated"],
                "truncated_results": bool(job.get("truncated_results")),
                "results": list(job["results"]),
                "error": job["error"],
                "resumed": bool(job.get("resume_cursor")),
            }
    if job is not None:
        return snapshot
    # No in-memory job: the DB fallback (restart/prune recovery). The read
    # runs OFF the event loop via to_thread (sync sqlite must not run on the
    # loop) AND is taken OUT of _deep_jobs_lock so a poll never serializes
    # behind a busy-DB 10s spin — the in-memory lookup above already
    # released the lock before any sqlite work.
    try:
        rows = await asyncio.to_thread(_deep_status_from_db, job_id)
    except Exception:
        rows = []
    if not rows:
        raise HTTPException(status_code=404, detail="unknown deep search job")
    r = rows[0]
    status = str(r["status"])
    if status == "running":
        # No in-memory job for a row this process wrote as 'running' means
        # the owning thread is gone (restart/reload) — see _deep_mark_orphaned.
        await asyncio.to_thread(_deep_mark_orphaned, job_id)
        status = "interrupted"
    # Hit results are ephemeral match output (not independently
    # persisted); a DB-recovered job reports its position + status
    # truthfully with an empty results list — the client re-runs the
    # query (transcripts persist) if it wants the hits again.
    return {
        "status": status,
        "paused": False,
        "scanned": int(r["scanned"] or 0),
        "total": int(r["total"] or 0),
        "no_transcript": int(r["no_transcript"] or 0),
        # Persisted beside no_transcript (see _persist), so a job recovered
        # from the DB reports what the run actually parked. This used to be a
        # hardcoded 0 with a comment claiming the number was unknowable: it is
        # knowable, and the UI showed a live sweep's parked state and then
        # forgot it across the restart.
        "age_parked": int(r["age_parked"] or 0),
        "truncated": bool(int(r["truncated"] or 0)),
        "truncated_results": False,
        "results": [],
        "error": r["error"],
        "resumed": True,
    }


@router.post("/api/archive/search/deep/{job_id}/cancel")
def archive_search_deep_cancel(job_id: str):
    """Ask a running sweep to stop; terminal jobs answer ok too (no-op)."""
    with _deep_jobs_lock:
        job = _deep_jobs.get(job_id)
        if job is not None:
            job["cancel"].set()
            return {"ok": True}
    # Not owned by this process: an orphaned row (restart mid-sweep) still has
    # to be clearable — the UI shows the job, so a 404 here is a lie.
    if not _deep_status_from_db(job_id):
        raise HTTPException(status_code=404, detail="unknown deep search job")
    _deep_mark_orphaned(job_id)
    return {"ok": True}


def _deep_orphan_conflict(job_id: str, action: str) -> None:
    """404 for an id nobody knows, 409 for a row this process does not run."""
    if _deep_status_from_db(job_id):
        raise HTTPException(
            status_code=409,
            detail=f"deep search job is not running in this process — nothing to {action}",
        )
    raise HTTPException(status_code=404, detail="unknown deep search job")


@router.post("/api/archive/search/deep/{job_id}/pause")
def archive_search_deep_pause(job_id: str):
    """Park a running sweep (workers sleep at the per-video boundaries, no
    new REMOTE fetches start — pace/gate reservations are never burned).
    Unknown job → 404; a finished job has nothing to park → 409."""
    with _deep_jobs_lock:
        job = _deep_jobs.get(job_id)
        if job is not None and job["status"] != "running":
            raise HTTPException(
                status_code=409,
                detail=f"deep search job is {job['status']} — nothing to pause",
            )
        if job is not None:
            job["paused"].set()
            return {"ok": True}
    _deep_orphan_conflict(job_id, "pause")


# --- Context join: a raw cut assembled from a search's own moments ----------
#
# Owner order 2026-11-24: when the CONTEXT search finds moments, the app must
# be able to join them into one rough cut, preview it, drop parts, and only
# then download. This endpoint is the PLAN (pure DB work, no media): it turns
# the current search into merged, playable windows on the real VOD row. The
# preview popup plays those windows in order and the download route concatenates
# them.
_CONTEXT_JOIN_DEFAULT_WINDOW_SEC = 150.0
_CONTEXT_JOIN_MAX_WINDOW_SEC = 600.0
_CONTEXT_JOIN_DEFAULT_MAX_SEC = 3600.0
_CONTEXT_JOIN_MAX_SEC = 7200.0
_CONTEXT_JOIN_MAX_SEGMENTS = 60
_CONTEXT_JOIN_MERGE_GAP_SEC = 20.0


class ContextJoinRequest(BaseModel):
    query: str
    platform: Optional[str] = None
    channel: Optional[str] = None
    video_id: Optional[str] = None
    kind: Optional[str] = None
    source: str = "both"
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    lang: Optional[str] = None
    username: Optional[str] = None
    hint: bool = True
    semantic: bool = False
    remote_hit_count: int = 0
    mode: str = "broad"
    window_sec: float = _CONTEXT_JOIN_DEFAULT_WINDOW_SEC
    max_sec: float = _CONTEXT_JOIN_DEFAULT_MAX_SEC
    max_segments: int = 40
    limit: int = 300


def _context_join_url(platform: Optional[str], video_id: str, channel: Optional[str]) -> str:
    """Playable VOD URL for a resolved row, mirroring the UI's builder.

    Synthetic live-capture ids have no platform page; they are dropped by the
    caller (playable=False) before this is reached."""
    p = (platform or "").strip().lower()
    vid = (video_id or "").strip()
    if not vid or re.match(r"^[a-z]+-live-[a-z0-9_]+-\d+$", vid):
        return ""


    if p == "twitch":
        return f"https://www.twitch.tv/videos/{re.sub(r'^v', '', vid)}"
    if p == "youtube":
        return f"https://www.youtube.com/watch?v={vid}"
    slug = (channel or "").strip()
    return f"https://kick.com/{slug}/videos/{vid}" if slug else f"https://kick.com/videos/{vid}"


def _context_event_time(
    started_at: Any, offset_sec: float, platform: Optional[str]
) -> tuple[Optional[float], Optional[str]]:
    """Return event time only from trusted starts; YouTube stores release/detection time."""
    if (platform or "").strip().lower() not in ("twitch", "kick"):
        return None, None
    raw = str(started_at or "").strip()
    if not raw:
        return None, None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        started = datetime.fromisoformat(raw)
        if started.tzinfo is None or started.utcoffset() is None:
            return None, None
        epoch = started.timestamp() + offset_sec
        if not math.isfinite(epoch):
            return None, None
        event_at = datetime.fromtimestamp(epoch, timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
        return epoch, event_at
    except (OverflowError, OSError, TypeError, ValueError):
        return None, None


def _context_join_source_rows(windows: list[dict]) -> dict[tuple[str, str], dict]:
    """One indexed read for the archive rows the resolved windows came from."""
    keys: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for w in windows:
        key = (str(w.get("platform") or "").strip().lower(), str(w.get("video_id") or ""))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}
    try:
        where = " OR ".join("(platform = ? AND video_id = ?)" for _ in keys)
        params = [v for key in keys for v in key]
        rows = archive_db.query(
            "SELECT platform, video_id, channel, started_at, duration_sec, title, "
            "vod_unavailable_at, vod_unavailable_reason FROM videos WHERE " + where,
            params,
        )
        return {
            (str(r["platform"]).strip().lower(), str(r["video_id"])): dict(r)
            for r in rows
        }
    except Exception:
        # A silent miss here is a WALL: the plan keeps the unplayable source and
        # the user sees "subscriber only" with no clue why the mirror did not
        # apply. Warning level because it changes an answer, not a decoration.
        logger.warning("context-join source rows failed", exc_info=True)
        return {}


def _context_join_walled(row: dict) -> bool:
    """Fresh upstream verdict, or an explicit wall on a Twitch/Kick row."""
    stamp = str(row.get("vod_unavailable_at") or "")
    reason = str(row.get("vod_unavailable_reason") or "")
    if not stamp and not reason:
        return False
    from services.vod_availability import FRESH_S

    if stamp:
        try:
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            if time.time() - at < FRESH_S:
                return True
        except (TypeError, ValueError):
            pass
    if str(row.get("platform") or "").strip().lower() not in ("twitch", "kick"):
        return False
    from services.cross_platform import is_access_wall

    return is_access_wall(RuntimeError(reason))


def _retarget_resolved_to_mirrors(windows: list[dict]) -> list[dict]:
    """Move walled / cross-platform windows onto a PROVEN mirror timeline.

    Every segment keeps its source second plus the proven offset; a segment
    that lands outside the mirror is marked unplayable and counted as skipped
    by the caller. Where no offset can be proved the segment stays untouched
    with a note instead of a made-up shift.
    """
    from services import cross_platform as cp

    sources = _context_join_source_rows(windows)
    plans: dict[tuple[str, str], Optional[dict]] = {}
    for key, row in sources.items():
        platform, vid = key
        walled = _context_join_walled(row)
        if not (walled or platform in ("twitch", "kick")):
            continue
        plans[key] = cp.mirror_plan_for_source(
            platform=platform, video_id=vid,
            started_at=row.get("started_at"),
            duration_sec=row.get("duration_sec"),
            channel=row.get("channel"),
            source_url=_context_join_url(platform, vid, row.get("channel")),
            walled=walled,
        )
    evidence: list[dict] = []
    for key, plan in plans.items():
        if plan:
            evidence.append({
                "from": plan.get("mirrored_from") or f"{key[0]}/{key[1]}",
                "to": plan["url"],
                "platform": plan.get("platform") or "",
                "kind": plan.get("kind") or "vod",
                "dvr_start_sec": float(plan.get("dvr_start_sec") or 0.0),
                "offset_sec": plan["offset_sec"],
                "evidence": plan.get("evidence") or "",
            })
    for w in windows:
        key = (str(w.get("platform") or "").strip().lower(), str(w.get("video_id") or ""))
        if key not in plans:
            continue
        plan = plans[key]
        if not plan:
            w["mirror_note"] = (
                "source is unavailable; no mirror with a proved time offset was found"
            )
            continue
        offset = float(plan["offset_sec"])
        start = float(w.get("start_sec") or 0.0) + offset
        end = float(w.get("end_sec") or 0.0) + offset
        duration = float(plan.get("duration_sec") or 0.0)
        is_live = str(plan.get("kind") or "") == "live"
        if start < 0.0 or end <= start or (not is_live and duration > 0 and end > duration):
            # The mirror cannot serve this window: never clamp a window into
            # a different moment just to keep the segment count.
            w["playable"] = False
            continue
        w.update({
            "platform": plan["platform"],
            "video_id": plan["video_id"],
            "channel": plan.get("channel") or w.get("channel"),
            "title": plan.get("title") or w.get("title"),
            "start_sec": start,
            "end_sec": end,
            "kind": plan.get("kind") or "vod",
            "dvr_start_sec": float(plan.get("dvr_start_sec") or 0.0),
        })
        hit = dict(w.get("hit") or {})
        hit.update({
            "platform": plan["platform"],
            "video_id": plan["video_id"],
            "offset_sec": max(0.0, float(hit.get("offset_sec") or 0.0) + offset),
        })
        w["hit"] = hit
    return evidence

def build_context_join_segments(
    hits: list[dict],
    *,
    window_sec: float,
    max_sec: float,
    max_segments: int,
    merge_gap_sec: float = _CONTEXT_JOIN_MERGE_GAP_SEC,
) -> dict:
    """Merge search hits into playable time windows for a rough context cut.

    I/O is the real archive read: `resolve_moment_targets` plus the mirror
    proof (archive row, channel listing, one cached yt-dlp metadata call).
    ``window_sec`` is the full width of ONE window (half before, half after the
    hit). Windows on the same resolved VOD that are closer than
    ``merge_gap_sec`` coalesce, so a burst of chat around one exchange is one
    segment and not forty. The total is capped at ``max_sec``; the last window
    is trimmed instead of dropped when only part of it fits.
    """
    pad = max(1.0, float(window_sec)) / 2.0
    windows: list[dict] = []
    skipped_no_moment = 0
    for h in hits:
        # Title hits have a placeholder offset=0, not a match moment.
        if str(h.get("kind") or "").lower() in ("title", "youtube"):
            skipped_no_moment += 1
            continue
        try:
            t = float(h.get("offset_sec"))
        except (TypeError, ValueError):
            skipped_no_moment += 1
            continue
        vid = str(h.get("video_id") or "")
        if not vid or not math.isfinite(t) or t < 0:
            skipped_no_moment += 1
            continue
        event_epoch, event_at = _context_event_time(
            h.get("date"), t, h.get("platform")
        )
        windows.append({
            "platform": str(h.get("platform") or ""),
            "video_id": vid,
            "channel": h.get("channel") or None,
            "start_sec": max(0.0, t - pad),
            "end_sec": t + pad,
            "hit": dict(h),
            "hits": 1,
            "score": float(h.get("score") or 0.0),
            "text": str(h.get("text") or ""),
            "title": str(h.get("title") or ""),
            "date": h.get("date"),
            "event_at": event_at,
            "_event_epoch": event_epoch,
        })
    if not windows:
        return {"segments": [], "skipped_unplayable": 0, "truncated": False,
                "total_sec": 0.0, "mirrored": [], "chronology": "unknown",
                "skipped_no_moment": skipped_no_moment}

    resolved = archive_db.resolve_moment_targets(windows)
    mirrored = _retarget_resolved_to_mirrors(resolved)
    skipped = 0
    by_video: dict[tuple[str, str], list[dict]] = {}
    for w in resolved:
        if not w.get("playable"):
            skipped += 1
            continue
        url = _context_join_url(w.get("platform"), str(w.get("video_id") or ""),
                                w.get("channel"))
        if not url:
            skipped += 1
            continue
        w["url"] = url
        by_video.setdefault((str(w["platform"]), str(w["video_id"])), []).append(w)

    def _head(row: dict) -> dict:
        head = {
            "platform": row["platform"], "video_id": row["video_id"],
            "channel": row.get("channel"), "title": row.get("title") or "",
            "date": row.get("date"), "url": row["url"],
            "event_at": row.get("event_at"),
            "_event_epoch": row.get("_event_epoch"),
            "start_sec": float(row["start_sec"]), "end_sec": float(row["end_sec"]),
            "hits": 1, "texts": [row["text"]] if row.get("text") else [],
            "score": float(row.get("score") or 0.0),
        }
        if row.get("mirror_note"):
            head["mirror_note"] = row["mirror_note"]
        return head

    merged: list[dict] = []
    for rows in by_video.values():
        rows.sort(key=lambda r: float(r["start_sec"]))
        cur: Optional[dict] = None
        for r in rows:
            if cur is None:
                cur = _head(r)
            elif float(r["start_sec"]) <= cur["end_sec"] + merge_gap_sec:
                cur["end_sec"] = max(cur["end_sec"], float(r["end_sec"]))
                cur["hits"] += 1
                if r.get("text"):
                    cur["texts"].append(str(r["text"]))
                cur["score"] = max(cur["score"], float(r.get("score") or 0.0))
                if cur["_event_epoch"] is None or r.get("_event_epoch") is None:
                    cur["_event_epoch"] = None
                    cur["event_at"] = None
                elif float(r["_event_epoch"]) < float(cur["_event_epoch"]):
                    cur["_event_epoch"] = float(r["_event_epoch"])
                    cur["event_at"] = r.get("event_at")
            else:
                merged.append(cur)
                cur = _head(r)
        if cur is not None:
            merged.append(cur)

    # Sort across VODs only when every segment has a trusted start plus offset.
    chronology = "chronological" if merged and all(
        seg.get("_event_epoch") is not None for seg in merged
    ) else "unknown"
    if chronology == "chronological":
        merged.sort(key=lambda s: (
            float(s["_event_epoch"]), str(s["video_id"]), float(s["start_sec"])
        ))

    budget = max(1.0, float(max_sec))
    kept: list[dict] = []
    used = 0.0
    truncated = False
    for seg in merged:
        if len(kept) >= max(1, int(max_segments)):
            truncated = True
            break
        dur = max(0.1, float(seg["end_sec"]) - float(seg["start_sec"]))
        remaining = budget - used
        if remaining <= 0.5:
            truncated = True
            break
        if dur > remaining:
            seg["end_sec"] = float(seg["start_sec"]) + remaining
            dur = remaining
            truncated = True
        seg["duration_sec"] = round(dur, 2)
        seg["texts"] = list(dict.fromkeys(seg["texts"]))[:4]
        seg["text"] = max(seg["texts"], key=len) if seg["texts"] else ""
        seg.pop("_event_epoch", None)
        kept.append(seg)
        used += dur
        if truncated:
            break

    return {
        "segments": kept,
        "skipped_unplayable": skipped,
        "truncated": truncated,
        "total_sec": round(used, 2),
        "mirrored": mirrored,
        "chronology": chronology,
        "skipped_no_moment": skipped_no_moment,
    }


@router.post("/api/archive/context-join")
async def archive_context_join(req: ContextJoinRequest):
    """Plan a raw context cut from the current search (no media fetched)."""
    _t0 = time.perf_counter()
    q = (req.query or "").strip()
    username = (req.username or "").strip()
    remote_hit_count = min(10_000, max(0, int(req.remote_hit_count)))
    if not q and not username:
        raise HTTPException(status_code=400, detail="query or username is required")
    if q and len(q) < 2:
        raise HTTPException(status_code=400, detail="query needs at least 2 characters")
    if len(q) > 500:
        raise HTTPException(status_code=400, detail="query too long (max 500 characters)")
    mode = (req.mode or "broad").strip().lower()
    if mode not in ("exact", "broad", "semantic"):
        raise HTTPException(status_code=400, detail="mode must be exact, broad or semantic")
    source = (req.source or "both").strip().lower()
    sources = [s for s in source.split(",") if s]
    if not sources or any(s not in ("both", "chat", "transcript", "video") for s in sources):
        raise HTTPException(status_code=400, detail="source must be one of both, chat, transcript, video")
    if "both" in sources:
        source = "both"
    if req.video_id and not req.platform:
        raise HTTPException(status_code=400, detail="platform is required with video_id")
    if req.channel and any(not s.strip() for s in req.channel.split(",")):
        raise HTTPException(status_code=400, detail="channel must be non-empty slugs")
    for label, value in (("date_from", req.date_from), ("date_to", req.date_to)):
        if value and not _is_iso_date(value):
            raise HTTPException(status_code=400, detail=f"{label} must be YYYY-MM-DD")
    if req.kind:
        valid_kinds = set(archive_db.KINDS) | {"video"}
        bad_kinds = [k.strip().lower() for k in req.kind.split(",")
                     if k.strip() and k.strip().lower() not in valid_kinds]
        if bad_kinds:
            raise HTTPException(status_code=400, detail=f"kind must be one of {archive_db.KINDS}")
    lang = (req.lang or "").strip().lower()
    if lang:
        lang = lang.split("-")[0].split("_")[0]
        if lang not in ("pt", "es", "en"):
            raise HTTPException(status_code=400, detail="lang must be one of pt, es, en")
    if username:
        un_tokens = [token.lstrip("@") for token in username.split(",") if token.strip()]
        if any(len(token) > 120 for token in un_tokens):
            raise HTTPException(status_code=400, detail="username too long")
        if not un_tokens:
            username = ""
    if not q and not username:
        raise HTTPException(status_code=400, detail="query or username is required")
    window = min(_CONTEXT_JOIN_MAX_WINDOW_SEC, max(20.0, float(req.window_sec)))
    max_sec = min(_CONTEXT_JOIN_MAX_SEC, max(30.0, float(req.max_sec)))
    max_segments = min(_CONTEXT_JOIN_MAX_SEGMENTS, max(1, int(req.max_segments)))
    limit = min(1000, max(1, int(req.limit)))
    semantic = bool(req.semantic or mode == "semantic")
    if semantic:
        limit = min(limit, 100)
    if req.platform:
        for p in req.platform.split(","):
            if p.strip():
                _require_platform(p)

    def _search(search_mode: str) -> tuple[list[dict], dict]:
        box: dict[str, Any] = {}
        rows = archive_db.search(
            q,
            platform=req.platform or None,
            channel=req.channel or None,
            date_from=req.date_from or None,
            date_to=req.date_to or None,
            kind=req.kind or None,
            video_id=req.video_id or None,
            lang=lang or None,
            username=username or None,
            source=source,
            limit=limit,
            semantic=semantic,
            mode=search_mode,
            _channel_hint_out=[] if req.hint else None,
            _semantic_out=box,
        )
        return rows, box

    mode_used = mode
    hits, sem = await asyncio.wait_for(
        asyncio.to_thread(_search, mode), timeout=_SEARCH_TIMEOUT_S
    )
    if semantic and not sem.get("served"):
        # A fallback or missing verdict is not proof the semantic set was served.
        raise HTTPException(
            status_code=503,
            detail=f"Semantic context search is unavailable: {sem.get('reason') or 'semantic_unavailable'}",
        )
    plan = await asyncio.to_thread(
        build_context_join_segments,
        hits,
        window_sec=window,
        max_sec=max_sec,
        max_segments=max_segments,
    )
    # One success line per plan: requested mode, hit count, window/sec budget
    # and elapsed ms. A degraded answer (0 hits, all unplayable) is compared
    # against this baseline. `q` itself is never logged.
    logger.info(
        "context-join: mode=%s requested=%s hits=%d segments=%d "
        "skipped=%d truncated=%s window=%.0fs budget=%.0fs elapsed_ms=%.1f",
        mode_used, mode, len(hits), len(plan["segments"]),
        plan.get("skipped_unplayable", 0), bool(plan.get("truncated")),
        window, max_sec, (time.perf_counter() - _t0) * 1000.0,
    )
    return {
        "query": q,
        "mode": mode_used,
        "mode_requested": mode,
        "note": None,
        "source": source,
        "hits": len(hits),
        "remote_hits_excluded": remote_hit_count,
        "window_sec": window,
        "max_sec": max_sec,
        **plan,
    }


@router.post("/api/archive/search/deep/{job_id}/resume")
def archive_search_deep_resume(job_id: str):
    """Unpark a paused sweep. Unknown job → 404; a finished job has
    nothing to resume → 409."""
    with _deep_jobs_lock:
        job = _deep_jobs.get(job_id)
        if job is not None and job["status"] != "running":
            raise HTTPException(
                status_code=409,
                detail=f"deep search job is {job['status']} — nothing to resume",
            )
        if job is not None:
            job["paused"].clear()
            return {"ok": True}
    _deep_orphan_conflict(job_id, "resume")
