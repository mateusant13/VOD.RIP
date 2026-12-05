"""
Channel browsing routes — VODs and clips for saved Kick/Twitch channels.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import functools
import logging
import re
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException

# A dedicated, tiny pool for fire-and-forget bookkeeping writes.
#
# NOT the default executor: run_in_executor(None, ...) shares its threads with
# every other offloaded call, and these writes contend for the single sqlite
# write connection (busy_timeout 10 s). Measured 2026-10-13: three of them
# occupied the default pool while /api/channel/videos timed out at 280 s.
_PRIORITY_MARK_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="prio-mark")
# Channel-INDEX writes (one row per listed video) run here, never on the event
# loop and never on a fetch pool. MEASURED 2026-11-20 on a scratch DB: 300
# per-row upserts = 175 ms, so a 3-platform page blocked the loop for ~526 ms;
# several pages at once is the owner's "acabei de testar varias coisas ao mesmo
# tempo. muitas travaram". The bulk writer is 16x cheaper (11 ms for 300), and
# a 2-worker pool keeps index writes from queueing behind 25 s yt-dlp extracts.
_INDEX_WRITE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="idx-write")
# Strong refs: a Future with no reference may be collected mid-flight.
_PRIORITY_MARK_PENDING: set = set()
# Same reason, for clip fetches that outlive the answer they no longer gate
# (see CHANNEL_RESPONSE_BUDGET_SEC in deps.py). A platform still crawling past the
# budget keeps running in its worker; the task wrapping it must not be GC'd.
_CLIP_BUDGET_PENDING: set = set()

from deps import (
    CHANNEL_CLIP_LIMIT,
    CHANNEL_CLIP_MAX_DURATION_SEC,
    CHANNEL_DAYS_DEFAULT,
    CHANNEL_DELTA_LIMIT,
    CHANNEL_EXECUTOR,
    CHANNEL_LIMIT_MAX,
    CHANNEL_VOD_FETCH_TIMEOUT_SEC,
    CLIP_FETCH_TIMEOUT_SEC,
    CHANNEL_RESPONSE_BUDGET_SEC,
    KICK_CHANNEL_FRESH_SEC,
    TWITCH_CHANNEL_FRESH_SEC,
    YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC,
    YOUTUBE_CHANNEL_FRESH_SEC,
    USER_CHANNEL_EXECUTOR,
    CLIP_EXECUTOR,
)
from models.schemas import ChannelOutcomeReleaseRequest
from services import youtube_service
from services import ytdlp_outcomes
from services.preview.warm_refresher import note_channel_view
from services import archive_db
from services.archive_db import (
    channel_outcome_snapshot,
    channel_snapshot_age_sec,
    list_videos,
    mark_channel_priority,
    query,
    touch_channel_snapshot,
    upsert_channel_videos_bulk,
)
from services.channel_cache import (
    get_cached, get_recent, invalidate, make_channel_cache_key, set_cached,
)
from services.kick_api_service import (
    KICK_VIDEOS_CEILING,
    get_channel_language_sync as kick_get_channel_language_sync,
    list_channel_clips_sync as kick_list_channel_clips_sync,
    list_channel_videos_sync as kick_list_channel_videos_sync,
)
from services.twitch_gql_service import (
    TWITCH_CLIPS_CEILING,
    TWITCH_VIDEOS_CEILING,
    list_channel_clips_sync as twitch_list_channel_clips_sync,
    list_channel_videos_sync as twitch_list_channel_videos_sync,
)
from services.youtube_service import (
    YOUTUBE_PLAYLIST_CEILING,
    list_channel_videos_sync as youtube_list_channel_videos_sync,
    merge_youtube_playlists as _merge_youtube_playlists,
)
from services.youtube_innertube import innertube_channel_language
from services.channel_language import aggregate_channel_language, persist_platform_clue
from utils import (
    filter_clip_entries,
    filter_clips_by_age_window,
    filter_videos_recent_or_all_by_platform,
    format_platform_error,
    looks_like_clip_entry,
    normalize_err,
    user_visible_platform_error,
    parse_video_date,
    parse_wanted_platforms,
    resolve_channel_slug,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["channels"])

# Per-platform deep-fetch ceilings (max items a show-more page may ask for).
# At the ceiling has_more goes false instead of looping forever:
#   - Twitch GQL videos connection: cursor pages of 100 — bound at 1000.
#   - Twitch GQL clips connection: documented ~1100-node cap — bound at 1000.
#   - Kick v2 API: single-shot list (no cursor). The service depth-truncates
#     one API response, so deeper pages re-ask with a deeper depth; bound at
#     500 — the full list is whatever the API returns.
#   - YouTube flat playlist: yt-dlp pageToken paging, ~50 entries/page —
#     bound the flat extract at 1000 entries (bot-wall / request ceiling).
_PLATFORM_CEILINGS = {
    "Kick": KICK_VIDEOS_CEILING,
    "Twitch": TWITCH_VIDEOS_CEILING,
    "YouTube": YOUTUBE_PLAYLIST_CEILING,
}

# Dedupe guard for background delta refreshes: one in-flight refresh per
# (channel, platforms) key, so concurrent opens never double-fire the
# expensive YouTube extract.
_bg_refresh_lock = threading.Lock()


def _is_synthetic_video_id(video_id: str) -> bool:
    """Watchdog chat-capture rows fall back to a synthetic id
    (<platform>-live-<slug>-<epoch-ms>) when no real videoId could be
    extracted (backend/services/archive_watchdog.py `_start_capture`) — there
    is NO video for that id, so channel lists must never surface it (WS-5).
    SQL equivalent of the exclusion:
        video_id NOT LIKE 'twitch-live-%' AND video_id NOT LIKE 'kick-live-%'
        AND video_id NOT LIKE 'youtube-live-%'"""
    return video_id.startswith(("twitch-live-", "kick-live-", "youtube-live-"))


def _is_index_only_video_id(video_id: str) -> bool:
    """Rows that exist in the index but have NO video behind them.

    `mention-<channel>` is the archive's MENTIONS index (title "Mentions in
    #<channel>", `canonical_key NULL`), written by an older build. MEASURED
    2026-11-11: 13 such rows in the live archive, and `/api/channel/videos`
    turned them into `https://www.twitch.tv/videos/mention-<slug>` payload items
    that reached the grid and the client's `vodVideos` - a dead row a human can
    click, on channels whose platform list answered nothing.
    """
    return video_id.startswith("mention-")


def _youtube_archive_stream_rows(channel: str, youtube_ref: str) -> List[dict]:
    """YouTube broadcast archives already in the disk index, as payload items.

    Why it exists: the `content=streams` branch used to answer ONLY from a live
    crawl, and that crawl is slow and bot-gated — MEASURED 2026-11-25 on the
    owner's channel (`cellbitlives`): 22.8 s cold while the index read answers in
    milliseconds, so the YouTube-only "VODs" tab showed an empty grid for every
    one of those seconds and the owner read it as *"zero vods"*. The vods branch
    never blocks on a cold YouTube crawl for exactly this reason; this is the
    streams branch's copy of that rule.

    Rows carry the same shape as the vods branch's `_row_to_payload_item` so the
    UI's cache never sees two conventions for one row."""
    out: List[dict] = []
    seen: set[str] = set()
    for key in dict.fromkeys([channel, youtube_ref]):
        if not key:
            continue
        try:
            rows = list_videos(platform="youtube", channel=key)
        except Exception:  # noqa: BLE001 — an index read must never fail the route
            logger.debug("youtube index read failed for %s", key, exc_info=True)
            continue
        for r in rows:
            vid = str(r.get("video_id") or "")
            if not vid or vid in seen:
                continue
            if _is_synthetic_video_id(vid) or _is_index_only_video_id(vid):
                continue
            if str(r.get("kind") or "").lower() != "stream":
                continue
            seen.add(vid)
            out.append({
                "id": vid,
                "platform": "YouTube",
                "title": r.get("original_title") or r.get("title") or "Untitled",
                "original_title": r.get("original_title"),
                "original_language": r.get("original_language"),
                "duration": r.get("duration_sec"),
                "duration_string": r.get("duration_string"),
                "created_at": r.get("started_at"),
                "views": r.get("views"),
                "thumbnail_url": r.get("thumbnail_url"),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "channel": r.get("channel") or channel,
                "content_kind": "stream",
                "broadcast_type": r.get("broadcast_type"),
                "language": None,
            })
    out.sort(key=lambda v: str(v.get("created_at") or ""), reverse=True)
    return out


def merge_youtube_playlists(vods: List[dict], streams: List[dict]) -> List[dict]:
    """Merge /videos and /streams tab fetches for one channel.

    Lives in `services/youtube_service.py` (one implementation); re-exported
    here because this module is where the route and its tests look for it.
    """
    return _merge_youtube_playlists(vods, streams)
_bg_refresh_inflight: set[str] = set()


_EMPTY_PAYLOAD_TTL_SEC = 30.0

# How long a FORCED refresh may hold the paint when the index can already
# serve the grid. MEASURED 2026-11-27: a force=1 read of a channel whose
# YouTube source was slow waited the source's full 10 s wall before painting
# anything, because `force` meant "fetch synchronously, however long". The
# grid is already in the index, so the refresh may only borrow the paint
# budget; a slower source keeps running and the answer says `refreshing: true`.
# 1.2 s sits inside the 2 s first-paint ceiling the channel view is held to.
_FORCE_PAINT_BUDGET_SEC = 1.2

# A recently expired channel payload is still better than an empty grid while
# a slow platform crawls. Serve it once with `refreshing: true`, then rebuild.
_STALE_CACHE_MAX_AGE_SEC = 600.0


def _cache_channel_payload(key: str, payload: dict) -> dict:
    """Cache a channel answer, never an unfinished one.

    An empty payload is only cacheable when it IS the answer. It is not when
    a platform error explains the gap (the source may recover on the retry)
    or when `refreshing` is set — a cold index answers empty while the
    background crawl that fills it is still running.

    `refreshing` is checked BEFORE the row count on purpose. MEASURED
    2026-11-25: a cold 3-platform read answered 3 rows (Kick + Twitch, YouTube
    skipped for the background crawl) with `refreshing: True`, and this helper
    stripped the flag and cached those 3 rows for the full TTL — so the forced
    re-read answered the SAME 3 rows in milliseconds with no crawl at all, and
    the YouTube rows never arrived. An unfinished answer is not cacheable at any
    row count; the follow-up poll is what fills it.

    A clean empty answer (an empty channel, an `archives` filter with no
    archive rows) is real, so it caches — but for seconds, not the full
    300 s: an empty list is the one answer where being wrong is invisible
    to the caller, and a slow source needs 20 s+ to be re-asked.

    MEASURED 2026-11-15 on `JBSniperPRIME` (YouTube): the cold browse cached
    its `videos: []` + `refreshing: True` payload with the flag stripped, and
    for the next 300 s the exact key `limit=12&days=14` answered 0 rows in
    10 ms while `limit=11` answered 12, `limit=13` answered 12 (their own
    entries) and `force=1` proved the source answers 12 rows in 22.5 s.
    """
    errs = payload.get("per_platform_errors") or {}
    rows = payload.get("videos") or payload.get("clips") or []
    if payload.get("refreshing"):
        # Unfinished at ANY row count (see the measurement above).
        return payload
    if not rows:
        if errs:
            return payload
        # The refreshing flag is request-scoped: a hit must not keep
        # scheduling follow-up refreshes.
        set_cached(key, {**payload, "refreshing": False}, ttl=_EMPTY_PAYLOAD_TTL_SEC)
        return payload
    set_cached(key, payload)
    return payload


# Max chat backfills kicked per channel VOD-list ingest. A small burst: the
# lazy search/preview kicks cover the long tail; this only front-loads the
# freshest chat-less VODs so they are indexed "at ingest".
_INGEST_KICK_BURST = 4


def _kick_ingest_chat_backfills(
    items: list,
    channel: str,
    *,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> int:
    """Ingest-time Twitch chat backfill: kick _kick_backfill for a small
    burst of freshly-persisted chat-less VODs so chat is indexed at ingest
    instead of on the first search/preview (which pays the lazy delay).

    Selects the newest _INGEST_KICK_BURST numeric-id Twitch items that have
    no chat rows yet, then delegates each to routers.archive._kick_backfill
    (its inflight + per-video cooldown gates decide what actually starts;
    the shared search-kick throttle _AUTO_KICK_MIN_GAP_S is intentionally
    NOT touched, so ingest kicks never consume the search budget). ``loop``
    is the request loop that owns the backfill coroutine when this helper is
    running on _INDEX_WRITE_POOL; the DB filtering stays on that worker.
    Never raises: a failure here must not break the channel fetch. Returns
    how many kicks were queued."""
    try:
        from routers.archive import _kick_backfill  # lazy: avoid import cycle

        def _ts(v: dict) -> float:
            dt = parse_video_date(v.get("created_at"))
            return dt.timestamp() if dt else 0.0

        # Item platform key is the UI label ('Twitch'); the numeric-id gate
        # is the same one kick_preview_backfill uses (watchdog synthetic ids
        # like 'twitch-live-<slug>-<ts>' have no real video behind them).
        candidates = [
            v for v in items
            if (str(v.get("platform") or "").lower() == "twitch")
            and re.fullmatch(r"[0-9]+", str(v.get("id") or ""))
        ]
        candidates.sort(key=_ts, reverse=True)
        queued = 0
        for v in candidates[:_INGEST_KICK_BURST]:
            vid = str(v.get("id") or "")
            if query(
                "SELECT 1 FROM messages WHERE platform='twitch' AND video_id=? LIMIT 1",
                (vid,),
            ):
                continue  # chat already indexed
            if _kick_backfill(vid, channel, loop=loop) == "queued":
                queued += 1
        return queued
    except Exception:
        logger.debug("ingest chat backfill kick failed", exc_info=True)
        return 0


async def _gather_channel_clips(
    *,
    wanted: List[str],
    kick_slug: str,
    twitch_login: str,
    youtube_slug: str = "",
    limit: int,
    days: int = CHANNEL_DAYS_DEFAULT,
    min_days: int = 0,
    sort: str = "date",
    page: int = 1,
) -> tuple[List[dict], Dict[str, str], int, bool]:
    """Fetch clips per platform using platform-specific logins.

    Page-aware: `limit` is the page size; `page` selects the slice
    [offset, offset+limit) of the merged, window-filtered, sorted list. The
    per-platform fetches are asked for the full requested depth (need) so a
    show-more page never comes back short, and has_more reports whether the
    platform crawls were saturated (deeper pages may exist)."""
    per_platform_errors: Dict[str, str] = {}
    all_clips: List[dict] = []
    has_more_flags: Dict[str, bool] = {}
    loop = asyncio.get_running_loop()
    kick_slug = (kick_slug or "").strip().lower()
    twitch_login = (twitch_login or "").strip().lower()
    youtube_ref = youtube_service.canonical_channel_handle(youtube_slug or "")
    page = max(1, int(page))
    offset = (page - 1) * limit
    need = offset + limit

    async def _fetch_youtube_shorts() -> None:
        if not youtube_ref:
            return
        try:
            from functools import partial
            fetched = await asyncio.wait_for(
                loop.run_in_executor(
                    CLIP_EXECUTOR,
                    partial(
                        youtube_list_channel_videos_sync,
                        youtube_ref,
                        need,
                        playlist="shorts",
                        enrich=True,
                        return_has_more=True,
                    ),
                ),
                timeout=YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC,
            )
            if isinstance(fetched, tuple):
                vids, has_more = fetched
                has_more_flags["YouTube"] = bool(has_more)
            else:
                vids = fetched
        except asyncio.TimeoutError:
            per_platform_errors["YouTube"] = "Shorts fetch timed out — try again"
            return
        except Exception as e:
            per_platform_errors["YouTube"] = format_platform_error(e)
            return
        all_clips.extend(vids)

    async def _fetch_twitch() -> None:
        if not twitch_login:
            per_platform_errors["Twitch"] = "Twitch login is required"
            return
        # Map days (window's OLDER edge) → smallest Twitch GQL window that
        # covers it. 0 (All) and >30d must use ALL_TIME — Twitch GQL has no
        # wider window.
        if days <= 0 or days > 30:
            gte = "ALL_TIME"
        elif days <= 1:
            gte = "LAST_DAY"
        elif days <= 7:
            gte = "LAST_WEEK"
        else:
            gte = "LAST_MONTH"
        try:
            vids = await asyncio.wait_for(
                loop.run_in_executor(
                    CLIP_EXECUTOR,
                    functools.partial(
                        twitch_list_channel_clips_sync,
                        twitch_login,
                        need,
                        range_label=gte,
                        sort=sort,
                        older_than_days=days,
                        newer_than_days=min_days,
                        source="user",
                    ),
                ),
                timeout=CLIP_FETCH_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            per_platform_errors["Twitch"] = "Clip fetch timed out — try again"
            return
        except Exception as e:
        # best-effort — return
            per_platform_errors["Twitch"] = format_platform_error(e)
            return
        # Saturation only counts for the non-era crawl (days<=0): it stops at
        # exactly `need` clips or hasNextPage=false, so len>=need means more
        # exist. Era crawls stop early past the window's older edge, where
        # len includes out-of-window clips — the slice-vs-total rule below
        # is the honest signal there.
        if days <= 0 and len(vids) >= need:
            has_more_flags["Twitch"] = True
        for v in vids:
            all_clips.append({
                "id": v["id"],
                "platform": "Twitch",
                "title": v.get("title") or "Untitled",
                "duration": v.get("duration"),
                "duration_string": v.get("duration_string"),
                "created_at": v.get("created_at"),
                "views": v.get("views"),
                "thumbnail_url": v.get("thumbnail_url"),
                "url": v.get("url") or f"https://clips.twitch.tv/{v['id']}",
                "channel": twitch_login,
                "content_kind": "clip",
            })

    async def _fetch_kick() -> None:
        if not kick_slug:
            per_platform_errors["Kick"] = "Kick slug is required"
            return
        try:
            vids = await asyncio.wait_for(
                loop.run_in_executor(
                    CLIP_EXECUTOR,
                    functools.partial(
                        kick_list_channel_clips_sync,
                        f"https://kick.com/{kick_slug}/clips",
                        need,
                        sort=sort,
                        origin="user",
                    ),
                ),
                timeout=CLIP_FETCH_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            per_platform_errors["Kick"] = "Clip fetch timed out — try again"
            return
        except Exception as e:
        # best-effort — return
            per_platform_errors["Kick"] = format_platform_error(e)
            return
        # Kick's clips API is single-shot (no cursor): the service returns
        # the newest `need` clips, so len==need means the list continues past
        # the fetched depth (a deeper page re-asks deeper), and len<need
        # means the API list is exhausted (has_more goes False).
        if len(vids) >= need:
            has_more_flags["Kick"] = True
        for v in vids:
            all_clips.append({
                "id": v["id"],
                "platform": "Kick",
                "title": v.get("title") or "Untitled",
                "duration": v.get("duration"),
                "duration_string": v.get("duration_string"),
                "created_at": v.get("created_at"),
                "views": v.get("views"),
                "thumbnail_url": v.get("thumbnail"),
                "url": v.get("url") or f"https://kick.com/{kick_slug}/clips/{v['id']}",
                "channel": kick_slug,
                "content_kind": "clip",
            })

    tasks: Dict[str, asyncio.Task] = {}
    if "Kick" in wanted:
        tasks["Kick"] = asyncio.create_task(_fetch_kick())
    if "Twitch" in wanted:
        tasks["Twitch"] = asyncio.create_task(_fetch_twitch())
    if "YouTube" in wanted:
        tasks["YouTube"] = asyncio.create_task(_fetch_youtube_shorts())
    if tasks:
        # BOUNDED ANSWER, not a bounded crawl — see CHANNEL_RESPONSE_BUDGET_SEC
        # (deps.py). The three platform tasks run concurrently but this route
        # used to wait for ALL of them, so the slowest platform set the answer
        # time and one starving platform withheld results the others already
        # had: measured 2026-11-20, `summit1g` answered in 30 031 ms with 25
        # clips while Kick and Twitch had been ready for ~25 s.
        #
        # So wait only the budget, merge whatever answered, and name the
        # platforms still running as timed out. They are NOT cancelled: an
        # executor future cannot be, so the crawl finishes in its worker either
        # way and cancelling the wrapper would only lose the result. The refs
        # are kept for the reason `_PRIORITY_MARK_PENDING` keeps them — asyncio
        # holds only weak refs, and an orphaned task can be collected mid-flight.
        done, not_done = await asyncio.wait(
            tasks.values(), timeout=CHANNEL_RESPONSE_BUDGET_SEC
        )
        for label, task in tasks.items():
            if task in not_done:
                per_platform_errors.setdefault(label, "Clip fetch timed out — try again")
                _CLIP_BUDGET_PENDING.add(task)
                task.add_done_callback(_CLIP_BUDGET_PENDING.discard)
                continue
            # `asyncio.wait` never raises the task's exception the way
            # `gather(return_exceptions=True)` did; retrieve it or asyncio
            # reports "exception was never retrieved" at GC.
            exc = task.exception()
            if exc is not None:
                logger.debug("clip fetch task failed for %s: %s", label, exc)
                per_platform_errors.setdefault(label, format_platform_error(exc))
    all_clips = filter_clip_entries(all_clips)
    # Era window (e.g. 1mo = 14–30 days old) — no "show all when empty"
    # fallback: an explicit era that comes back empty is the honest answer.
    all_clips = filter_clips_by_age_window(all_clips, min_days, days)
    effective_days = days
    # Final merge sort: date-desc for Newest, views-desc for Most Views —
    # the per-platform views sort was previously flattened to date order here.
    if sort == "views":
        all_clips.sort(key=lambda v: int(v.get("views") or 0), reverse=True)
    else:
        all_clips.sort(key=lambda v: v.get("created_at") or "", reverse=True)
    # Serve the requested page slice; has_more = the window holds more rows
    # past the page end, or a platform crawl saturated (deeper pages exist).
    servable = len(all_clips)
    page_slice = all_clips[offset:offset + limit]
    has_more = servable > offset + len(page_slice) or any(has_more_flags.values())
    for k, v in list(per_platform_errors.items()):
        per_platform_errors[k] = user_visible_platform_error(normalize_err(v))
        if not per_platform_errors[k]:
            del per_platform_errors[k]
    return page_slice, per_platform_errors, days, has_more


@router.get("/api/channel/videos")
async def channel_videos(
    url: str,
    limit: int = CHANNEL_LIMIT_MAX,
    page: int = 1,
    days: int = CHANNEL_DAYS_DEFAULT,
    min_days: int = 0,
    sort: str = "date",
    platforms: str = "Kick,Twitch,YouTube",
    content: str = "vods",
    kick_slug: Optional[str] = None,
    twitch_login: Optional[str] = None,
    youtube_slug: Optional[str] = None,
    force: str = "0",
):
    """Fetch archive VODs for a channel.

    `limit` is the page size, `page` (1-based) selects the slice
    [offset, offset+limit) of the merged list; the response carries
    has_more + page so the frontend can keep requesting deeper pages until
    the platform ceiling (see _PLATFORM_CEILINGS)."""
    raw = unquote(url).strip()
    try:
        default_slug = resolve_channel_slug(raw) if raw else ""
        kick_ch = (kick_slug or default_slug).strip().lower()
        twitch_ch = (twitch_login or default_slug).strip().lower()
        youtube_ch = (youtube_slug or default_slug).strip()
        # One canonical ref for URL, cache and index: '@cellbitlives' and
        # '@CellbitLives' are the same channel, so both spellings must reuse
        # the same payload instead of fetching and caching it twice.
        youtube_ref = youtube_service.canonical_channel_handle(youtube_ch)
        channel = kick_ch or twitch_ch or youtube_ch
        wanted = parse_wanted_platforms(platforms)
        content_norm = (content or "").strip().lower()
        # `archives` is the Twitch name for a recorded broadcast, and it used to
        # be SILENTLY ignored: the route only branched on `clips` and `streams`,
        # so `content=archives` fell through to the generic `vods` branch and got
        # the raw mixed list. Measured 2026-11-12: `naguura`'s newest 300 rows are
        # 117 ARCHIVE + 180 HIGHLIGHT + 3 UPLOAD, so a client asking honestly for
        # archives received 60% highlights with nothing on the row saying which
        # was which. One spelling is the contract (`archives` is accepted because
        # a caller named it); anything else unknown still means `vods`, which is
        # the mixed list the panel shows.
        if content_norm in ("archives", "archive"):
            content_norm = "archives"
        elif content_norm not in ("vods", "streams", "clips"):
            content_norm = "vods"
        _twitch_broadcast_types = ["ARCHIVE"] if content_norm == "archives" else None
        force_refresh = force == "1"
        limit_norm = max(1, min(int(limit), CHANNEL_CLIP_LIMIT if content_norm == "clips" else CHANNEL_LIMIT_MAX))
        page_norm = max(1, int(page))
        offset = (page_norm - 1) * limit_norm
        need = offset + limit_norm
        days_norm = max(0, min(int(days), 365))
        min_days_norm = max(0, min(int(min_days), days_norm)) if days_norm > 0 else 0
        cache_key = make_channel_cache_key(
            "videos", content_norm, kick_ch, twitch_ch, platforms, limit_norm, page_norm, days_norm, sort,
            ",".join(sorted(wanted)), youtube_ref, min_days_norm,
        )
        # get_recent runs FIRST: get_cached purges expired entries, which would
        # throw away the very payload a slow source must not make us wait for.
        cached = get_recent(cache_key, _STALE_CACHE_MAX_AGE_SEC)
        if cached is not None:
            fresh = get_cached(cache_key)
            if fresh is not None:
                cached = fresh
            else:
                # Recently expired: paint it now, re-fetch on the next poll.
                invalidate(cache_key)
                cached = {**cached, "refreshing": True}
        if cached is not None:
            if force_refresh:
                # Stale-while-revalidate: the list is already on screen, so a
                # forced read must never wait for a slow platform. Invalidate
                # and flag `refreshing` so the next poll (700 ms) re-fetches.
                invalidate(cache_key)
                return {**cached, "refreshing": True}
            return cached
        # Gap 3a: user-opened channel page — top-priority the resolved slugs so
        # the archive scheduler processes this channel ahead of the backlog.
        # Runs AFTER the cache-hit return (a warm panel open is not a fetch
        # signal and must not pay 3 DB writes under the archive lock) and only
        # for the platforms actually requested. The dashboard's passive
        # /api/channels/*/live badge poll never lands here.
        for _p, _slug in (
            ("kick", kick_ch if "Kick" in wanted else ""),
            ("twitch", twitch_ch if "Twitch" in wanted else ""),
            ("youtube", youtube_ch if "YouTube" in wanted else ""),
        ):
            if (_slug or "").strip():
                try:
                    # OFF THE EVENT LOOP. mark_channel_priority is blocking sqlite on
                    # the shared write connection, and this route is `async def`.
                    # Measured 2026-10-13 with py-spy during a channel load:
                    #
                    #   Thread MainThread (idle):
                    #       execute (services/archive_db.py:1742)
                    #       mark_channel_priority (services/archive_db.py:1924)
                    #       channel_videos (routers/channels.py:441)
                    #
                    # settings.py:70 was already fixed for this exact function and
                    # backend/tests/test_settings_no_loop_block.py pins it there;
                    # this call site was missed, which is why the whole API stalled
                    # for ~48s on every channel open.
                    # FIRE AND FORGET, on a pool of its own.
                    #
                    # Measured 2026-10-13 with py-spy while /api/channel/videos took
                    # >280 s and the MainThread was IDLE in asyncio _poll (so the loop
                    # was fine). EVERY default-executor thread was parked on:
                    #
                    #   execute (services/archive_db.py:1742)
                    #   mark_channel_priority (services/archive_db.py:1924)
                    #
                    # - all competing for the ONE shared sqlite write connection, each
                    # able to wait the full 10 s busy_timeout. Offloading with
                    # run_in_executor(None, ...) moved the wait off the event loop and
                    # onto the DEFAULT pool, which then stalled every other caller
                    # behind it. This is bookkeeping: marking a channel the user is
                    # looking at must not gate the response that shows it.
                    _mark = asyncio.get_running_loop().run_in_executor(
                        _PRIORITY_MARK_POOL, mark_channel_priority, _p, _slug
                    )
                    _PRIORITY_MARK_PENDING.add(_mark)
                    _mark.add_done_callback(_PRIORITY_MARK_PENDING.discard)
                except Exception:  # noqa: BLE001 — marking must never fail the fetch
                    logger.debug("channel priority mark skipped for %s/%s", _p, _slug, exc_info=True)
        if not wanted:
            is_clips = content_norm == "clips"
            payload = {
                "videos": [] if not is_clips else None,
                "clips": [] if is_clips else None,
                "channel": channel,
                "platforms": [],
                "content": "clips" if is_clips else "vods",
                "days": days,
                "per_platform_errors": {},
                "has_more": False,
                "page": page_norm,
            }
            _cache_channel_payload(cache_key, payload)
            return payload
        if content_norm == "clips":
            page_clips, per_platform_errors, days_eff, clips_more = await _gather_channel_clips(
                wanted=wanted,
                kick_slug=kick_ch,
                twitch_login=twitch_ch,
                youtube_slug=youtube_ref,
                limit=limit_norm,
                days=days_norm,
                min_days=min_days_norm,
                sort=sort,
                page=page_norm,
            )
            payload = {
                "clips": page_clips,
                "videos": page_clips,
                "channel": channel,
                "platforms": wanted,
                "content": "clips",
                "days": days_eff,
                "per_platform_errors": per_platform_errors,
                "has_more": clips_more,
                "page": page_norm,
            }
            _cache_channel_payload(cache_key, payload)
            return payload
        if content_norm == "streams":
            per_platform_errors: Dict[str, str] = {}
            all_videos: List[dict] = []
            sat_streams = False
            loop = asyncio.get_running_loop()
            if "YouTube" in wanted and youtube_ref:
                # INDEX FIRST, CRAWL SECOND. The live crawl measured 22.8 s cold
                # on the owner's channel while the disk index answers in
                # milliseconds; blocking on it is what showed "ZERO vods".
                all_videos.extend(_youtube_archive_stream_rows(channel, youtube_ref))
                known = {str(v.get("id") or "") for v in all_videos}
                # A non-empty index IS the answer: an explicit refresh (`force=1`)
                # still pays the crawl, a plain open does not — the same trade the
                # vods branch makes when it serves a stale snapshot.
                if not all_videos or force_refresh:
                    try:
                        from functools import partial

                        fetched = await asyncio.wait_for(
                            loop.run_in_executor(
                                USER_CHANNEL_EXECUTOR,
                                partial(
                                    youtube_list_channel_videos_sync,
                                    youtube_ref,
                                    need,
                                    playlist="streams",
                                    enrich=True,
                                    return_has_more=True,
                                ),
                            ),
                            timeout=YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC,
                        )
                        if isinstance(fetched, tuple):
                            fresh_rows, sat_streams = fetched[0], bool(fetched[1])
                        else:
                            fresh_rows, sat_streams = fetched, False
                        known |= {str(v.get("id") or "") for v in all_videos}
                        all_videos.extend(
                            v for v in fresh_rows
                            if str(v.get("id") or "") not in known
                        )
                    except asyncio.TimeoutError:
                        if not all_videos:
                            per_platform_errors["YouTube"] = "Stream VOD fetch timed out — try again"
                    except Exception as e:  # noqa: BLE001 — surfaced to the caller
                        if not all_videos:
                            per_platform_errors["YouTube"] = format_platform_error(e)
            elif "YouTube" in wanted:
                per_platform_errors["YouTube"] = "YouTube channel is required"
            for k, v in list(per_platform_errors.items()):
                per_platform_errors[k] = user_visible_platform_error(normalize_err(v))
                if not per_platform_errors[k]:
                    del per_platform_errors[k]
            all_videos, days_eff = filter_videos_recent_or_all_by_platform(all_videos, days_norm)
            servable = len(all_videos)
            page_slice = all_videos[offset:offset + limit_norm]
            payload = {
                "videos": page_slice,
                "channel": channel,
                "platforms": wanted,
                "content": "streams",
                "days": days_eff,
                "per_platform_errors": per_platform_errors,
                "has_more": servable > offset + len(page_slice) or sat_streams,
                "page": page_norm,
            }
            _cache_channel_payload(cache_key, payload)
            asyncio.create_task(_warm_youtube_previews(page_slice))
            return payload
        limit = limit_norm
        per_platform_errors: Dict[str, str] = {}
        loop = asyncio.get_running_loop()

        # Platform identity: (archive platform, slug ref, freshness window).
        # The disk index stores rows under the route's resolved `channel`
        # slug; snapshots are keyed per platform's own ref so an
        # '@titiltei' YouTube handle tracks separately from a bare Kick slug.
        platform_specs = {
            "Kick": ("kick", kick_ch or channel, KICK_CHANNEL_FRESH_SEC),
            "Twitch": ("twitch", twitch_ch or channel, TWITCH_CHANNEL_FRESH_SEC),
            "YouTube": ("youtube", youtube_ref or channel, YOUTUBE_CHANNEL_FRESH_SEC),
        }
        _LABEL_TO_ARCHIVE = {label: spec[0] for label, spec in platform_specs.items()}
        _ARCHIVE_TO_LABEL = {p: label for label, (p, _, _) in platform_specs.items()}

        async def _fetch_one(
            label: str, fetch_limit: int, errors: dict, pool: ThreadPoolExecutor,
        ) -> tuple:
            """Fetch one platform's VOD list + its language clue + saturation.

            Returns (items, clue, has_more) — clue is the WS-3 platform
            language ('pt'/'en'/...) or None; a failed clue never fails the
            fetch. has_more is True when the platform crawl saturated the
            requested depth (a deeper page likely exists), False when the
            platform is exhausted or at its documented ceiling."""
            if label == "Kick":
                slug = kick_ch or channel
                if not slug:
                    return [], None, False
                # The list and the language clue are INDEPENDENT: the clue needs
                # only the slug, never the list. They used to run SERIALLY, so every
                # Kick channel fetch paid for both in sequence. Measured 2026-10-16
                # (docs/preview-latency-measurements.md, round 17), warm and idle:
                #
                #   kick list_channel_videos_sync     1537 ms  -> 25 items
                #   kick get_channel_language_sync    1473 ms  -> None
                #
                # 3.0 s serial, and 1.5 s of it was a call that returned NOTHING.
                # YouTube already runs its clue concurrently with its /streams crawl
                # (see the innertube probe comment below); Kick never did. Running
                # them together makes the Kick path max(list, clue) instead of their
                # sum, and the clue stays optional: a failure still yields clue=None
                # and a list failure is still fatal, exactly as before.
                list_fut = asyncio.wait_for(
                    loop.run_in_executor(
                        pool,
                        kick_list_channel_videos_sync,
                        f"https://kick.com/{slug}/videos",
                        fetch_limit,
                    ),
                    timeout=CHANNEL_VOD_FETCH_TIMEOUT_SEC,
                )
                clue_fut = asyncio.wait_for(
                    loop.run_in_executor(
                        pool,
                        kick_get_channel_language_sync,
                        slug,
                    ),
                    timeout=CHANNEL_VOD_FETCH_TIMEOUT_SEC,
                )
                vids, clue = await asyncio.gather(list_fut, clue_fut, return_exceptions=True)
                if isinstance(vids, BaseException):
                    errors["Kick"] = (
                        "VOD fetch timed out — try again"
                        if isinstance(vids, asyncio.TimeoutError)
                        else format_platform_error(vids)
                    )
                    return [], None, False
                if isinstance(clue, BaseException):
                    clue = None
                # Kick's v2 API is single-shot (no cursor): the service
                # returns the newest fetch_limit rows, so len==fetch_limit
                # means the list continues past the fetched depth (has_more
                # True — a deeper page re-asks deeper), and len<fetch_limit
                # means the API list is exhausted (has_more False).
                return [{
                    "id": v["id"],
                    "platform": "Kick",
                    "title": v.get("title") or "Untitled",
                    "duration": v.get("duration"),
                    "duration_string": v.get("duration_string"),
                    "created_at": v.get("created_at"),
                    "views": v.get("views"),
                    "thumbnail_url": v.get("thumbnail"),
                    "url": v.get("url") or f"https://kick.com/{channel}/videos/{v['id']}",
                    "channel": channel,
                    "content_kind": "vod",
                } for v in vids], clue, len(vids) >= fetch_limit
            if label == "Twitch":
                login = twitch_ch or channel
                if not login:
                    return [], None, False
                try:
                    fetched = await asyncio.wait_for(
                        loop.run_in_executor(
                            pool,
                            functools.partial(
                                twitch_list_channel_videos_sync,
                                login,
                                fetch_limit,
                                return_has_more=True,
                                source="user",
                                broadcast_types=_twitch_broadcast_types,
                            ),
                        ),
                        timeout=CHANNEL_VOD_FETCH_TIMEOUT_SEC,
                    )
                    if isinstance(fetched, tuple):
                        vids, twitch_more = fetched
                    else:
                        vids, twitch_more = fetched, False
                except asyncio.TimeoutError:
                    errors["Twitch"] = "VOD fetch timed out — try again"
                    return [], None, False
                except Exception as e:
                # best-effort — return []
                    errors["Twitch"] = format_platform_error(e)
                    return [], None, False
                # Twitch clue: the broadcaster language at stream time,
                # majority across the fetched VODs (first non-null wins).
                clue = next(
                    (v.get("language") for v in vids if v.get("language")), None
                )
                return [{
                    "id": v["id"],
                    "platform": "Twitch",
                    "title": v.get("title") or "Untitled",
                    "duration": v.get("duration"),
                    "duration_string": v.get("duration_string"),
                    "created_at": v.get("created_at"),
                    "views": v.get("views"),
                    "thumbnail_url": v.get("thumbnail_url"),
                    "url": v.get("url") or f"https://www.twitch.tv/videos/{v['id']}",
                    "channel": channel,
                    "content_kind": "vod",
                    # ARCHIVE | HIGHLIGHT | UPLOAD, straight from GQL. A row's
                    # type decides whether an offset/trim/download is even
                    # meaningful, and the field is the only honest source for it.
                    "broadcast_type": v.get("broadcast_type"),
                } for v in vids], clue, bool(twitch_more)
            ref = youtube_ref or channel
            if not ref:
                return [], None, False
            sat_videos = False
            sat_streams = False
            try:
                fetched = await asyncio.wait_for(
                    loop.run_in_executor(
                        pool,
                        functools.partial(
                            youtube_list_channel_videos_sync,
                            ref,
                            fetch_limit,
                            playlist="videos",
                            enrich=True,
                            return_has_more=True,
                        ),
                    ),
                    timeout=YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC,
                )
                if isinstance(fetched, tuple):
                    vids, sat_videos = fetched
                else:
                    vids = fetched
            except asyncio.TimeoutError:
                errors["YouTube"] = "VOD fetch timed out — try again"
                return [], None, False
            except Exception as e:
                errors["YouTube"] = format_platform_error(e)
                return [], None, False
            # The /streams tab holds the channel's recorded live broadcasts
            # (was_live); the /videos flat playlist never lists them, so
            # they were invisible in the panel. Merge both tabs — best
            # effort: a streams-tab failure degrades to the /videos list
            # alone, and the whole fetch must not fail on it.
            #
            # The innertube language probe is a plain HTTP call (it does not
            # take the yt-dlp channel lock), so it is independent of the
            # /streams extract. Run both concurrently so the critical path
            # is videos + max(streams, probe) instead of videos + streams
            # + probe.
            try:
                fetched_s, clue = await asyncio.wait_for(
                    asyncio.gather(
                        loop.run_in_executor(
                            pool,
                            functools.partial(
                                youtube_list_channel_videos_sync,
                                ref,
                                fetch_limit,
                                playlist="streams",
                                enrich=True,
                                return_has_more=True,
                            ),
                        ),
                        loop.run_in_executor(
                            pool,
                            innertube_channel_language,
                            [str(v.get("id") or "") for v in vids],
                        ),
                        return_exceptions=True,
                    ),
                    timeout=YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC,
                )
            except Exception:
                streams = []
                clue = None
            else:
                if isinstance(fetched_s, BaseException):
                    streams = []
                elif isinstance(fetched_s, tuple):
                    streams, sat_streams = fetched_s
                else:
                    streams = fetched_s
                if isinstance(clue, BaseException):
                    clue = None
            items = merge_youtube_playlists(vids, streams)
            return items, clue, bool(sat_videos or sat_streams)

        def _persist_platform(label: str, items: list, clue: Any = None) -> None:
            """Accumulate fetched items into the permanent channel index.

            Upsert-only, metadata-only: archive fields (archive_path, status,
            canonical_key) are never touched, so a download in flight is
            never clobbered by a list refresh. A non-null language clue
            stamps videos.channel_language (WS-3 platform-clue path)."""
            archive_platform, snap_key, _ = platform_specs[label]
            requested = youtube_service._channel_handle(channel)
            batch: list[dict] = []
            for v in items:
                # IDENTITY BOUNDARY: never stamp the requested channel onto a row
                # that names a different one. The index is upsert-only, so one bad
                # listing row is served forever - measured 2026-11-20: Flow /
                # Ticaracaticast / Golden Joystick titles sat under
                # `channel='titiltei'` since 2026-11-11. A row that names nobody
                # is kept; only a CONTRADICTION is refused.
                own = youtube_service._channel_handle(
                    v.get("channel") or v.get("uploader") or v.get("channel_url") or ""
                )
                if own and requested and own != requested:
                    logger.warning(
                        "channel index: refusing %s/%s row %s owned by %r (requested %r)",
                        archive_platform,
                        label,
                        v.get("id"),
                        own,
                        requested,
                    )
                    continue
                batch.append({
                    "platform": archive_platform,
                    "video_id": str(v.get("id") or ""),
                    "channel": channel,
                    "title": v.get("title") or "Untitled",
                    "kind": v.get("content_kind") or "vod",
                    "started_at": v.get("created_at"),
                    "duration_sec": v.get("duration"),
                    "duration_string": v.get("duration_string"),
                    "views": v.get("views"),
                    "thumbnail_url": v.get("thumbnail_url") or v.get("thumbnail"),
                    "broadcast_type": v.get("broadcast_type"),
                })
            if batch:
                # ONE transaction for the page instead of one round-trip per
                # row: measured 300 rows 175 ms -> 11 ms, and the caller runs
                # this on _INDEX_WRITE_POOL instead of the event loop.
                archive_db.upsert_channel_videos_bulk(batch)
            if archive_platform == "twitch":
                # Ingest-time chat backfill: fire-and-forget kick for the
                # chat-less VODs just persisted (sync + fast; the helper
                # never raises, so indexing can't break the fetch).
                _kick_ingest_chat_backfills(items, channel, loop=loop)
            if clue:
                persist_platform_clue(archive_platform, channel, clue)
            # A successful crawl that returned ZERO rows is still answered:
            # stamp it, or `fresh` never flips and the UI polls forever at
            # the 8 s ramp ceiling (and an empty platform is re-crawled on
            # every open). MEASURED 2026-11-24: `itskxtlyn` still answered
            # refreshing=True minutes after its empty YouTube crawl, and
            # `2ndjerma` stayed refreshing=True with 0 rows for 15+ s.
            if snap_key:
                touch_channel_snapshot(archive_platform, snap_key)

        async def _fetch_platforms(
            labels: List[str],
            fetch_limit: int,
            errors: dict,
            pool: ThreadPoolExecutor,
        ) -> tuple:
            """Parallel fetch of a subset of platforms; returns (items, clues, has_more).

            ``pool`` is explicit because this helper serves BOTH callers: the
            route itself (a person is waiting -> USER_CHANNEL_EXECUTOR) and the
            fire-and-forget delta refresh below (background -> CHANNEL_EXECUTOR,
            where it cannot queue a click behind a crawl)."""
            tasks = [
                asyncio.create_task(_fetch_one(label, fetch_limit, errors, pool))
                for label in labels
            ]
            if not tasks:
                return [], {}, {}
            results = await asyncio.gather(*tasks, return_exceptions=True)
            out: list[dict] = []
            clues: dict[str, Any] = {}
            has_more: dict[str, bool] = {}
            for label, result in zip(labels, results):
                if isinstance(result, BaseException):
                    # A task that raised is a FAILED platform, not an empty one.
                    # Dropping it here used to leave the payload with zero rows
                    # and zero `per_platform_errors`, which then looked like a
                    # verified-empty channel.
                    logger.debug("Channel fetch task failed: %s", result)
                    errors.setdefault(
                        label,
                        "VOD fetch timed out — try again"
                        if isinstance(result, asyncio.TimeoutError)
                        else format_platform_error(result),
                    )
                    continue
                items, clue, more = result
                out.extend(items)
                if clue:
                    clues[label] = clue
                if more:
                    has_more[label] = True
            return out, clues, has_more

        def _index_rows_by_platform() -> dict:
            """All accumulated index rows for the wanted platforms, excluding
            watchdog synthetic rows (they have no real video behind them) and
            index-only rows (the mentions index has no video either)."""
            grouped: dict[str, list] = {}
            for label in wanted:
                archive_platform, _, _ = platform_specs[label]
                # Rows may have been indexed under either spelling of a YouTube
                # handle. Read both so the canonical ref never hides earlier
                # cached items (the point of the alias in the first place).
                keys = [channel]
                if label == "YouTube" and youtube_ref and youtube_ref != channel:
                    keys.append(youtube_ref)
                seen: set[str] = set()
                for key in keys:
                    for r in list_videos(platform=archive_platform, channel=key):
                        vid = str(r.get("video_id") or "")
                        if vid in seen or _is_synthetic_video_id(vid) or _is_index_only_video_id(vid):
                            continue
                        seen.add(vid)
                        grouped.setdefault(archive_platform, []).append(r)
            return grouped

        # --- effective channel language (WS-3) ---------------------------
        # Aggregated from platform clues + transcript evidence, honoring
        # per-channel settings overrides; same value on every video row.
        try:
            from deps import settings_mgr

            _overrides = getattr(settings_mgr.get(), "channel_asr_languages", None) or {}
        except Exception:
            _overrides = {}
        eff_language = None
        # OFF THE EVENT LOOP. Measured 2026-10-13 with py-spy during a live
        # preview click, after the archive_focus_stamp fix landed and every OTHER
        # thread had gone idle (so this is not lock contention - it is one long
        # synchronous query on the loop):
        #
        #   Thread MainThread (active):
        #       query (services/archive_db.py:1761)
        #       channel_language_tally (services/archive_db.py:2062)
        #       _transcript_evidence (services/channel_language.py:104)
        #       aggregate_channel_language (services/channel_language.py:178)
        #       channel_videos (routers/channels.py:816)
        #
        # channel_videos is `async def` and this is the channel the user opened, so
        # the whole API stalled for the duration of the tally.
        _loop = asyncio.get_running_loop()
        for label in wanted:
            archive_platform, _, _ = platform_specs[label]
            _agg = await _loop.run_in_executor(
                None,
                functools.partial(
                    aggregate_channel_language,
                    archive_platform,
                    channel,
                    overrides=_overrides,
                ),
            )
            if _agg.get("language"):
                eff_language = _agg["language"]
                break

        def _row_to_payload_item(r: dict) -> dict:
            """One row, one shape, whichever half of the merge produced it.

            A platform fetch answers `id/duration/created_at`; an archive index
            row answers `video_id/duration_sec/started_at`.  Both land in the
            SAME response and, MEASURED 2026-11-27, they did so with two
            conventions: after a refresh the same tile lost original_title,
            original_language, broadcast_type and language, and its `duration`
            flipped from int to float - and the UI caches rows, so one refresh
            mutated a tile.  Every key is read from either spelling here, and an
            integral duration stays an int (the contract the cold path already
            served).
            """
            vid = str(r.get("video_id") or r.get("id") or "")
            archive_platform = str(r.get("platform") or "").lower()
            label = _ARCHIVE_TO_LABEL.get(
                archive_platform, str(r.get("platform") or "").capitalize())
            if archive_platform == "kick":
                url = f"https://kick.com/{channel}/videos/{vid}"
            elif archive_platform == "twitch":
                url = f"https://www.twitch.tv/videos/{vid}"
            elif archive_platform == "youtube":
                url = f"https://www.youtube.com/watch?v={vid}"
            else:
                url = str(r.get("url") or "")
            dur = r.get("duration_sec")
            if dur is None:
                dur = r.get("duration")
            if isinstance(dur, float) and dur.is_integer():
                dur = int(dur)
            canon = {
                "id": vid,
                "platform": label,
                # WS-4: prefer the original (non-auto-translated) title; the
                # raw fields stay in the payload for the UI preference helper
                # and for WS-3's channel-language detection.
                "title": r.get("original_title") or r.get("title") or "Untitled",
                "original_title": r.get("original_title"),
                "original_language": r.get("original_language"),
                "duration": dur,
                "duration_string": r.get("duration_string"),
                # Broadcast time, and only it, for an archive row: it carries
                # both clocks, and `created_at` there is the INSERT time, so
                # falling back to it dragged undated rows to the top of the
                # grid.  A fetched (not yet persisted) row has no started_at
                # and its created_at IS the broadcast time.
                "created_at": (r.get("started_at") if "video_id" in r
                               else (r.get("created_at") or r.get("started_at"))),
                "views": r.get("views"),
                "thumbnail_url": r.get("thumbnail_url"),
                "url": url,
                "channel": r.get("channel") or channel,
                "content_kind": r.get("kind") or r.get("content_kind") or "vod",
                "broadcast_type": r.get("broadcast_type"),
                # Effective channel language (WS-3): aggregated per channel,
                # same value on every row (badge rendering reads it here).
                "language": r.get("language") or eff_language,
            }
            # Extras the download pipeline and the UI own (archive_path,
            # status, canonical_key, warm, ...) survive the projection.
            return {**r, **canon}

        # --- index state -------------------------------------------------
        index_by_platform = _index_rows_by_platform()

        def _idx(label: str) -> list:
            return index_by_platform.get(_LABEL_TO_ARCHIVE[label], [])

        fresh = {}
        for label in wanted:
            archive_platform, snap_key, window = platform_specs[label]
            age = (
                await asyncio.get_running_loop().run_in_executor(
                    None, channel_snapshot_age_sec, archive_platform, snap_key
                )
                if snap_key else None
            )
            fresh[label] = age is not None and age < window

        # --- fetch plan ---------------------------------------------------
        # Which platforms must fetch synchronously, and how deep:
        #  - forced refresh or index never seeded: page-1 behavior (delta
        #    when an index exists, else the page size).
        #  - show-more past the accumulated index depth (page > 1 and the
        #    cache cannot serve the requested slice): fetch up to the page
        #    end, bounded by the platform ceiling. Platforms already at
        #    their ceiling are skipped — nothing deeper exists to fetch.
        #  - Kick's v2 API is a single-shot list: the service truncates one
        #    API response at the requested depth, so deeper pages re-ask
        #    with a deeper depth and the index grows; once the index is at
        #    the ceiling the skip rule below holds (no deeper fetch).
        # Platforms with a stale snapshot but a deep-enough index are
        # refreshed in the BACKGROUND with a small delta — the response is
        # served instantly from the accumulated index.
        fetch_plan: Dict[str, int] = {}
        forced_with_index: List[str] = []
        for label in wanted:
            have = len(_idx(label))
            if have == 0 and label == "YouTube":
                # Cold YouTube: a live crawl is slow + bot-gated (tens of
                # seconds up to a hard timeout), so never block the browse on
                # it. Serve the (empty) index now and let the background warm
                # fill it — the frontend re-pulls once data.refreshing flips.
                continue
            if force_refresh or have == 0:
                fetch_plan[label] = CHANNEL_DELTA_LIMIT if have else limit
                if force_refresh and have:
                    # Forced refresh over a servable index: it may borrow the
                    # PAINT budget (see _FORCE_PAINT_BUDGET_SEC), never the
                    # whole crawl wall.
                    forced_with_index.append(label)
            elif page_norm > 1 and need > have and have < _PLATFORM_CEILINGS[label]:
                fetch_plan[label] = min(need, _PLATFORM_CEILINGS[label])
        bg_set = [label for label in wanted
                  if label not in fetch_plan and (force_refresh or not fresh[label])]
        # Labels whose forced fetch outlived the paint budget: their task is
        # still running (and will persist), so the answer says `refreshing`
        # instead of pretending the refresh finished or failed.
        forced_pending: List[str] = []

        fetched: list[dict] = []
        fetched_more: Dict[str, bool] = {}
        fetched_count: Dict[str, int] = {}
        # Platforms fetched CONCURRENTLY, and the whole set bounded by the same
        # deadline the clips route uses (CHANNEL_RESPONSE_BUDGET_SEC, deps.py).
        # This loop used to be sequential — one `await _fetch_platforms([label])`
        # per platform — so a 3-platform channel paid the SUM of three crawls:
        # measured 2026-11-20, `summit1g` answered in 30 031 ms with YouTube's
        # 30 s timeout spent after Twitch and Kick had already returned 25 clips.
        # The frontend aborts at 20 000 ms, so that answer was never seen.
        _vids_tasks: Dict[str, asyncio.Task] = {
            label: asyncio.create_task(
                _fetch_platforms(
                    [label], fetch_plan[label], per_platform_errors, USER_CHANNEL_EXECUTOR
                )
            )
            for label in fetch_plan
        }
        if _vids_tasks:
            _vdone, _vpending = await asyncio.wait(
                _vids_tasks.values(),
                timeout=(_FORCE_PAINT_BUDGET_SEC if forced_with_index
                         else CHANNEL_RESPONSE_BUDGET_SEC),
            )
        else:
            _vdone, _vpending = set(), set()
        for label, _vtask in _vids_tasks.items():
            if _vtask in _vpending:
                if label in forced_with_index:
                    # The index already answered the grid; this crawl keeps
                    # running in the background, so the paint never waits for it.
                    forced_pending.append(label)
                else:
                    per_platform_errors.setdefault(label, "VOD fetch timed out — try again")
                _CLIP_BUDGET_PENDING.add(_vtask)
                _vtask.add_done_callback(_CLIP_BUDGET_PENDING.discard)
                continue
            _vexc = _vtask.exception()
            if _vexc is not None:
                logger.debug("channel videos task failed for %s: %s", label, _vexc)
                per_platform_errors.setdefault(label, format_platform_error(_vexc))
                continue
            items, clues, more = _vtask.result()
            fetched.extend(items)
            fetched_count[label] = len(items)
            if more:
                fetched_more[label] = True
            await loop.run_in_executor(
                _INDEX_WRITE_POOL, _persist_platform, label, items, clues.get(label)
            )

        # Merge fetched (wins) over accumulated index rows, keyed per
        # (platform label, video id).
        _overlay_original_titles(fetched, index_by_platform)
        merged: dict[tuple, dict] = {
            (str(v.get("platform") or ""), str(v.get("id") or "")): v for v in fetched
        }
        for label in wanted:
            for r in _idx(label):
                merged.setdefault((label, str(r.get("video_id") or "")), r)
        all_videos = [_row_to_payload_item(v) for v in merged.values()]
        if content_norm == "archives":
            # An index row written BEFORE broadcast_type existed carries None,
            # and "unknown" is not "archive". Presenting it as one is the exact
            # defect this filter fixes, so a filtered read drops unknown rows
            # (a later refresh re-learns the type and they come back).
            all_videos = [v for v in all_videos if (v.get("broadcast_type") or "").upper() == "ARCHIVE"]

        all_videos, days_eff = filter_videos_recent_or_all_by_platform(all_videos, days_norm)

        # A ROW TWITCH ALREADY ANSWERED `TwitchVodUnavailable` FOR IS NOT A
        # CLICKABLE PREVIEW. Measured 2026-11-15 on caedrel's Twitch list:
        # row 4 of 8 (`videos/2925769369`, "OW MY GOD I HAVE A TWITTER
        # VERIFIED ACCOUNT") sat in the list, its warm status already said
        # `ready=False`, and pressing Preview answered 404 in 88 ms with
        # "Twitch reports no playable source for it" — a dead tile the user
        # had to discover by clicking it. The verdict is already stored in
        # videos.vod_unavailable_at by the resolve path; the list simply never
        # read it. One bulk SELECT for the page's keys, not one per row.
        if all_videos:
            from services import archive_db as _adb
            from services.vod_availability import FRESH_S as _FRESH_S
            _keys = []
            _by_key: dict[tuple[str, str], list[dict]] = {}
            for _v in all_videos:
                _arch = _LABEL_TO_ARCHIVE.get(_v.get("platform") or "")
                _vid = str(_v.get("id") or "")
                if _arch and _vid:
                    _keys.append((_arch, _vid))
                    _by_key.setdefault((_arch, _vid), []).append(_v)
            try:
                _gone = _adb.vod_unavailable_many(_keys)
            except Exception:  # noqa: BLE001 - a dead marker is not a list failure
                _gone = {}
            if _gone:
                _fresh_cutoff = datetime.now(timezone.utc) - timedelta(seconds=_FRESH_S)
                _dropped = 0
                for _key, _stamp_reason in _gone.items():
                    _stamp = _stamp_reason[0]
                    try:
                        _at = datetime.fromisoformat(_stamp)
                    except (TypeError, ValueError):
                        continue
                    if _at.tzinfo is None:
                        _at = _at.replace(tzinfo=timezone.utc)
                    if _at < _fresh_cutoff:
                        continue  # stale verdict: let the next resolve re-decide
                    _dropped += len(_by_key.get(_key, ()))
                    for _v in _by_key.get(_key, ()):
                        all_videos.remove(_v)
                if _dropped:
                    logger.info(
                        "channel list dropped %d unavailable row(s) channel=%s platform=%s",
                        _dropped, channel, ",".join(wanted),
                    )

        # Ties (and undated rows) keep the order the sources returned them in:
        # yt-dlp's tab is newest-first, so an upload with no parsed date must
        # not fall behind an older undated row just because of a platform name.
        _arrival = {
            (str(v.get("platform") or ""), str(v.get("id") or "")): i
            for i, v in enumerate(all_videos)
        }

        def _sort_key(v: dict) -> tuple:
            dt = parse_video_date(v.get("created_at"))
            ts = -dt.timestamp() if dt else 0.0
            return (ts, _arrival.get((str(v.get("platform") or ""), str(v.get("id") or "")), 0))

        all_videos.sort(key=_sort_key)
        # Serve the requested page slice. has_more = the merged list holds
        # rows past the page end, or a platform crawl saturated its fetch
        # limit (a deeper page exists). At a platform ceiling the fetch is
        # capped, len < fetch_limit, and has_more goes False instead of
        # looping forever.
        servable = len(all_videos)
        page_slice = all_videos[offset:offset + limit]
        has_more = servable > offset + len(page_slice) or bool(fetched_more)
        for k, v in list(per_platform_errors.items()):
            per_platform_errors[k] = user_visible_platform_error(normalize_err(v))
            if not per_platform_errors[k]:
                del per_platform_errors[k]
        refreshing = bool(bg_set) or bool(forced_pending)
        payload = {
            "videos": page_slice,
            "channel": channel,
            "platforms": wanted,
            # Echo what was SERVED, not a constant: `content=archives` returns
            # the archive-only list and must say so, or a caller cannot tell the
            # filtered answer from the mixed one.
            "content": "archives" if content_norm == "archives" else "vods",
            "days": days_eff,
            "per_platform_errors": per_platform_errors,
            "refreshing": refreshing,
            "has_more": has_more,
            "page": page_norm,
            # Effective channel language (WS-3) — null when undetected.
            "channel_language": eff_language,
        }
        if page_norm == 1 and page_slice:
            # The plan must read the SAME list the grid is showing: feed this
            # page back into the saved channel's `vodVideos` so a row published
            # after the last list refresh is plannable instead of paying a cold
            # resolve on the click (see warm_refresher.note_channel_view).
            # TWITCH, KICK AND YOUTUBE. YouTube was left out because the seam's
            # own vocabulary (`_platform_name`) answers "YouTube" for nothing, so
            # the union saw an empty `have` and appended on EVERY view for rows
            # the plan did not even read (review finding 3, 2026-11-10). The seam
            # now has a LIST vocabulary that knows YouTube
            # (`warm_refresher._list_platform`, used by `refresh_channel_lists`
            # and the merge), so the same call dedupes by url and keeps the
            # platform's own order — and without it a YouTube row published since
            # the last list refresh could be VISIBLE in the grid, clickable, and
            # impossible for the warm leg to plan (measured on `NecrosOW`: the
            # newest row was absent from the saved list while this route served it).
            _note = {"Kick": kick_ch, "Twitch": twitch_ch, "YouTube": youtube_ch}
            _by_plat: Dict[str, list] = {}
            for _row in page_slice:
                _p = str((_row or {}).get("platform") or "")
                if _p in _note and (_note[_p] or "").strip():
                    _by_plat.setdefault(_p, []).append(_row)
            for _p, _rows in _by_plat.items():
                try:
                    _fut = asyncio.get_running_loop().run_in_executor(
                        _PRIORITY_MARK_POOL,
                        note_channel_view, _p, _note[_p], _rows,
                    )
                    _PRIORITY_MARK_PENDING.add(_fut)
                    _fut.add_done_callback(_PRIORITY_MARK_PENDING.discard)
                except Exception:  # noqa: BLE001 — a note must never fail the page
                    logger.debug("channel view note skipped for %s", _p, exc_info=True)
        if fetched:
            asyncio.create_task(_warm_youtube_previews(fetched))
        if any(v.get("platform") == "YouTube" for v in fetched):
            # WS-4: after the walk, backfill original (non-translated) titles
            # for this channel's rows that still lack them (new rows at
            # ingest + legacy rows alike). Throttled inside the backfill;
            # rows with fake/non-YouTube ids are skipped without any fetch.
            asyncio.create_task(_run_original_backfill(channel))
        # The helper strips the flag itself when it caches (see
        # `_cache_channel_payload`); passing it through here is what lets the
        # helper refuse to cache an empty answer that is still being filled.
        _cache_channel_payload(cache_key, payload)
        if refreshing and not page_slice:
            # A cold crawl takes seconds; cache its honest "empty, still
            # filling" answer for a moment so rapid follow-up polls stay
            # instant instead of re-walking the index and language tally.
            set_cached(cache_key, payload, ttl=2.0)

        # --- background delta refresh ------------------------------------
        if bg_set:
            bg_key = f"{channel}|{','.join(sorted(bg_set))}|vods"
            with _bg_refresh_lock:
                if bg_key in _bg_refresh_inflight:
                    pass
                else:
                    _bg_refresh_inflight.add(bg_key)

                    async def _bg_refresh() -> None:
                        try:
                            bg_errors: Dict[str, str] = {}
                            bg_items: list[dict] = []
                            bg_clues: dict = {}
                            # Cold (never-indexed) platforms need a full-depth
                            # warm so the whole list becomes reachable; indexed
                            # but stale ones only need the delta. Both run
                            # outside the request so the browse never blocks.
                            for grp, depth in (
                                ([l for l in bg_set if not _idx(l)], max(limit, CHANNEL_DELTA_LIMIT)),
                                ([l for l in bg_set if _idx(l)], CHANNEL_DELTA_LIMIT),
                            ):
                                if not grp:
                                    continue
                                it, cl, _more = await _fetch_platforms(
                                    grp, depth, bg_errors, CHANNEL_EXECUTOR
                                )
                                bg_items.extend(it)
                                bg_clues.update(cl)
                            for label in bg_set:
                                label_items = [v for v in bg_items if v.get("platform") == label]
                                if not label_items and label in bg_errors:
                                    # A FAILED crawl must stay stale: the UI
                                    # keeps its follow-up until it succeeds.
                                    continue
                                await asyncio.get_running_loop().run_in_executor(
                                    _INDEX_WRITE_POOL,
                                    _persist_platform,
                                    label,
                                    label_items,
                                    bg_clues.get(label),
                                )
                            asyncio.create_task(_warm_youtube_previews(
                                [v for v in bg_items if v.get("platform") == "YouTube"]
                            ))
                            if any(v.get("platform") == "YouTube" for v in bg_items):
                                asyncio.create_task(_run_original_backfill(channel))
                        except Exception:
                            logger.debug(
                                "background channel delta refresh failed", exc_info=True
                            )
                        finally:
                            with _bg_refresh_lock:
                                _bg_refresh_inflight.discard(bg_key)

                    asyncio.create_task(_bg_refresh())

        return payload
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
    # best-effort — network errors only
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/channel/clips")
async def channel_clips(
    url: str = "",
    platforms: str = "Kick,Twitch",
    limit: int = CHANNEL_CLIP_LIMIT,
    page: int = 1,
    days: int = CHANNEL_DAYS_DEFAULT,
    min_days: int = 0,
    sort: str = "date",
    kick_slug: Optional[str] = None,
    twitch_login: Optional[str] = None,
    youtube_slug: Optional[str] = None,
):
    """Fetch recent clips for a channel (limit = page size, page 1-based)."""
    try:
        default_slug = resolve_channel_slug(unquote(url).strip()) if (url or "").strip() else ""
        kick_ch = (kick_slug or default_slug).strip().lower()
        twitch_ch = (twitch_login or default_slug).strip().lower()
        youtube_ch = (youtube_slug or default_slug).strip()
        youtube_ref = youtube_service.canonical_channel_handle(youtube_ch)
        if not kick_ch and not twitch_ch and not youtube_ch:
            raise ValueError("Provide url, kick_slug, twitch_login, or youtube_slug")
        channel = kick_ch or twitch_ch or youtube_ch
        wanted = parse_wanted_platforms(platforms)
        limit_norm = max(1, min(int(limit), CHANNEL_CLIP_LIMIT))
        page_norm = max(1, int(page))
        days_norm = max(0, min(int(days), 365))
        min_days_norm = max(0, min(int(min_days), days_norm)) if days_norm > 0 else 0
        cache_key = make_channel_cache_key(
            "clips", kick_ch, twitch_ch, platforms, limit_norm, page_norm, days_norm, sort,
            ",".join(sorted(wanted)), youtube_ref, min_days_norm,
        )
        cached = get_cached(cache_key)
        if cached is not None:
            return cached
        # Gap 3a: same user-view signal as /api/channel/videos — AFTER the
        # cache return and only for the requested platforms.
        for _p, _slug in (
            ("kick", kick_ch if "Kick" in wanted else ""),
            ("twitch", twitch_ch if "Twitch" in wanted else ""),
            ("youtube", youtube_ch if "YouTube" in wanted else ""),
        ):
            if (_slug or "").strip():
                try:
                    _mark = asyncio.get_running_loop().run_in_executor(
                        _PRIORITY_MARK_POOL, mark_channel_priority, _p, _slug
                    )
                    _PRIORITY_MARK_PENDING.add(_mark)
                    _mark.add_done_callback(_PRIORITY_MARK_PENDING.discard)
                except Exception:  # noqa: BLE001 — marking must never fail the fetch
                    logger.debug("channel priority mark skipped for %s/%s", _p, _slug, exc_info=True)
        if not wanted:
            payload = {
                "clips": [],
                "channel": channel,
                "platforms": [],
                "content": "clips",
                "per_platform_errors": {},
                "has_more": False,
                "page": page_norm,
            }
            _cache_channel_payload(cache_key, payload)
            return payload
        page_clips, per_platform_errors, days_eff, clips_more = await _gather_channel_clips(
            wanted=wanted,
            kick_slug=kick_ch,
            twitch_login=twitch_ch,
            youtube_slug=youtube_ref,
            limit=limit_norm,
            days=days_norm,
            min_days=min_days_norm,
            sort=sort,
            page=page_norm,
        )
        payload = {
            "clips": page_clips,
            "channel": channel,
            "platforms": wanted,
            "content": "clips",
            "days": days_eff,
            "per_platform_errors": per_platform_errors,
            "has_more": clips_more,
            "page": page_norm,
        }
        _cache_channel_payload(cache_key, payload)
        return payload
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
    # best-effort — network errors only
        raise HTTPException(status_code=400, detail=str(e))

async def _warm_youtube_previews(videos: list[dict]) -> None:
    """Fire-and-forget: warm the 5 most recent YouTube previews in the list.

    Same budget as the startup daemon wave (app.py: 5/channel) — input is
    recent-first, so the top 5 ARE the first screen. The frontend's
    scroll/hover warm covers the long tail, so warming 25 rows per fetch was
    pure duplicate network work.

    kickoff_youtube_warm is a non-blocking submit onto the dedicated WARM_EXECUTOR
    (deduped per canonical URL there), so no executor hop or semaphore is needed.
    """
    from services.preview_service import kickoff_youtube_batch_warm

    seen: set[str] = set()
    warmed = 0
    for v in videos:
        url = v.get("url") or ""
        if v.get("platform") != "YouTube" or not url or url in seen:
            continue
        seen.add(url)
        if warmed >= 5:
            break
        warmed += 1
        try:
            # Resolve-only bulk warm — the frontend's scroll/hover warm adds the
            # heavier preflight/head downloads for rows the user can actually see.
            kickoff_youtube_batch_warm(url, prefer_height=360)
        except Exception as exc:
            logger.debug("YouTube preview warm failed for %s: %s", url[:50], exc)


_original_backfill_inflight: set[str] = set()
_original_backfill_lock = asyncio.Lock()


def _overlay_original_titles(fetched: list[dict], index_by_platform: dict[str, list[dict]]) -> None:
    """WS-4: give fresh walk items their backfilled original title/language.

    The yt-dlp walk itself does not carry original_title (it serves the
    hl-localized copy), but a previous sync's backfill may have stored it in
    the index row. Fetched items win the merge, so the original must be
    copied onto them here — otherwise a fresh walk would surface the
    translated title again until the next backfill round."""
    if not fetched:
        return
    by_id: dict[str, dict] = {}
    for r in index_by_platform.get("youtube", []):
        by_id[str(r.get("video_id") or "")] = r
    for v in fetched:
        if v.get("platform") != "YouTube":
            continue
        r = by_id.get(str(v.get("id") or ""))
        if not r or not r.get("original_title"):
            continue
        v["original_title"] = r["original_title"]
        v["original_language"] = r.get("original_language")
        # The walk title is the hl-localized copy — the backfilled original
        # wins the payload `title` too (same rule as _row_to_payload_item).
        v["title"] = r["original_title"]


async def _run_original_backfill(channel: str) -> None:
    """Fire-and-forget WS-4 backfill on the SHARED channel executor.

    Lazy import keeps the heavy yt_dlp module out of the hot route import
    path; one in-flight round per channel. The backfill itself throttles and
    skips recently-failed videos, so a busy channel never hammers YouTube.

    It runs on CHANNEL_EXECUTOR, never USER_CHANNEL_EXECUTOR: this is the
    76 s-per-call crawl (limit=100 at the 1.5 s pace) that the route fires
    once per YouTube-bearing response, and it must not occupy a worker a
    person's click is waiting on — measured 2026-11-20 (see the pool comment
    in deps.py), 6/6 workers blocked with 8 queued and the clips click
    unanswered for its whole 20 s budget."""
    async with _original_backfill_lock:
        if channel in _original_backfill_inflight:
            return
        _original_backfill_inflight.add(channel)
    try:
        from services.archive_ytdlp import backfill_original_titles

        await asyncio.get_running_loop().run_in_executor(
            CHANNEL_EXECUTOR,
            functools.partial(backfill_original_titles, channel, limit=100),
        )
    except Exception as exc:
        logger.debug("original-title backfill failed for %s: %s", channel, exc)
    finally:
        async with _original_backfill_lock:
            _original_backfill_inflight.discard(channel)


# ─── LEARNED PER-CHANNEL yt-dlp PARKS (the visible half) ────────────────────
#
# The walk already LEARNS a permanent, per-(channel, tab) condition and skips it
# (services/youtube_service.py: _channel_outcome_parked, above the governor
# token draw; archive_db.youtube_channel_outcomes for the durable row). Until
# this block existed that park was INVISIBLE: the owner could not tell which
# channels were parked, why, or un-park one, and a park nobody can see or
# reverse is nearly as bad as the 12-minute retry loop it replaced - a channel
# that gained a /streams tab would stay skipped forever with no way back.
#
# Two rules this block exists to hold, both copied from the age-gate park
# precedent in routers/archive.py:
#
#   1. THE STABLE CODE IS THE CONTRACT. These endpoints ship the vocabulary CODE
#      from services/ytdlp_outcomes and never the English sentence. A client
#      branches on the code and renders its own localised phrase from it, so a
#      wording change here can never break a stored row and a pt-BR/es client
#      never shows an English literal. (The same reason
#      archive_db.CAPTIONS_PARK_AGE_GATE_* stores codes and derives text at read
#      time; and why these endpoints do NOT ship ytdlp_outcomes.OUTCOME_TEXT -
#      attaching an English phrase to a response is precisely how a Brazilian
#      ends up reading English.)
#
#   2. ABSENT IS NOT THE SAME AS GOOD. A channel with no learned outcome is not
#      a healthy channel; it is a channel nobody has measured. So the single
#      read returns `learned: null` WITH a machine-readable `status` saying
#      which of the two it is, and a code this build does not recognise is
#      reported as `unrecognised_code` - never as a park, and never as a
#      fabricated success. The same NULL != 0 discipline the /api/asr/runtime
#      fix and archive_db.note_channel_outcome_skipped exist for.


def _park_ref_matches(stored_channel: str, requested: str) -> bool:
    """True when a stored (already normalised) row key names the request.

    Mirrors archive_db._norm_channel_ref so `?channel=@SeeelBR` finds the row
    stored as `seeelbr`. The stored side comes back normalised by the DB layer;
    only the request needs normalising here, and it is a display-layer compare,
    so it is spelled out rather than importing a private helper across modules.
    """
    want = str(requested or "").strip().lstrip("@").lower()
    return bool(want) and str(stored_channel or "").lower() == want


def _park_view(row: dict) -> dict:
    """One learned row as the API serves it: codes and counters, no prose.

    Two separate honesty bits, and they are NOT the same question:

      `permanent` - is this a learnable, skippable, releasable PER-CHANNEL
        condition (ytdlp_outcomes.PERMANENT_CODES)? Only these may be learned
        at all, so this is what makes a row a genuine park.
      `known`     - does THIS build have a phrase for the code
        (ytdlp_outcomes.EXPECTED_CODES)? `live_offline` is known but not
        permanent: the app can describe it, and must not present it as a park.

    A row holding neither (a code no build recognises) is still LISTED - it is a
    real learned row the owner may need to release - but is never rendered with
    a phrase this build invented.
    """
    code = str(row.get("outcome_code") or "")
    return {
        "channel": str(row.get("channel") or ""),
        "tab": str(row.get("tab") or ""),
        "outcome_code": code,
        "permanent": ytdlp_outcomes.is_permanent(code),
        "known": ytdlp_outcomes.is_expected(code),
        "first_seen": str(row.get("first_seen") or ""),
        "last_seen": str(row.get("last_seen") or ""),
        "skipped": _skipped_of(row.get("skipped")),
    }


def _skipped_of(value: object) -> int:
    """The skip counter, or 0 for anything that is not one.

    Total, deliberately: this is a COUNT of skips served from memory, and 0
    honestly means "no skip was ever counted". A non-numeric value must not
    raise out of the row mapper and turn a whole snapshot read into an error -
    and the client omits a zero rather than printing it, so a corrupt counter
    costs the owner one number, not the panel.
    """
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


# Stable status codes for the single-channel read. A CODE, for the same reason
# the park reason is: the client derives the sentence, so this is localisable.
PARK_STATUS_PARKED = "parked"
#: No learned row at all. NOT "this channel is fine" - it is unmeasured, and
#: the next walk cycle will ask it for real.
PARK_STATUS_NOT_LEARNED = "not_learned"
#: A row exists but its code is not a park this build recognises. Reported
#: honestly instead of being passed off as a known park reason.
PARK_STATUS_UNRECOGNISED = "unrecognised_code"
#: The read itself failed. NOT `not_learned`: a read that could not run has not
#: established that anything is unmeasured, and saying so would be the same
#: fabricated claim as reporting an empty table.
PARK_STATUS_READ_FAILED = "read_failed"


@router.get("/api/channel/outcome-parks")
async def channel_outcome_parks(platform: str = "youtube"):
    """Every currently-PARKED learned condition, for the channels surface.

    Reads the PERSISTED rows (archive_db.channel_outcome_snapshot), so this is
    the same list before and after a restart and for a process that never
    re-proved anything. An empty list is a real answer - nothing is parked -
    and the client is expected to say so explicitly rather than render nothing.

    A FAILED read is NOT an empty list. Returning `parked: []` on an exception
    would have the client render its explicit EMPTY state, telling the owner
    nothing is parked at the exact moment the app has no idea. The `parked` key
    is therefore deliberately ABSENT on failure, which the client's parser reads
    as `unavailable` - the true claim.
    """
    plat = platform or "youtube"
    try:
        rows = await asyncio.get_running_loop().run_in_executor(
            None, channel_outcome_snapshot, plat
        )
    except Exception:
        # A broken/absent learning table is "no memory", never an exception in
        # the UI's path: the walk degrades the same way (it treats a failed
        # lookup as "not parked" and asks the channel again).
        logger.debug("channel outcome-park read failed", exc_info=True)
        return {"platform": plat, "error": "read_failed"}
    parked = [_park_view(r) for r in rows]
    return {"platform": plat, "count": len(parked), "parked": parked}


@router.get("/api/channel/outcome-park")
async def channel_outcome_park(
    channel: str,
    tab: str = "",
    platform: str = "youtube",
):
    """The learned state of ONE (channel, tab) - or of the whole channel.

    The endpoint that makes "absent" legible. `learned` is null unless there is
    a live, recognised park, and `status` says WHY in a stable code:

      parked              - a recognised permanent condition is being skipped
      not_learned         - nothing is remembered; this is UNMEASURED, not ok
      unrecognised_code   - a row exists but this build cannot name its reason
      read_failed         - the read could not run; nothing was established

    Omitting `tab` reads every tab of the channel, matching the release route.
    """
    plat = platform or "youtube"
    want = str(channel or "").strip()
    tab_norm = str(tab or "").strip().lower()
    if not want:
        raise HTTPException(status_code=400, detail="channel is required")
    try:
        rows = await asyncio.get_running_loop().run_in_executor(
            None, channel_outcome_snapshot, plat
        )
    except Exception:
        # A read that could not run has NOT established that this channel is
        # unmeasured, so it must not answer `not_learned` - that would be the
        # same fabricated claim as reporting an empty table.
        logger.debug("channel outcome-park read failed for %s", want, exc_info=True)
        return {
            "channel": want.lstrip("@").lower(),
            "tab": tab_norm or None,
            "platform": plat,
            "status": PARK_STATUS_READ_FAILED,
            "learned": None,
        }
    if tab_norm:
        rows = [
            r for r in rows
            if _park_ref_matches(r.get("channel", ""), want)
            and str(r.get("tab") or "").lower() == tab_norm
        ]
    else:
        rows = [r for r in rows if _park_ref_matches(r.get("channel", ""), want)]

    recognised = [r for r in rows if ytdlp_outcomes.is_permanent(str(r.get("outcome_code") or ""))]
    if recognised:
        return {
            "channel": str(recognised[0].get("channel") or ""),
            "tab": tab_norm or str(recognised[0].get("tab") or ""),
            "platform": plat,
            "status": PARK_STATUS_PARKED,
            "learned": _park_view(recognised[0]),
        }
    return {
        "channel": want.lstrip("@").lower(),
        "tab": tab_norm or None,
        "platform": plat,
        "status": PARK_STATUS_UNRECOGNISED if rows else PARK_STATUS_NOT_LEARNED,
        # null, and never a synthesised "ok": the absence of a learned park is
        # not evidence that the channel works, and a caller that treats it as
        # such is how an empty listing gets cached as a verified-empty channel.
        "learned": None,
    }


@router.post("/api/channel/outcome-park/release")
async def release_channel_outcome_park(req: ChannelOutcomeReleaseRequest) -> dict:
    """Release a learned park: the next cycle asks this (channel, tab) again.

    WHAT THIS DOES AND DOES NOT PROMISE, because the difference is the whole
    point of the button. It clears the MEMORY, not the condition: the next walk
    asks the channel for real, and if the channel still answers the same way the
    walk LEARNS IT AGAIN and the park comes back. So a release is never reported
    as a fix, and the UI says so next to the button rather than in a comment.

    The release is durable (archive_db.release_channel_outcome is a released_at
    UPDATE on the same row, so it survives a restart exactly as the park does).
    """
    want = str(req.channel or "").strip()
    if not want:
        raise HTTPException(status_code=400, detail="channel is required")
    plat = req.platform or "youtube"
    tab_norm = str(req.tab or "").strip().lower() or None

    # Count what is CURRENTLY parked and report the DELTA this call achieved.
    # archive_db.release_channel_outcome returns how many rows are in a released
    # state for the channel - a historical total, not a per-call count - so
    # reusing it as "released N" would answer 1 on a second press that released
    # nothing. That is exactly the fabricated-success hole this endpoint must
    # not have, so the number is measured here instead.
    def _live_rows() -> list[dict]:
        # SYNC on purpose: this helper is executed inside run_in_executor by its
        # caller, so it must NOT await. A bulk edit once put an await here and
        # the API refused to start ("SyntaxError: await outside async function"),
        # which is caught by the import-time parse on every boot.
        try:
            rows = channel_outcome_snapshot(plat)
        except Exception:
            logger.debug("channel outcome-park read failed for %s", want, exc_info=True)
            return []
        rows = [r for r in rows if _park_ref_matches(r.get("channel", ""), want)]
        if tab_norm:
            rows = [r for r in rows if str(r.get("tab") or "").lower() == tab_norm]
        return rows

    before = len(_live_rows())
    if before == 0:
        # Nothing parked: a second press, or a release that already happened.
        # Reported as a no-op with a status, not as a successful release, and not
        # as an error either - releasing twice must be safe.
        return {
            "channel": want.lstrip("@").lower(),
            "tab": tab_norm,
            "platform": plat,
            "released": 0,
            "status": "nothing_to_release",
        }

    youtube_service.release_learned_channel_outcome(want, tab_norm)
    released = max(0, before - len(_live_rows()))
    if released:
        logger.info(
            "released %d learned yt-dlp park(s) for %s%s - the next cycle asks again; "
            "a condition that still holds is re-learned",
            released, want, f"/{tab_norm}" if tab_norm else "",
        )
    return {
        "channel": want.lstrip("@").lower(),
        "tab": tab_norm,
        "platform": plat,
        "released": released,
        "status": "released" if released else "nothing_to_release",
    }
