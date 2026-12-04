"""
Preview routes — preview sessions for HLS/MP4 playback.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import asyncio
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from models.schemas import LivePreviewRequest, LiveRotateRequest, PreviewMomentVerdictRequest, PreviewQualityUpdateRequest, PreviewSeekRequest, PreviewSessionCreateRequest, PreviewSessionResponse, PreviewSessionStatusResponse, PreviewTimingRequest, PreviewWarmRequest, PreviewBatchWarmRequest, PreviewBatchWarmStatusRequest, PreviewVodWarmRequest

from deps import (
    INFO_EXECUTOR,
    LIVE_EXECUTOR,
    PANEL_EXECUTOR,
    PREVIEW_EXECUTOR,
    PREVIEW_STREAM_EXECUTOR,
)
from services.preview_service import (
    PreviewMuxPending,
    PreviewMasterUnavailable,
    PreviewProgressiveReady,
    REPLAY_HLS_MARKER,
    StalePreviewUrls,
    create_session,
    create_session_pending,
    youtube_create_inflight,
    create_live_session,
    SESSION_TTL_SEC,
    delete_session,
    open_progressive_proxy,
    open_replay_hls_proxy,
    LIVE_SEGMENT_JOIN_WAIT_SEC,
    open_segment_proxy,
    open_youtube_window_hls_proxy,
    preview_readiness,
    preview_session_kind,
    preview_session_mux_status,
    proxy_master,
    proxy_playlist,
    proxy_segment,
    refresh_youtube_preview_session,
    resolve_upstream,
    UpstreamPreviewUnavailable,
    session_active_height,
    session_quality_labels,
    session_trim_timeline,
    session_variant_heights,
    set_session_prefer_height,
    get_session,
    schedule_youtube_window_hls_mux,
    youtube_window_hls_seek_remux,
    long_vod_window_seek,
    _is_playlist_url,
    _is_rangeable_cdn_media,
    _position_in_window_hls_mux,
    _window_hls_seg0_ready,
)

from services.youtube_diag import youtube_error_response, youtube_user_message
from services.ytdlp_service import detect_platform
from services.preview_timing import log_preview_timing
# The window-HLS resource route below compares against this marker. Without the
# import the bare name raised NameError on EVERY /api/preview/hls/<sid>/resource
# request: sessions were created fine (open_ms=1428) and then every segment 502ed
# with "name WINDOW_HLS_MARKER is not defined", so the player spun forever and
# finally errored (live report 2026-10-12 04:02 local, errors.jsonl http_502 x8).
from services.preview import WINDOW_HLS_MARKER
from services import archive_db, moments, queue_policy
from services.kick_api_service import KickNotFound

logger = logging.getLogger(__name__)
router = APIRouter(tags=["preview"])


class MirroredPreviewSessionResponse(PreviewSessionResponse):
    """Preview body that says when the URL was switched to a proved mirror.

    Empty fields mean the native platform served the session. The same body is
    returned by create and by the snapshot GET, so the player label survives
    the instant-create poll.
    """

    mirrored_from: str = ""
    mirror_offset_sec: float = 0.0
    mirror_platform: str = ""
    mirror_kind: str = "vod"
    mirror_dvr_start_sec: float = 0.0
    mirror_note: str = ""

# Hard wall-clock cap for every preview session-create POST: FAIL FAST OR
# SUCCEED. Measured 2026-10-20 against a gated YouTube IP, a cold click sat in
# this handler for ~26 s (`all_fallbacks_exhausted`) before answering 503 — the
# owner sees a dead UI, and the answer was never going to be yes.
#
# 45 s was never a budget, it was an absence of one. The resolve chain keeps
# running on its executor thread after the timeout (threads cannot be killed),
# so a timed-out click still warms the cache and the client's bounded retry
# (previewPlayerUtils.createPreviewSessionWithRetry: 3 attempts, 1.2s/2.4s
# backoff, 5xx retryable) lands on a ready session instead of a spinner.
#
# The cap must still be LONGER than the real cold work, or it guarantees the
# failure it exists to bound. Measured 2026-10-21 on this box:
#   * a cold YouTube create_session takes 7.76s in isolation (backend-only,
#     never-seen video) and 10.4-13.6s through the Vite proxy in the running
#     app, where the extract race (5.5s) plus the post-race playlist/mux work
#     share one GIL with the archive daemons;
#   * a WARM create takes 0.02-0.17s.
# A 4s cap turned every cold YouTube click into a 504 (three in a row measured
# at 4.1/4.4s) and an 8s cap still cut a resolve that needed 10-13s. 15s lets
# the FIRST click succeed on a never-seen video instead of paying 504 + a
# follower wait (~25s measured) and is still nearly half the 26s dead UI that
# started this. Twitch/Kick cold creates measured 0.56-3.36s, so they are
# unaffected: a request returns as soon as the session is ready.
_PREVIEW_CREATE_HARD_TIMEOUT_SEC = max(
    1.0,
    float(os.environ.get("VODRIP_PREVIEW_CREATE_TIMEOUT_SEC", "15") or "15"),
)
# A FOLLOWER is not doing the work — it is waiting for a leader that is already
# resolving the same video (services/preview/session.py `_CREATE_INFLIGHT`), and
# its wait is bounded there by _CREATE_FOLLOW_WAIT_SEC (35s). Capping a follower
# with the leader's short budget is what made the client's own retry — sent 1.2s
# after a 504 — fail too, while the answer was being computed the whole time.
# Measured 2026-10-21: a cold YouTube click answered 504 at 8.0s, and the SAME
# video answered in 0.04s two minutes later, from the snapshot the abandoned
# resolve had filled.
_PREVIEW_CREATE_FOLLOW_TIMEOUT_SEC = max(
    _PREVIEW_CREATE_HARD_TIMEOUT_SEC,
    float(os.environ.get("VODRIP_PREVIEW_CREATE_FOLLOW_TIMEOUT_SEC", "38") or "38"),
)
# Panel reads may wait on SQLite's busy timeout and can queue behind another
# panel request. A bounded wait prevents a wedged read from holding a request
# forever; the underlying SQLite call remains bounded by its own busy timeout.
_PANEL_HARD_TIMEOUT_SEC = max(
    5.0,
    float(os.environ.get("VODRIP_PANEL_TIMEOUT_SEC", "15") or "15"),
)

# Dedicated pool for the fire-and-forget priority-transcribe bumps.
#
# NOT INFO_EXECUTOR: each bump writes to SQLite and can wait the full
# busy_timeout, so sharing the response pool let 24 pending bumps queue the
# preview response behind themselves (measured 2026-10-13; the earlier half of
# this defect was "create 16s, response 59s", recorded in the comment at
# _bump_transcribe below).
_BUMP_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="prio-bump")
# Strong refs so a Future is never collected mid-flight.
_BUMP_PENDING: set = set()

# Strong refs to in-flight backfill kicks: a Future with no reference may be
# collected before it runs, and these are deliberately NOT awaited.
_PANEL_KICKS_PENDING: set = set()


def _preview_user_message(exc: Exception, url=None) -> str:
    msg = str(exc)
    # Only wrap through YouTube diagnostics if it looks like a YouTube error
    if any(kw in msg.lower() for kw in ['youtu', 'innertube', 'player response', 'video id', 'sign in', 'age-gate']):
        return youtube_user_message(exc, preview=True, url=url)
    return msg


def _session_extract_source(session) -> str:
    if getattr(session, "platform", "") != "YouTube":
        return ""
    from services.youtube_innertube import extract_video_id
    from services.youtube_diag import last_extract_source

    vid = extract_video_id(session.vod_url) or ""
    return last_extract_source(vid)


def _preview_archive_capabilities(session) -> tuple[bool, bool]:
    """(has_transcript, has_chat) for the archived video a session maps to.

    Best-effort: an unarchived URL (or a live/master.m3u8 session) yields
    (False, False) without raising — the panel then shows empty states."""
    platform = str(getattr(session, "platform", "") or "").strip().lower()
    if platform not in archive_db.PLATFORMS:
        return False, False
    video_id = _preview_video_id(platform, getattr(session, "vod_url", "") or "")
    if not video_id:
        return False, False
    try:
        return (
            # transcript_available: own rows OR a canonical twin's rows —
            # the panel serves the twin's transcript, so the flag must say
            # the transcript exists for this video too.
            archive_db.transcript_available(platform, video_id),
            archive_db.has_chat(platform, video_id),
        )
    except Exception as exc:
        # A DB hiccup must never fail the preview session response — but the
        # badges then claim "no transcript / no chat" for a video that has both,
        # and nothing else records that. One line per failing read.
        logger.warning(
            "preview: archive badge read failed — this session reports "
            "transcript_available=False, has_chat=False for %s/%s: %s: %s",
            platform, video_id, type(exc).__name__, exc,
        )
        return False, False
def _preview_channel_language(session) -> str:
    """Stored channel language of the previewed archived video ('' = none).

    WS-3: read from videos.channel_language so the preview badge shows the
    detected channel language; non-archived previews yield ''."""
    platform = str(getattr(session, "platform", "") or "").strip().lower()
    if platform not in archive_db.PLATFORMS:
        return ""
    video_id = _preview_video_id(platform, getattr(session, "vod_url", "") or "")
    if not video_id:
        return ""
    return archive_db.video_channel_language(platform, video_id) or ""


# ARCHIVE BADGES LIVE OUTSIDE THE RESPONSE PATH.
#
# Measured 2026-11-07 (vod arm returning `NO MEDIA` for 12 s on a box whose
# archive ingest held the write lock): the create POST logged `session_created`
# and then produced NO response for the whole 12 s window, and the client's
# `await` on it never settled - so `setPreviewPlayback` never ran and
# `<video src>` stayed empty. Between that log line and the socket there are two
# stops: the executor hop and this builder, and the builder's only I/O was these
# badge reads (transcript_available is two queries, has_chat one,
# video_channel_language one) - each able to park for the full
# `busy_timeout=10s` on an archive write. `master_url`, the one field the player
# cannot start without, sat behind them.
#
# The badges are decoration. They are now read from a 30 s TTL map that a
# fire-and-forget warm fills (see `_preview_caps_warm`), so the response is pure
# attribute reads and the first open after a resolve picks the flags up.
_PREVIEW_CAPS_TTL_SEC = 30.0
_PREVIEW_CAPS_MAX = 512
_preview_caps: dict[tuple[str, str], tuple[float, bool, bool, str]] = {}
_preview_caps_lock = threading.Lock()


def _preview_caps_key(session) -> Optional[tuple[str, str]]:
    platform = str(getattr(session, "platform", "") or "").strip().lower()
    if platform not in archive_db.PLATFORMS:
        return None
    video_id = _preview_video_id(platform, getattr(session, "vod_url", "") or "")
    if not video_id:
        return None
    return (platform, video_id)


def _preview_badge_fields(session) -> tuple[bool, bool, str]:
    """(has_transcript, has_chat, channel_language) WITHOUT touching the DB."""
    key = _preview_caps_key(session)
    if key is None:
        return False, False, ""
    with _preview_caps_lock:
        hit = _preview_caps.get(key)
    if hit is None or time.monotonic() - hit[0] >= _PREVIEW_CAPS_TTL_SEC:
        return False, False, ""
    return hit[1], hit[2], hit[3]


def _preview_caps_warm(session) -> None:
    """Fill the badge map off the response path. Never raises."""
    key = _preview_caps_key(session)
    if key is None:
        return
    try:
        has_transcript, has_chat = _preview_archive_capabilities(session)
        channel_language = _preview_channel_language(session)
    except Exception as exc:  # noqa: BLE001 - a badge must never fail a preview
        # Benign skip, but it must be visible: no entry is written, so the panel
        # serves an empty badge until a later warm succeeds.
        logger.info(
            "preview: badge warm skipped — no cache entry written, this session "
            "shows empty transcript/chat/language badges: %s: %s",
            type(exc).__name__, exc,
        )
        return
    with _preview_caps_lock:
        if len(_preview_caps) > _PREVIEW_CAPS_MAX:
            _preview_caps.clear()
        _preview_caps[key] = (
            time.monotonic(), has_transcript, has_chat, channel_language,
        )


# Threshold for the "the response body waited" warning. The whole builder is a
# handful of attribute reads plus the archive DB lookups, and the measured cold
# cost is 1-9 ms — anything in the hundreds of ms is a stall, not the work.
_RESPONSE_BUILD_SLOW_MS = 200.0


def _kickoff_clip_metadata(session, url: str) -> None:
    """Fill a CLIP session's LENGTH and PLATFORM off the request path.

    Measured 2026-11-09 through this API, real Twitch clips of the channel `gaules`:
    `POST /api/preview/session` answered `duration_sec=0.0` and `platform=null` for a
    37 s clip and for a 7 s clip, while the app's own `/api/channel/clips` knew both
    durations. Nothing on the preview path ever asks the clip helpers, so the player's
    duration sync had nothing to hold and the session did not know which platform it
    was serving.

    The lookup is a network call (0.3-1 s per the helper's own docstring), so it must
    never ride the create — the create is the click, and it answers in 89-92 ms. It
    fills the session in the background instead; `GET /api/preview/session/{id}`
    reports the filled values from the next read on (that route exists precisely for
    "the resolve landed, give me the real body").
    """
    try:
        if float(getattr(session, "vod_duration", 0.0) or 0.0) > 0.5:
            return
        low = (url or "").lower().split("?")[0]
        if "/clip/" not in low and "clips.twitch.tv/" not in low and "/clips/" not in low:
            return
        from deps import INFO_EXECUTOR

        is_kick = "kick.com" in low

        def _run() -> None:
            try:
                if is_kick:
                    # The preview only needs the length. `get_clip_info_sync`
                    # also sends size_estimate to fetch the clip's HLS master
                    # (measured 771 ms 2026-11-23) for a DOWNLOAD size estimate
                    # the player never reads. `get_clip_info_api` reads the
                    # per-clip-id memo the click's resolve just filled.
                    from services.kick_api_service import get_clip_info_api as _clip_info

                    v = _clip_info(url)
                    info = {"duration": v.duration, "platform": "Kick"}
                else:
                    from services.twitch_gql_service import get_clip_info_sync as _clip_info

                    info = _clip_info(url) or {}
                try:
                    seconds = float(info.get("duration") or 0.0)
                except (TypeError, ValueError):
                    seconds = 0.0
                # THE FIELD THE API READS IS `vod_duration` (session.py:3004, and the
                # response body is built from it at preview.py:360). Writing a
                # `duration_sec` attribute instead was a phantom: Python accepted it,
                # `getattr(session, "duration_sec")` at session.py:3276 read it back, and
                # the create/snapshot bodies still answered duration 0.0 - measured
                # 2026-11-09 by driving the real app: the object held 37.0 s while
                # `GET /api/preview/session/{id}` answered `duration_sec: 0.0`.
                if seconds > 0.5 and float(getattr(session, "vod_duration", 0.0) or 0.0) <= 0.5:
                    session.vod_duration = seconds
                platform = info.get("platform")
                if platform and not getattr(session, "platform", None):
                    session.platform = platform
                logger.info(
                    "clip metadata filled sid=%s dur=%.1fs platform=%s",
                    getattr(session, "session_id", "?"), seconds, platform,
                )
            except Exception:  # noqa: BLE001 - metadata never fails a preview
                logger.debug("clip metadata lookup failed url=%s", (url or "")[:80], exc_info=True)

        INFO_EXECUTOR.submit(_run)
    except Exception:  # noqa: BLE001 - metadata never fails a preview
        logger.debug("clip metadata kickoff skipped", exc_info=True)


def _preview_session_response(
    session,
    resolve_ms: float = 0.0,
    *,
    warm_session_used: bool = False,
) -> MirroredPreviewSessionResponse:
    master = f"/api/preview/hls/{session.session_id}/master.m3u8"
    if session.kind == "progressive":
        playback = f"/api/preview/hls/{session.session_id}/stream.mp4"
    else:
        playback = master
    # THE CLICK'S BODY MUST NEVER WAIT ON THE ARCHIVE DB.
    #
    # Measured 2026-11-07 (vod arm, `NO MEDIA` for 12 s with the session
    # created and its playlist prewarmed): the POST answered `session_created`
    # on the server and the client never received it. Between that log line and
    # the response there are only two stops — this executor hop and THIS
    # function — and this function's only I/O is the archive lookups below
    # (transcript_available is two queries, has_chat one, video_channel_language
    # one), on a box where an archive ingest burst holds the DB write lock and
    # `busy_timeout` is 10 s (archive_db.py: `_ensure_schema_ready` documents
    # /master.m3u8 requests answering in EXACTLY 10004 ms for that reason).
    # The three reads are badge data; `master_url` — the one field the player
    # cannot start without — came AFTER them. Timing them makes the next stall
    # name its own section instead of looking like a dead server.
    has_transcript, has_chat, channel_language = _preview_badge_fields(session)
    # ONE readiness pass for the same three booleans: asked separately they
    # read window.m3u8 3x and .mux_start 2x per session response (measured
    # 2026-11-26).
    _ready = preview_readiness(session)
    return MirroredPreviewSessionResponse(
        session_id=session.session_id,
        master_url=master,
        playback_url=playback,
        kind=session.kind,
        variant_heights=session_variant_heights(session),
        quality_labels=session_quality_labels(session),
        active_height=session_active_height(session),
        extract_source=_session_extract_source(session),
        mux_ready=_ready[0],
        playlist_ready=_ready[1],
        segment_buffer_ready=_ready[2],
        trim_timeline=session_trim_timeline(session),
        duration_sec=float(getattr(session, "vod_duration", 0) or 0),
        window_hls_mux_start=float(getattr(session, "window_hls_mux_start", 0) or 0),
        window_hls_mux_end=float(getattr(session, "window_hls_mux_end", 0) or 0),
        cached_progressive=bool(
            getattr(session, "cached_progressive_path", None)
            and session.kind == "progressive"
        ),
        is_live=bool(getattr(session, "is_live", False)),
        growing_vod=bool(getattr(session, "growing_vod", False)),
        anonymous=bool(getattr(session, "anonymous", False)),
        archive_url=getattr(session, "archive_entry_url", None) or "",
        archive_duration=float(getattr(session, "archive_duration", 0) or 0),
        has_transcript=has_transcript,
        has_chat=has_chat,
        channel_language=channel_language,
        resolve_ms=resolve_ms,
        resolving=bool(getattr(session, "resolving", False)),
        resolve_error=_resolve_error_and_evict_stale_live_badge(session),
        mirrored_from=str(getattr(session, "mirrored_from", "") or ""),
        mirror_offset_sec=float(getattr(session, "mirror_offset_sec", 0.0) or 0.0),
        mirror_platform=str(getattr(session, "mirror_platform", "") or ""),
        mirror_kind=str(getattr(session, "mirror_kind", "vod") or "vod"),
        mirror_dvr_start_sec=float(getattr(session, "dvr_start_sec", 0.0) or 0.0),
        mirror_note=str(getattr(session, "mirror_note", "") or ""),
        warm_session_used=warm_session_used,
    )

def _resolve_error_and_evict_stale_live_badge(session) -> str:
    """The session's resolve error, and the live badge it refutes.

    Measured 2026-11-15 on the owner's tab: the strip painted a LIVE tile for
    `lubumr` from a `_LIVE_STATUS_CACHE` entry still inside its 600 s
    max-stale window. The channel had gone offline; the click paid the whole
    upstream resolve before `/status` answered
    `ERROR: [twitch:stream] lubumr: The channel is not currently live`, i.e.
    30 s of spinner for a fact `GET /api/live/twitch?login=lubumr` had answered
    in 464 ms.

    A resolve error is better evidence than the cached badge — it came from the
    platform, after the stream ended. Rewriting the cache here makes the next
    strip poll drop the tile, so the next person does not click a dead row.
    Best-effort by construction: a badge fix must never fail a status read.
    """
    err = str(getattr(session, "resolve_error", "") or "")
    if err and bool(getattr(session, "is_live", False)):
        try:
            from routers.live import invalidate_live_status_for_url

            invalidate_live_status_for_url(
                str(getattr(session, "master_url", "") or getattr(session, "vod_url", "")),
                err,
            )
        except Exception:  # noqa: BLE001 - never fail a status read
            logger.debug("live badge invalidation skipped", exc_info=True)
    return err


def _parse_prefer_height_query(request: Request) -> Optional[int]:
    raw = request.query_params.get("prefer_height")
    if not raw:
        return None
    try:
        height = int(raw)
    except ValueError:
        return None
    return height if height > 0 else None


# 20_000 was the default AND the ceiling, so a caller that named no limit pulled
# 20 000 rows per timeline. Measured 2026-10-15 on shipped v1.0.60 with six live
# previews: six of these in flight, 29-42 s each, holding every browser
# connection slot so no preview ever reached playable. The client now asks for
# 2_000 and the default matches it; the CEILING stays 20_000 so an explicit ask
# for a dense archive is still honoured.
_PANEL_LIMIT_DEFAULT = 2_000
_PANEL_LIMIT_MAX = 20_000
_PANEL_AUDIO_EVENTS_MAX = 20_000
_PANEL_VIDEO_ID_MAX = 256

# One live create in flight per (platform, url, vod_url) - see preview_live().
# A click arrives here as three identical POSTs; the other two join this future
# instead of running the upstream resolution again.
_LIVE_CREATE_INFLIGHT: dict[str, "asyncio.Future"] = {}

# PANEL POLL MEMO. The preview panel is a pushed payload polled on a timer
# (`PANEL_POLL_MS = 2500` in src/components/PreviewChatPanel.tsx) for as long as
# a preview is open, and every arrival re-ran four archive reads in
# `_preview_panel_sync`. MEASURED 2026-11-22 15:10:47-15:11:46: the SAME key
# (`twitch/2936467645?limit=2000&offset_sec=0`) arrived 25 times in 59 s, while
# the API server was billed 6 362 IO ops/s and the watcher attributed a
# sustained H: read pressure to it (`dm-08c633c466a880371f22`).
#
# The TTL must EXCEED one poll interval, or every poll expires the entry it
# just wrote. MEASURED 2026-11-26: at 2.0 s against `PANEL_POLL_MS = 2500`
# (`src/components/PreviewChatPanel.tsx:188`) a second identical poll arriving
# 2 500 ms later re-ran all seven archive reads — the memo never hit once
# (`tests/test_poll_cost_bounds.py::test_panel_memo_survives_one_client_poll`).
# 3 s = 1.2 x the cadence, so consecutive polls hit and a seek (`offset_sec`)
# or another video still never reads a stale payload: every query-changing
# input is in the key. A backfill that is RUNNING is never memoized at all
# (below), so the progress bar is never frozen by this window.
_PANEL_MEMO_TTL_SEC = 3.0
_PANEL_MEMO_MAX = 64
# A count cap is not a ceiling. MEASURED 2026-11-28 on the live API: 21 distinct
# panel windows pulled 6.0 MB of JSON and left +49.9 MB of private bytes, because
# parsed dicts/lists retain ~8x the JSON; within one family the payloads differ 4x
# (moments 0.08 MB, panel 0.07-0.29 MB), and `limit` is clamped at 20 000 rows, so
# ONE key can carry a multi-MB payload. 64 entries therefore bounded nothing in
# bytes, and `clear()` on a full memo threw away the entries the next poll asks
# for again. The budget is the unit that grows; charged bytes are ~1/8 of what
# the process retains, so 16 MiB is a ~130 MB retention ceiling. A payload that
# alone exceeds the budget is served but never stored.
_PANEL_MEMO_MAX_BYTES = 16 * 1024 * 1024
_PANEL_MEMO_BYTES = 0
_PANEL_MEMO: dict[tuple, tuple[float, dict, int]] = {}
_PANEL_MEMO_LOCK = threading.Lock()


def _payload_bytes(payload: dict) -> int:
    """Cheap, monotone estimate of what a payload retains.

    `repr` renders the containers once (~1 ms for a 0.3 MB payload, against the
    93-411 ms archive query it caches) and grows with the content, which is all
    an eviction budget needs - it is not a claim about RSS.
    """
    try:
        return len(repr(payload))
    except (TypeError, ValueError, RecursionError):
        # A payload that cannot be rendered is served but never stored.
        return _PANEL_MEMO_MAX_BYTES + 1


def _panel_memo_get(key: tuple, ttl: float = _PANEL_MEMO_TTL_SEC) -> Optional[dict]:
    global _PANEL_MEMO_BYTES
    now = time.monotonic()
    with _PANEL_MEMO_LOCK:
        hit = _PANEL_MEMO.get(key)
        if hit is None:
            return None
        if now - hit[0] > ttl:
            _PANEL_MEMO.pop(key, None)
            _PANEL_MEMO_BYTES -= hit[2]
            return None
        return hit[1]


def _panel_memo_put(key: tuple, payload: dict, ttl: float = _PANEL_MEMO_TTL_SEC) -> None:
    global _PANEL_MEMO_BYTES
    size = _payload_bytes(payload)
    now = time.monotonic()
    with _PANEL_MEMO_LOCK:
        # Expired entries cannot be served again; they free budget first.
        for k in [k for k, (ts, _, _) in _PANEL_MEMO.items() if now - ts > ttl]:
            _PANEL_MEMO_BYTES -= _PANEL_MEMO.pop(k)[2]
        if size > _PANEL_MEMO_MAX_BYTES:
            return
        # Oldest first, never `clear()`: the newest entry is the one a poll is
        # about to ask for, and the oldest is the one it has moved past.
        while _PANEL_MEMO and (
            len(_PANEL_MEMO) >= _PANEL_MEMO_MAX
            or _PANEL_MEMO_BYTES + size > _PANEL_MEMO_MAX_BYTES
        ):
            oldest = min(_PANEL_MEMO, key=lambda k: _PANEL_MEMO[k][0])
            _PANEL_MEMO_BYTES -= _PANEL_MEMO.pop(oldest)[2]
        previous = _PANEL_MEMO.pop(key, None)
        if previous is not None:
            _PANEL_MEMO_BYTES -= previous[2]
        _PANEL_MEMO[key] = (now, payload, size)
        _PANEL_MEMO_BYTES += size


# MOMENTS MEMO. The cut panel is a click, not a poll, so it reuses the memo
# above with its own window: the detector is MEASURED at 9.8 s on an 11 h
# cellbit broadcast (112 825 chat rows -> 40 433 bins; 5.1 s in `build_bins`,
# 2.4 s in `score_bins`, 1.7 s in 242 605 `statistics.median` calls), and the
# `/dropped` replay costs another 3.5 s over the same rows. 30 s is short
# enough that a live broadcast's growing chat is not frozen for the operator
# and long enough that opening the panel, then asking what it dropped, pays
# nothing twice. Every input that changes the answer is in the key.
def _panel_memo_reset() -> None:
    """Drop every entry and zero the byte accounting (tests and diagnostics).

    Clearing `_PANEL_MEMO` alone leaves `_PANEL_MEMO_BYTES` describing entries
    that no longer exist, so the next `put` evicts against a phantom total.
    """
    global _PANEL_MEMO_BYTES
    with _PANEL_MEMO_LOCK:
        _PANEL_MEMO.clear()
        _PANEL_MEMO_BYTES = 0


_MOMENTS_MEMO_TTL_SEC = 30.0


def _moments_memo(route: str, platform: str, video_id: str, duration_sec: Optional[float], compute):
    """Run `compute` at most once per (route, broadcast, duration) per window."""
    key = ("moments", route, platform, video_id, duration_sec)
    hit = _panel_memo_get(key, _MOMENTS_MEMO_TTL_SEC)
    if hit is not None:
        return hit
    payload = compute()
    _panel_memo_put(key, payload, _MOMENTS_MEMO_TTL_SEC)
    return payload


def _moments_degraded(exc: moments.DetectorFault) -> HTTPException:
    """A detector failure is an error naming its stage, never an empty answer."""
    return HTTPException(
        status_code=500,
        detail={"degraded": {"stage": exc.stage, "reason": exc.reason}},
    )


def _preview_panel_sync(
    platform: str,
    video_id: str,
    limit: int,
    offset_sec: Optional[float],
) -> dict:
    """Build the panel payload off the FastAPI event loop.

    Synchronous status and archive reads stay together to preserve the
    existing ordering and error seams while preventing a busy archive write
    from starving health probes. Payload rows are explicitly capped so a
    single request cannot materialize an unbounded timeline or event list.
    """
    memo_key = (platform, video_id, limit, offset_sec)
    memoized = _panel_memo_get(memo_key)
    if memoized is not None:
        return dict(memoized)
    # THE STATIC HALF IS MEMOIZED EVEN WHILE A BACKFILL RUNS. `transcript`,
    # `events` and `has_transcript` do not move with chat: a running backfill
    # only appends chat rows, yet the poll re-read the audio-event list (up to
    # `_PANEL_AUDIO_EVENTS_MAX = 20 000` rows) and the offsets every 2 500 ms.
    # MEASURED 2026-11-26: three static reads per running poll. The chat half
    # (`chat`, `has_chat`, `total_rows`, `backfill*`) stays live every time.
    static_key = ("static", platform, video_id, limit)
    static = _panel_memo_get(static_key)
    backfill, backfill_progress = "idle", 0.0
    if platform == "twitch":
        try:
            from routers.archive import preview_backfill_status

            backfill, backfill_progress = preview_backfill_status(platform, video_id)
        except Exception:
            logger.debug("preview backfill status failed", exc_info=True)
    if backfill == "running":
        chat, total_rows = archive_db.chat_slice_for(platform, video_id, offset_sec)
    else:
        chat = archive_db.chat_for(platform, video_id, limit)
        # `chat_for` is LIMITed, so a page shorter than the cap IS the whole
        # timeline: the COUNT(*) over this video's index (22.6 ms measured on
        # the densest archive video, 323 180 rows) is only needed when the page
        # is full and `chat_truncated`/`total_rows` have something to report.
        total_rows = (
            len(chat)
            if len(chat) < limit
            else archive_db.count_messages(platform, video_id)
        )
    # A RUNNING BACKFILL IS NEVER MEMOIZED: its whole purpose is that the next
    # poll shows it advanced (`backfill_progress`), and the client polls
    # exactly to watch that number move. Its STATIC half is memoized above,
    # which is what the poll stops re-reading at 2 500 ms.
    if static is None:
        static = {
            "transcript": archive_db.transcript_offsets(platform, video_id, limit),
            "events": [
                {
                    "offset_sec": r["start_sec"],
                    "end_sec": r["end_sec"],
                    "event": r["event"],
                    "score": r["score"],
                }
                for r in archive_db.audio_events_for(
                    platform, video_id, limit=_PANEL_AUDIO_EVENTS_MAX
                )
            ],
            "has_transcript": archive_db.transcript_available(platform, video_id),
        }
        _panel_memo_put(static_key, static)
    payload = {
        "transcript": static["transcript"],
        "chat": chat,
        "events": static["events"],
        "has_transcript": static["has_transcript"],
        # LIVE, never memoized: `has_chat` flips false->true the moment the
        # chat backfill writes its first row, and the client renders the
        # timeline off it.
        "has_chat": archive_db.has_chat(platform, video_id),
        "backfill": backfill,
        "backfill_progress": backfill_progress,
        "total_rows": total_rows,
        "chat_truncated": len(chat) < total_rows,
    }
    if backfill != "running":
        _panel_memo_put(memo_key, payload)
    return payload


@router.get("/api/preview/panel/{platform}/{video_id}")
async def preview_panel(
    platform: str,
    video_id: str,
    limit: int = Query(_PANEL_LIMIT_DEFAULT, ge=1, le=_PANEL_LIMIT_MAX),
    offset_sec: Optional[float] = Query(None, ge=0),
):
    """Time-ordered transcript + chat + acoustic-event rows for one archived
    video, plus a Twitch-chat backfill status envelope.

    The response is bounded by ``_PANEL_LIMIT_MAX`` rows per timeline and
    ``_PANEL_AUDIO_EVENTS_MAX`` acoustic events. Twitch backfill guards and
    panel archive reads both run in PANEL_EXECUTOR; only coroutine submission
    returns to the request loop.
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    # FastAPI enforces this through Query(), while direct coroutine callers
    # (tests and internal code) need the same hard payload ceiling.
    limit = max(1, min(limit, _PANEL_LIMIT_MAX))
    loop = asyncio.get_running_loop()
    if p == "twitch":
        # kick_preview_backfill performs synchronous DB guards before it can
        # schedule its coroutine. Keep those reads off the event loop, then
        # submit the coroutine safely back to this loop from the worker.
        try:
            from routers.archive import kick_preview_backfill

            # FIRE AND FORGET. This is a KICK - it starts a background chat
            # backfill; the panel payload does not contain its result.
            #
            # Measured 2026-10-13: it was AWAITED under a 15 s timeout, and the
            # UI polls this endpoint continuously. Four concurrent panel requests
            # therefore parked all four PANEL_EXECUTOR workers for up to 15 s each,
            # every later poll queued behind them, and the log showed the exact
            # sequence "preview chat backfill kick timed out for twitch/2792122816
            # after 15.0s" immediately followed by ECONNRESET and then ECONNREFUSED
            # - the API dying on top of a preview that had already opened
            # successfully (click->open 416 ms, server_ms 1844).
            #
            # Awaiting a side effect on the request path is the same defect as the
            # awaited mark_channel_priority that made the channel fetch take 280 s.
            kick_future = loop.run_in_executor(
                PANEL_EXECUTOR,
                lambda: kick_preview_backfill(
                    p, video_id, offset_sec=offset_sec, loop=loop
                ),
            )
            # Keep a strong reference so the Future is not collected mid-flight,
            # and log a failure without ever blocking the panel response on it.
            _PANEL_KICKS_PENDING.add(kick_future)
            kick_future.add_done_callback(_PANEL_KICKS_PENDING.discard)
        except Exception:
            logger.debug("preview chat backfill kick failed", exc_info=True)
    panel_future = loop.run_in_executor(
        PANEL_EXECUTOR,
        lambda: _preview_panel_sync(p, video_id, limit, offset_sec),
    )
    try:
        return await asyncio.wait_for(
            panel_future, timeout=_PANEL_HARD_TIMEOUT_SEC
        )
    except asyncio.TimeoutError as exc:
        logger.warning(
            "preview panel timed out for %s/%s after %.1fs",
            p,
            video_id,
            _PANEL_HARD_TIMEOUT_SEC,
        )
        raise HTTPException(
            status_code=504,
            detail="Preview panel timed out — try again.",
        ) from exc


@router.post("/api/preview/warm")
async def preview_warm(req: PreviewWarmRequest):
    """Fire-and-forget InnerTube/yt-dlp cache warm — safe on hover or URL paste.

    When ``full_mux=True`` the backend additionally schedules a background
    full-VOD mux so the first preview open is served from cache (instant).
    """
    url = (req.url or "").strip()
    if not url:
        return {"warmed": False, "reason": "empty", "session_available": False}
    from services.ytdlp_service import detect_platform
    # THE FLAG DESCRIBES THE DISK, NOT THE PLATFORM. It used to be hardcoded
    # False for every non-YouTube row, which is what kept a warm Kick/Twitch
    # click on the POST lane: the client caches this answer from the hover warm
    # and uses it to choose the one request the click pays. A head on disk now
    # answers True there too (the GET builds the same session from it).
    from services.preview.session import warm_session_available

    _avail = warm_session_available(url, 360)
    plat_name = detect_platform(url)
    # A CLIP'S CLICK IS ITS RESOLVE (measured 2026-11-12, §79). Cold clip click
    # through this API: create 166 ms, then the master request waited 3 281 ms on
    # the resolve and answered 503, and the gate's browser arm recorded
    # `playing 4 852 ms`. The SAME clip clicked again (GQL cache warm): create
    # 15 ms, first media bytes 154 ms, `progressive` immediately. The resolve
    # itself is 1 832 ms cold / 345 ms warm, so the hover is the whole fix: clips
    # are immutable, and `_resolved_stream_cache` already keys them by slug.
    from services.ytdlp_service import is_clip_url

    if plat_name in ("Twitch", "Kick") and is_clip_url(url):
        from deps import INFO_EXECUTOR

        def _warm_clip() -> None:
            try:
                from services.preview.session import resolve_stream_info

                resolved = resolve_stream_info(
                    url,
                    prefer_height=int(req.prefer_height or 720),
                    priority="background",
                )
                # THE HEAD IS THE OTHER HALF, AND THE HOVER PAID ONLY THE RESOLVE.
                # Measured 2026-11-15 on the owner's tab: the falsifier's own four
                # clips answered 348-644 ms WITH a head on disk and 3 439-3 443 ms
                # without one — the difference is the `ready` wait, not the
                # resolve. `warm_refresher._capture_clip` proved the head lands in
                # ~1 s (`head=True`, 6 of 6), and this is the same call at the
                # moment the grid shows the row, so the click that follows has
                # local bytes instead of a fresh variant fetch.
                try:
                    from services.preview.vod_head import warm_vod_head_blocking

                    warm_vod_head_blocking(
                        url, 360, detect_platform(url), resolved=resolved,
                    )
                except Exception:  # noqa: BLE001 - the head is the optional half
                    logger.debug("clip hover head failed url=%s", url[:80], exc_info=True)
            except Exception:  # noqa: BLE001 - a warm never fails a hover
                logger.debug("clip hover warm failed url=%s", url[:80], exc_info=True)

        try:
            INFO_EXECUTOR.submit(_warm_clip)
            return {"warmed": True, "reason": "clip", "session_available": _avail}
        except Exception:  # noqa: BLE001 - pool shut down: answer the disk fact only
            logger.debug("clip hover warm not queued", exc_info=True)
            return {"warmed": False, "reason": "pool", "session_available": _avail}
    if detect_platform(url) != "YouTube":
        # A NON-YOUTUBE VOD ROW IS WARMABLE, AND REFUSING IT IS WHAT LEFT 46 OF
        # THE OWNER'S TOP-8 ROWS COLD. Measured 2026-11-15: `POST /api/preview/warm`
        # on `twitch.tv/videos/2864639085` answered `{warmed: false, reason:
        # "not_youtube"}` in 16 ms while the same row's `warm/status` said
        # `bytes: 0`, and the top-8 census over 48 channels read 478/524 (91.2 %)
        # with 50 of the 73 misses reporting `ready=false mode=None` — i.e. never
        # warmed, not "still warming". Twitch and Kick VOD rows are exactly the
        # rows the grid shows, so a warm that only serves clips and YouTube can
        # never satisfy "the top 8 of every channel is warm".
        #
        # The head is the SAME generic one the clip branch uses: vod_head keys by
        # `(platform, video_id)` and `_warm_progressive` writes `index + 6 s` for
        # both platforms, which is the 5-8 s the owner asked for. Nothing here is
        # platform-specific, so the guard was the only thing in the way.
        if plat_name in ("Twitch", "Kick"):
            # THE HOVER IS A GESTURE, SO IT GOES ON THE GESTURE POOL. Measured
            # 2026-11-15: `POST /api/preview/warm` answered `{warmed: true, reason:
            # "vod"}` for two `nobru` rows and NEITHER had a byte on disk 60 s
            # later, while the API log showed a continuous stream of
            # `YouTube session snapshot ready` — the job was fine, it was QUEUED
            # behind a startup wave on `INFO_EXECUTOR` (24 workers, shared with
            # every channel extraction). `GESTURE_WARM_EXECUTOR` exists for
            # exactly this (deps.py: "user-intent warms... a 50+ job startup storm
            # can never make a gesture warm wait minutes").
            from deps import GESTURE_WARM_EXECUTOR

            def _warm_vod() -> None:
                try:
                    from services.preview.vod_head import warm_vod_head_blocking

                    warm_vod_head_blocking(url, 360, plat_name)
                except Exception:  # noqa: BLE001 - a warm never fails a hover
                    logger.debug("vod hover warm failed url=%s", url[:80], exc_info=True)

            try:
                GESTURE_WARM_EXECUTOR.submit(_warm_vod)
                return {"warmed": True, "reason": "vod", "session_available": _avail}
            except Exception:  # noqa: BLE001 - pool shut down: answer the disk fact only
                logger.debug("vod hover warm not queued", exc_info=True)
                return {"warmed": False, "reason": "pool", "session_available": _avail}
        return {"warmed": False, "reason": "not_youtube", "session_available": _avail}
    # THE ROW'S WARM SUMMARY CARRIES THE DISK-LANE FACT. The client already
    # posts this on hover (mouseenter) and caches the answer, so its click can
    # decide WITHOUT another round trip: false means the click takes the one
    # unchanged POST, true means the disk lane is worth the GET. Answered on
    # every branch - including the gate refusal below - because the flag
    # describes the DISK, not whether this particular warm ran.
    from deps import settings_mgr
    opts = settings_mgr.get()

    from services.preview_service import (
        kickoff_youtube_warm,
        kickoff_youtube_full_mux_warm,
    )

    # Plain hover warm resolves at the YouTube fast-start height (360) so the
    # warmed resolved-stream cache matches what create_session will read by
    # default for progressive previews. The full_mux warm below uses the client
    # height (typically 720) for its own mux/cache path.
    from services.yt_gate import gate_remaining_sec, youtube_gate_active

    if youtube_gate_active():
        # Same lie as the batch had (measured 2026-11-09): with the bot-gate
        # armed the job is skipped inside the executor, so answering `warmed`
        # claims a warm that will never run. Say the fact and let the caller
        # retry later instead of trusting a warm that is not there.
        return {
            "warmed": False,
            "reason": "gate",
            "retry_in": round(gate_remaining_sec(), 1),
            "session_available": _avail,
        }
    kickoff_youtube_warm(
        url,
        cookies_file=opts.youtube_cookies_file or None,
        prefer_height=360,
    )
    if req.full_mux:
        kickoff_youtube_full_mux_warm(
            url,
            cookies_file=opts.youtube_cookies_file or None,
            prefer_height=req.prefer_height or 720,
        )
    return {"warmed": True, "session_available": _avail}


# WARM-BATCH COALESCER.
#
# Measured 2026-10-27: the same YouTube video was extracted twice inside one
# minute ("extract ok video=4i1_y-NtSR4" at 22:30:06 and 22:31:32, and again for
# kiLLn9dLvEc, h6qFr3R0gVw, paD4IhhHzvw, ...) while the Channels grid was simply
# open. Every one of those is an InnerTube race on the app's own thread pool, and
# on a box already at 274 ms disk latency they are what starves the event loop
# for 12 s at a time - which the listener watchdog then read as death and killed
# the server over (see runs/TC-20261027-preview-3s.md §41).
#
# The client cannot fully prevent this (a tab reopen, a second tab, a settings
# save each re-post the same list), so the endpoint coalesces: a URL that was
# queued for a warm inside _WARM_REPEAT_WINDOW_SEC is dropped instead of queued
# again. This is a DEDUPE, not a cache - it never decides whether a video can
# play, only whether to spend another extract on it right now.
_WARM_REPEAT_WINDOW_SEC = 90.0
_warm_recent: dict[str, float] = {}
_warm_recent_lock = threading.Lock()


def _warm_coalesce(urls: list[str]) -> tuple[list[str], int]:
    """Drop URLs warmed inside the window. Returns (kept, dropped_count)."""
    now = time.monotonic()
    kept: list[str] = []
    dropped = 0
    with _warm_recent_lock:
        # Prune expired entries on every call: the map is bounded by the window
        # (<= a few hundred keys), so this is a cheap scan and it keeps memory
        # proportional to CURRENT traffic instead of to traffic ever seen.
        for k, ts in list(_warm_recent.items()):
            if (now - ts) >= _WARM_REPEAT_WINDOW_SEC:
                _warm_recent.pop(k, None)
        for u in urls:
            key = u.split("&t=")[0].strip()
            seen = _warm_recent.get(key)
            if seen is not None and (now - seen) < _WARM_REPEAT_WINDOW_SEC:
                dropped += 1
                continue
            _warm_recent[key] = now
            kept.append(u)
        # Bound the map: 90 s of traffic cannot grow this without a storm, and a
        # storm must not become a leak.
        if len(_warm_recent) > 512:
            for k, ts in list(_warm_recent.items()):
                if (now - ts) >= _WARM_REPEAT_WINDOW_SEC:
                    _warm_recent.pop(k, None)
    return kept, dropped


# KICK WAVE SLOT — ONE Kick capture at a time.
#
# The hover refusal below is about COST, and what it protects is a mouse
# crossing a grid, not the Kick platform: the owner's order covers every
# platform, and the thing it describes is a channel OPEN — the person asked for
# that channel's last 8 rows, on Kick too. So the distinction is INTENT
# (`PreviewVodWarmRequest.wave`), and what survives it is a bound instead of a
# refusal.
#
# The bound is measured, not wished:
#   * one Kick capture, cold, off the governor's sleep path:
#       resolve (one JSON GET to kick.com/api/v1/video/{id})  390-422 ms
#       head   (lowest rendition, first 10 s on disk)        1 562 ms
#       bytes  360 208 B head (+ the ~187 KB media playlist)
#     measured 2026-11-08 with tmp/measure_kick_capture.py.
#   * THROUGH this route the same capture read 22 812 ms, of which 21 781 ms was
#     the resolve — and that is the governor, not Kick: this box has primed
#     Kick's learned ceiling to its floor (`rate_budget: primed ceilings from
#     history: {'kick': 4.0}`), so the AUTO pool is 0.70 x 4 = 2.8 rpm, i.e. one
#     token every ~21 s, and `_governor_admit` sleeps up to MAX_AUTO_WAIT_S (30 s)
#     instead of failing. So a wave of 8 Kick rows costs ~3 min of waiting,
#     serially, with no extra throttle invented here.
#   * kick_gate freezes ALL Kick egress for VODRIP_KICK_GATE_FREEZE_SEC (1800)
#     after _GATE_TRIP_COUNT (3) CONSECUTIVE classified events. That is not a
#     slow warm, it is the owner's whole Kick surface dead for 30 minutes, and
#     this app's own log shows it firing live ("Kick requests frozen for 39s").
#     Eight CONCURRENT resolves is precisely how three 429s in a row happen, so
#     concurrency is the thing to bound even though the rate is already paced.
#
# So: one slot, held across the WHOLE capture (resolve AND head on disk), and a
# queue depth named rather than unbounded.
#
# THE ORDER IS PART OF THE BOUND (2026-11-08). A plain lock gave the lane no
# order at all: the channel just opened queued behind whatever the background
# sweep had already admitted (`ch_mst3y6nj`: 8 Kick URLs accepted, `skipped: []`,
# and 0 new heads in 480 s while the same channel's Twitch half finished in
# seconds). So the lane is now ONE ordered deque drained by ONE worker, and a
# channel OPEN (`wave=True`) is inserted at the FRONT: the rows the person is
# looking at run before the sweep's. A full lane does not refuse the open — it
# evicts the queued rows furthest from running, and those come back to the route
# named in `skipped` (the client re-offers them, it never writes them off as
# warmed).
_KICK_WAVE_SLOT = threading.Lock()
_KICK_WAVE_MAX_PENDING = 8  # one channel, 8 rows: the wave's own size
_KICK_WAVE_HEAD_WAIT_SEC = 90.0
# A frozen gate is Kick answering "not now" (`services.kick_gate`), not the
# row's fault. Measured 2026-11-08 12:29:45: the sweep's own 403s had frozen
# Kick, every wave row admitted after that died on arrival in the same
# millisecond, and the batch still answered `{"kick": 4}`. The wave now waits
# the cooldown out, bounded.
_KICK_WAVE_GATE_WAIT_SEC = 120.0
_kick_wave_pending = 0
_kick_wave_pending_lock = threading.Lock()
_kick_wave_queue: "deque[Tuple[str, int]]" = deque()
_kick_wave_worker: Optional[threading.Thread] = None


def _wait_kick_gate(deadline: float) -> bool:
    """True when Kick egress is allowed again; False when `deadline` passed first.

    A freeze that outlasts what this row is worth fails immediately instead of
    sleeping the whole budget: `kick_gate`'s 30 min form would otherwise wedge
    the lane for one wait per queued row (8 x 2 min) while warming nothing.
    """
    from services import kick_gate

    if not kick_gate.kick_gate_active():
        return True
    if kick_gate.gate_remaining_sec() > max(0.0, deadline - time.monotonic()):
        return False
    while kick_gate.kick_gate_active():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def _kick_capture(url: str, height: int) -> None:
    """Resolve + head for ONE Kick VOD. Runs on the slot. Never raises."""
    from services.user_activity import mark_user_activity

    # The stamp is what makes the background sweep stand down for the wave
    # (`warm_refresher._nap` / `wait_until_idle`). This lane is wave-only: a
    # hover is refused before it can reach here (see `preview_warm_vod`).
    mark_user_activity()
    started = time.monotonic()
    gate_deadline = started + _KICK_WAVE_GATE_WAIT_SEC
    try:
        from services.kick_api_service import KickGateError, resolve_kick_stream_api
        from services.preview.vod_head import kickoff_vod_head_warm, vod_head_status

        info = None
        for attempt in (1, 2):
            if not _wait_kick_gate(gate_deadline):
                from services import kick_gate

                logger.info(
                    "kick wave warm: Kick gate still frozen (%.0fs left), dropped %s",
                    kick_gate.gate_remaining_sec(),
                    url[:80],
                )
                return
            try:
                # ON-DEMAND, not background: this row exists because someone
                # opened the channel, so it draws `rate_budget`'s USER
                # reservation (never made to wait) instead of the AUTO pool the
                # sweep is spending. Same origin the click path uses
                # (`services/preview/session.py`).
                info = resolve_kick_stream_api(url, origin="user")
                break
            except KickGateError:
                # The gate tripped between the check and the request: one retry
                # on the same deadline, so a cooldown does not eat the row.
                if attempt == 2:
                    raise
        if not info.m3u8_url:
            logger.info("kick wave warm: no HLS source for %s", url[:80])
            return
        resolve_ms = int((time.monotonic() - started) * 1000)
        headers = {"referer": info.url or url, "origin": "https://kick.com"}
        kickoff_vod_head_warm(
            url,
            height,
            "Kick",
            resolved=(info.m3u8_url, headers, "Kick", [], "hls"),
        )
        # Hold the slot until the head is ON DISK — the fetch is the part the
        # next row must not overlap with. `vod_head_status` is the disk-only
        # instrument (a stat and a small JSON read, no network), so waiting on
        # it spends nothing but the slot this thread already holds.
        deadline = started + _KICK_WAVE_HEAD_WAIT_SEC
        while time.monotonic() < deadline:
            st = vod_head_status(url, "Kick")
            if st.get("ready") or st.get("reason") == "budget":
                logger.info(
                    "kick wave warm: head done %s bytes=%d total_ms=%d resolve_ms=%d",
                    url[:80],
                    int(st.get("bytes") or 0),
                    int((time.monotonic() - started) * 1000),
                    resolve_ms,
                )
                return
            time.sleep(0.25)
        logger.info(
            "kick wave warm: head still pending after %.0fs for %s",
            _KICK_WAVE_HEAD_WAIT_SEC,
            url[:80],
        )
    except Exception as exc:  # noqa: BLE001 - a warm must never raise
        logger.info("kick wave warm: failed %s (%s)", url[:80], exc)


def _kick_wave_drain() -> None:
    """Drain the lane in order, one capture at a time. Exits when it is empty."""
    global _kick_wave_pending, _kick_wave_worker
    while True:
        with _kick_wave_pending_lock:
            if not _kick_wave_queue:
                _kick_wave_worker = None
                return
            url, height = _kick_wave_queue.popleft()
        try:
            with _KICK_WAVE_SLOT:
                _kick_capture(url, height)
        except Exception:  # noqa: BLE001 - one bad row must not kill the lane
            logger.debug("kick wave warm: drain swallowed", exc_info=True)
        finally:
            with _kick_wave_pending_lock:
                _kick_wave_pending -= 1


def _kick_wave_admit(urls: List[str], height: int, *, wave: bool) -> List[str]:
    """Queue Kick captures on the single lane; return the URLs it refused.

    `wave=True` is a channel OPEN: the block goes to the FRONT of the lane and
    preempts (evicts) the queued rows furthest from running when the lane is
    full, because a bound the background sweep can hold forever is the starvation
    this lane exists to stop. Every eviction is returned, so the caller names it
    in `skipped` instead of counting it as warmed.

    A gate freeze longer than this lane is willing to wait (`kick_gate`'s 30 min
    form, which is what three consecutive 403s buy) refuses on arrival: queueing
    through it would wedge the lane for one capture-timeout per row and still
    warm nothing, and the client's `skipped` is the honest, retryable answer.
    """
    global _kick_wave_pending, _kick_wave_worker

    wanted = [(u, height) for u in urls if u]
    if not wanted:
        return []
    from services import kick_gate

    if kick_gate.kick_gate_active() and kick_gate.gate_remaining_sec() > _KICK_WAVE_GATE_WAIT_SEC:
        logger.info(
            "kick wave lane: Kick gate frozen %.0fs — %d URL(s) refused, not queued",
            kick_gate.gate_remaining_sec(),
            len(wanted),
        )
        return [u for u, _ in wanted]
    refused: List[str] = []
    worker: Optional[threading.Thread] = None
    with _kick_wave_pending_lock:
        if wave:
            # `append` is background work, `appendleft` is a wave: the right end
            # is therefore the row furthest from running, which is the one to
            # give up.
            while (
                _kick_wave_pending + len(wanted) > _KICK_WAVE_MAX_PENDING
                and _kick_wave_queue
            ):
                refused.append(_kick_wave_queue.pop()[0])
                _kick_wave_pending -= 1
        room = _KICK_WAVE_MAX_PENDING - _kick_wave_pending
        take = wanted[: max(0, room)]
        refused.extend(u for u, _ in wanted[len(take):])
        if take:
            _kick_wave_pending += len(take)
            if wave:
                _kick_wave_queue.extendleft(reversed(take))
            else:
                _kick_wave_queue.extend(take)
            if _kick_wave_worker is None:
                # Created here, STARTED outside the lock: the drain's first act
                # is to take this same lock, so starting it under the lock
                # deadlocks against any runtime that runs a target inline (the
                # tests' inline thread does exactly that).
                worker = threading.Thread(
                    target=_kick_wave_drain, name="kick-wave-warm", daemon=True
                )
                _kick_wave_worker = worker
    if worker is not None:
        worker.start()
    return refused


def _kick_wave_warm(url: str, height: int, *, wave: bool = False) -> bool:
    """Queue one Kick capture. False when the lane is full."""
    return not _kick_wave_admit([url], height, wave=wave)


@router.post("/api/preview/warm/vod")
async def preview_warm_vod(req: PreviewVodWarmRequest):
    """Fire-and-forget warm for a Twitch (or Kick) VOD.

    Why this exists: hover on a YouTube row warms InnerTube in both the grid and
    the row's Preview button, and a live tile warms its own session — but a
    Twitch/Kick VOD row warmed **nothing**. The click therefore paid the whole
    resolve before it could ask for a playlist, and the arm measured 3.5-5.9 s
    (runs/TC-20261027-preview-3s.md §48.2: POST session 409-1 069 ms before any
    bytes of media).

    Scope, deliberately: the *resolve* is warmed (`_VOD_PLAYBACK_CACHE`, 120 s
    TTL) and, once it lands, the OPEN-RUNG head (~360 KB: the init plus the
    first ~10 s segment, the bytes the player asks for first) is kicked off in
    the background. No session is created here — that owns the box the moment a
    preview opens, and a hover is not a click. The head is one-shot: a second
    hover finds it on disk and returns without a fetch.

    Coalesced through the same window as the YouTube batch warm so a mouse swept
    across a grid cannot become a GQL storm.

    Kick is priced by INTENT (`wave`), not by platform: a hover is refused
    (`kick_uses_capture_path`) because a mouse crossing a grid must not spend a
    Kick capture, and a channel-open wave (`wave=True`) is admitted through the
    single slot above. See `_KICK_WAVE_SLOT` for what one capture measures.
    """
    url = (req.url or "").strip()
    if not url:
        return {"warmed": False, "reason": "empty"}
    platform = (req.platform or "").strip().lower()
    if not platform:
        try:
            from services.ytdlp_service import detect_platform

            platform = (detect_platform(url) or "").lower()
        except Exception:
            platform = ""
    if platform not in ("twitch", "kick"):
        return {"warmed": False, "reason": f"unsupported_platform:{platform or '?'}"}

    height = getattr(req, "prefer_height", 0) or 720

    if platform == "kick":
        # A HOVER is still refused: the point of the refusal is that a mouse
        # crossing a grid must not spend a Kick capture (see _KICK_WAVE_SLOT
        # for the measured price of one). A channel-OPEN wave is exactly the
        # person asking for these rows, so it is admitted — one at a time.
        if not getattr(req, "wave", False):
            return {"warmed": False, "reason": "kick_uses_capture_path"}
        kept, _dropped = _warm_coalesce([url])
        if not kept:
            return {"warmed": True, "coalesced": True, "platform": "kick", "wave": True}
        if not _kick_wave_warm(url, height, wave=True):
            return {
                "warmed": False,
                "reason": "kick_wave_queue_full",
                "max_pending": _KICK_WAVE_MAX_PENDING,
            }
        return {"warmed": True, "queued": True, "platform": "kick", "wave": True}

    kept, _dropped = _warm_coalesce([url])
    if not kept:
        return {"warmed": True, "coalesced": True}

    def _resolve() -> None:
        try:
            from services.twitch_gql_service import get_vod_playback_sync

            resolved = get_vod_playback_sync(url, origin="auto")
            logger.info("vod hover warm: resolved %s", url[:80])
        except Exception as exc:  # noqa: BLE001 - a warm must never raise
            logger.info("vod hover warm: failed %s (%s)", url[:80], exc)
            return
        # The resolve is now cached, so the head warm pays only the media bytes.
        # It hands that result over (`resolved=`) instead of resolving AGAIN: a
        # hover must cost exactly one GQL call, and a second one here would make
        # the click's cached path pay for the warm's laziness.
        try:
            from services.preview.vod_head import kickoff_vod_head_warm

            master, headers, variants = resolved
            kickoff_vod_head_warm(
                url, height, "Twitch",
                resolved=(master, headers, "Twitch", variants, "hls"),
            )
        except Exception:  # noqa: BLE001 - a cache warm must never fail a pass
            logger.debug("vod head warm kickoff failed for %s", url[:80], exc_info=True)

    threading.Thread(target=_resolve, name="vod-hover-warm", daemon=True).start()
    return {"warmed": True, "queued": True}


# TWITCH VOD BATCH WARM.
#
# Measured 2026-11-07: the `vod` arm of scripts/verify-live-preview-3s.mjs read
# 3 288 ms to playing, and the VODRIP_DEBUG_VOD trace put 985 ms of it inside
# the click's own POST /api/preview/session. That wait is `get_vod_playback_sync`
# — measured directly on this box at 1 515 ms cold and 0 ms on the cached path —
# and the only warm that existed started on the VOD row's HOVER, 350 ms before
# the click, so the click always joined a resolve it had just started.
#
# Twitch VOD playback URLs are immutable for the life of the VOD, so resolving
# them when the grid loads is pure gain: the click lands on the 120 s cache hit
# instead of on the network.
#
# INTAKE IS NOT THE BOUND — the task set is. A channel-open wave posts one
# platform tail per request (`WARM_BATCH_SIZE` = 8 on the client), and this
# route used to keep 4 of every 8 VOD URLs and name the other 4 in `skipped`
# (measured 2026-11-08: `{"warmed":4,...,"skipped":[<4 kick urls>]}` for a
# 4-twitch + 4-kick batch), so half of every wave was refused on arrival and
# never re-offered. What actually bounds this work is `_TWITCH_WARM_MAX_TASKS`
# (32 live tasks), `_TWITCH_WARM_POOL` (2 resolves), the per-batch semaphore
# (2) and, for Kick, the single `_KICK_WAVE_SLOT` capture. Those stay. So the
# intake slice below is `_TWITCH_WARM_MAX_TASKS`, not a second smaller number.

# A task held only by the loop's weak set can be collected mid-flight, and the
# warm would then vanish without a trace. Keep a strong reference until done.
_TWITCH_WARM_TASKS: set = set()

# Its own pool, not deps.WARM_EXECUTOR (3 workers, shared with the live/preview
# warms a click waits on). A Twitch resolve is admitted as background and may
# sleep up to rate_budget.MAX_AUTO_WAIT_S (30 s) inside the worker; a shared
# pool would let one paced VOD warm hold a slot a click needed.
_TWITCH_WARM_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="twitch-warm")
# At most this many twitch batch-warm tasks may exist at once. The pool above
# can only run 2; queueing an unbounded list of tasks for it just holds the URL
# strings AND delays every later warm behind a stale backlog
# (perf_offenders TASK-PER-TICK, 2026-11-08).
_TWITCH_WARM_MAX_TASKS = 32


def _is_twitch_vod_url(url: str) -> bool:
    low = (url or "").lower()
    return "twitch.tv/" in low and "/videos/" in low


def _is_kick_vod_url(url: str) -> bool:
    from services.preview.vod_head import vod_identity

    ident = vod_identity(url, "Kick")
    return ident is not None and ident[0] == "Kick"


@router.post("/api/preview/warm/batch")
async def preview_warm_batch(req: PreviewBatchWarmRequest):
    """Fire-and-forget: warm every URL in the batch.

    YouTube → InnerTube/yt-dlp extract warm. Twitch/Kick VOD → playback resolve
    PLUS the head cache (first seconds at the lowest rendition), so the click
    joins a warmed resolve and a warmed prefix. Anything that is not a VOD this
    route can warm is returned in `skipped` — never dropped silently — and so is
    a Kick row the single-slot queue refused. `twitch` / `kick` / `vod` count
    what was actually queued, per platform and in total.
    """
    urls = [u.strip() for u in (req.urls or []) if u.strip()]
    if not urls:
        return {"warmed": 0}
    urls, _dropped = _warm_coalesce(urls)
    if _dropped:
        logger.info(
            "Batch warm received %d URLs (%d already warmed within %.0fs, dropped)",
            len(urls) + _dropped, _dropped, _WARM_REPEAT_WINDOW_SEC,
        )
    if not urls:
        return {"warmed": 0, "coalesced": _dropped}
    logger.info("Batch warm received %d URLs", len(urls))
    vod_urls = [
        u for u in urls if _is_twitch_vod_url(u) or _is_kick_vod_url(u)
    ][:_TWITCH_WARM_MAX_TASKS]
    urls = [u for u in urls if u not in vod_urls]
    # NEVER a silent drop: a URL this route cannot warm (a live page, a clip,
    # an unknown host) is named in the answer, because the client cannot tell a
    # skip from a success otherwise.
    skipped = [u for u in urls if detect_platform(u) != "YouTube"]
    urls = [u for u in urls if u not in skipped]
    kick_queued = 0
    if vod_urls:
        from services.twitch_gql_service import get_vod_playback_sync
        from services.preview.vod_head import kickoff_vod_head_warm

        vod_sem = asyncio.Semaphore(2)
        head_height = req.prefer_height or 720

        # KICK IS ADMITTED HERE, not inside the task, so the ANSWER can name a
        # refusal. The lane is bounded (8 = one channel's wave) and ORDERED: a
        # channel-open batch (`wave`) goes to its front, so the rows the person
        # just asked for run before the sweep's queued ones. Whatever the lane
        # turns away must not be counted in `warmed`, or the client reads
        # "queued" for a row that will never be warmed. It lands in `skipped`,
        # which the client already treats as "not warmed, retry later" — the
        # same contract as a URL this route cannot warm at all.
        kick_refused: list[str] = []
        admitted: list[str] = []  # Twitch rows: the only ones the tasks touch
        kick_urls: list[str] = []
        for u in vod_urls:
            if (detect_platform(u) or "") == "Kick":
                kick_urls.append(u)
                continue
            admitted.append(u)
        if kick_urls:
            # ONE call = ONE block, so the wave's rows keep their plan order
            # instead of being re-reversed by a per-URL front insert.
            kick_refused = _kick_wave_admit(
                kick_urls, head_height, wave=bool(getattr(req, "wave", False))
            )
            kick_queued = len(kick_urls) - len(kick_refused)
        vod_urls = admitted
        skipped.extend(kick_refused)
        if kick_refused:
            logger.info(
                "Kick wave lane (%d) refused %d URL(s), named in skipped",
                _KICK_WAVE_MAX_PENDING, len(kick_refused),
            )

        def _warm_vod(url: str) -> None:
            """Resolve, then cache the first seconds at the LOWEST rendition.

            Twitch only: the Kick rows were already handed to the single Kick
            slot above (so `warmed` never claims one that was refused). Twitch
            resolves through GQL/Usher and the head warm is handed that result,
            so it never re-resolves.
            """
            master, headers, variants = get_vod_playback_sync(url, origin="batch-warm")
            kickoff_vod_head_warm(
                url,
                head_height,
                "Twitch",
                resolved=(master, headers, "Twitch", variants, "hls"),
            )

        async def _warm_vod_task(url: str) -> None:
            async with vod_sem:
                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(_TWITCH_WARM_POOL, _warm_vod, url)
                except Exception as exc:
                    logger.info("vod batch warm failed %s (%s)", url[:80], exc)

        # NOT awaited: the resolve costs ~1.5 s and the caller is a background
        # batch, not a person. It lands in the playback cache the click reads.
        for u in vod_urls:
            task = asyncio.create_task(_warm_vod_task(u))
            _TWITCH_WARM_TASKS.add(task)
            task.add_done_callback(_TWITCH_WARM_TASKS.discard)
        logger.info(
            "VOD batch warm queued (resolve + head): %d URL(s), %d YouTube, %d skipped",
            len(vod_urls), len(urls), len(skipped),
        )
    if not urls:
        return {
            "warmed": len(vod_urls) + kick_queued,
            "twitch": len(vod_urls),
            "kick": kick_queued,
            "vod": len(vod_urls) + kick_queued,
            "skipped": skipped,
        }
    from deps import INFO_EXECUTOR
    from services.preview_service import kickoff_youtube_batch_warm

    # CONCURRENCY 2, not 6. Six simultaneous background extracts (each a yt-dlp
    # resolve holding the GIL in bursts) is what a click queues behind right
    # after the app starts, and the goal arm measured it: a fresh restart made
    # `vod` 4 989-5 711 ms and `live:hover` 3 168-4 405 ms on runs whose settled
    # siblings were 320-800 ms. The wave still finishes; it just cannot own the
    # box while a person is clicking.
    # A FROZEN PLATFORM IS NOT A WARMED ROW. Measured 2026-11-09: with the
    # YouTube bot-gate armed (`services.yt_gate`), a 3-URL batch answered
    # `{"warmed": 3}` and 24 s later all three still read `ready: false` — the
    # jobs were queued, skipped inside the executor by the gate, and the answer
    # had already claimed them. `warmed` is the number of jobs that WILL run
    # now; a row whose platform is frozen is `skipped` (the client's own
    # "not warmed, retry later"), and the reason is logged once.
    from services.yt_gate import (
        gate_remaining_sec,
        youtube_gate_active,
        user_attempt_allowed,
    )

    # A FREEZE ARMED BY BACKGROUND WORK MAY NOT REFUSE A GESTURE. The chat
    # capture and the archive downloader keep re-arming this gate every few
    # seconds on their own failures (`yt_gate.note_youtube_gate(origin="auto")`),
    # and this route used to honour the freeze unconditionally - so a `wave`
    # batch, which exists only because the person opened/ hovered a channel, was
    # refused while a background job it has nothing to do with held the gate.
    # MEASURED 2026-11-22 15:04: `Batch warm skipped 1 YouTube URL(s): bot-gate
    # armed for 1797s more` on a `wave:true` request, repeated every few
    # seconds; `WarmStatus` says the same. `user_attempt_allowed()` is the
    # existing predicate for exactly this ("a freeze armed by background work
    # is a guess about the IP, not a verdict on the click"), and the click's own
    # resolve already uses it (`preview/session.py gate_user_bypass`). A real
    # user refusal still freezes the gesture lane, because it arms origin=user.
    _wave = bool(getattr(req, "wave", False))
    if youtube_gate_active() and not (_wave and user_attempt_allowed()):
        frozen = list(urls)
        urls = []
        skipped.extend(frozen)
        logger.info(
            "Batch warm skipped %d YouTube URL(s): bot-gate armed for %.0fs more%s",
            len(frozen),
            gate_remaining_sec(),
            " (armed by background work)" if user_attempt_allowed() else "",
        )
    sem = asyncio.Semaphore(min(2, max(1, len(urls))))
    # A `wave` batch carries the channel the person just OPENED: its rows are a
    # gesture, so they draw on the USER share of the learned budget instead of
    # being refused when the background sweep has already spent AUTO. Every
    # other batch is the sweep, and `kickoff_youtube_batch_warm` now asks
    # `auto_exhausted` before enqueueing - the intake that used to be missing.
    warm_source = "user" if getattr(req, "wave", False) else "auto"

    async def _warm_one(url: str) -> None:
        async with sem:
            try:
                loop = asyncio.get_running_loop()
                outcome = await loop.run_in_executor(
                    INFO_EXECUTOR,
                    lambda u=url: kickoff_youtube_batch_warm(
                        u,
                        prefer_height=req.prefer_height or 360,
                        source=warm_source,
                    ),
                )
                # A REFUSAL IS NOT A WARM. `rate_limited` means the learned
                # budget had no AUTO token, so nothing was queued; naming it in
                # `skipped` keeps the client's contract ("not warmed, offer it
                # again later") instead of writing the row off for the session.
                if outcome == "rate_limited":
                    refused_limited.append(url)
            except Exception:
                logger.debug("preview: swallowed in a best-effort path", exc_info=True)

    refused_limited: list[str] = []
    # A semaphore bounds CONCURRENCY, not the number of live tasks. One request
    # used to create one task per URL, holding every string (and a coroutine
    # frame) until the slowest warm finished. Slice to the declared task bound
    # and name the overflow in `skipped`, so no URL is silently dropped.
    bounded_urls = urls[:_TWITCH_WARM_MAX_TASKS]
    if len(bounded_urls) < len(urls):
        skipped.extend(urls[len(bounded_urls) :])
        logger.info(
            "Batch warm capped %d URL(s) at the %d-task bound",
            len(urls) - len(bounded_urls),
            _TWITCH_WARM_MAX_TASKS,
        )
    tasks = [asyncio.create_task(_warm_one(u)) for u in bounded_urls]
    await asyncio.gather(*tasks, return_exceptions=True)
    log_total = len(bounded_urls) - len(refused_limited)
    if refused_limited:
        skipped.extend(refused_limited)
        logger.info(
            "Batch warm held %d YouTube URL(s) for the rate budget "
            "(AUTO pool dry) - named in skipped",
            len(refused_limited),
        )
    # Fire-and-forget: jobs are queued on WARM_EXECUTOR, resolves happen later.
    # Logging "warmed" here claimed success before any extract actually ran.
    logger.info("Batch warm queued: %d URLs (h=%d)", log_total, req.prefer_height or 360)
    return {
        "warmed": log_total,
        "youtube": log_total,
        "twitch": len(vod_urls),
        "kick": kick_queued,
        "vod": len(vod_urls) + kick_queued,
        "skipped": skipped,
    }


@router.get("/api/preview/heatmap/{platform}/{video_id}")
async def preview_heatmap(
    platform: str,
    video_id: str,
    bucket_sec: float = Query(10.0, ge=1.0, le=120.0),
    duration_sec: Optional[float] = Query(None, ge=0),
    # Plain default, NOT `= Query(None)`: the test suite awaits this handler
    # directly and a Query marker is truthy/unsplittable (see the module-level
    # note on archive_search's parameters).
    platforms: Optional[str] = None,
):
    """Chat heatmap for the whole broadcast: per-bucket counts, a 60 s smoothed
    curve, and the viral moments the same threshold produces.

    CROSS-PLATFORM BY DEFAULT (owner order 2026-11-23). A simulcast shares one
    `canonical_key` across its Twitch/Kick/YouTube rows, and the curve sums all
    of their chat; `platforms` narrows it back to what the user ticked. Works on
    a broadcast whose chat lives under its live-capture sibling, since
    `chat_heatmap` resolves through `chat_row_id` — that is exactly the cellbit
    case (112 825 rows filed under `twitch-live-cellbit-…`).
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    wanted = [
        tok.strip().lower()
        for tok in (platforms or "").split(",")
        if tok.strip()
    ]
    bad = [w for w in wanted if w not in archive_db.PLATFORMS]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown platform in platforms: {bad[0]}")
    loop = asyncio.get_running_loop()

    def _heatmap() -> dict:
        payload = archive_db.chat_heatmap(
            p, video_id, bucket_sec, duration_sec, platforms=wanted or None
        )
        # AN EMPTY HEATMAP IS NOT THE SAME AS "NO CHAT EXISTS". This route used
        # to answer only the buckets, so the UI rendered "No chat recorded for
        # this broadcast yet" while a chat backfill was actively running (or
        # merely owed, i.e. kickable) — measured 2026-11-23 on the owner's own
        # twitch/2935500902: `total_rows: 0`, and the panel route in the same
        # second answered `backfill: "running"`. The envelope carries the
        # panel's own status word so both surfaces say the same true thing.
        if payload["total_rows"] == 0 and p == "twitch":
            from routers.archive import preview_backfill_status

            status, progress = preview_backfill_status(p, video_id)
            payload["backfill"] = status
            payload["backfill_progress"] = progress
        else:
            payload["backfill"] = "idle"
            payload["backfill_progress"] = 1.0 if payload["total_rows"] else 0.0
        return payload

    return await loop.run_in_executor(
        PANEL_EXECUTOR, _heatmap
    )



@router.get("/api/preview/moments/{platform}/{video_id}")
async def preview_moments(
    platform: str,
    video_id: str,
    duration_sec: Optional[float] = Query(None, ge=0),
):
    """The detector's kept spans, with reasons and score, for the cut panel.

    Same validation envelope as the heatmap route above; `moments.detect` owns
    every threshold. The one rename is deliberate: the heatmap's `moments` are
    peak/per-minute bumps, while `spans` here are the detector's time ranges.
    `title` and `continuity`/`continues` are computed by the detector, so this
    route forwards the same labels every other consumer of `as_dict()` reads.
    `verdicts` is the human-labelled population, read fresh on every call so a
    POST is visible even while the 30 s detector memo is still warm.
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    loop = asyncio.get_running_loop()

    def _detect() -> dict:
        payload = moments.detect(p, video_id, duration_sec)
        payload["spans"] = payload.pop("moments", [])
        return payload

    def _load() -> dict:
        # The memo wraps ONLY the detector (9.8 s on an 11 h broadcast). A
        # verdict is stored state, not a detector output: reading it here,
        # outside the memo, means a POST is visible on the very next GET.
        try:
            payload = _moments_memo("kept", p, video_id, duration_sec, _detect)
        except moments.DetectorFault as exc:
            raise _moments_degraded(exc) from exc
        return {
            **payload,
            "verdicts": archive_db.moment_verdicts_for(p, video_id),
        }

    return await loop.run_in_executor(PANEL_EXECUTOR, _load)

@router.post("/api/preview/moments/{platform}/{video_id}/verdict")
async def preview_moment_verdict(
    platform: str, video_id: str, req: PreviewMomentVerdictRequest
):
    """Store (or unset) one human verdict on a kept span.

    `archive_db` owns the three accepted values and the span-order check; a
    refusal is a 400 naming the reason, not a schema dump.
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            PANEL_EXECUTOR,
            lambda: archive_db.set_moment_verdict(
                p, video_id, req.start_sec, req.end_sec, req.verdict, req.note
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/preview/moments/{platform}/{video_id}/dropped")
async def preview_moments_dropped(
    platform: str,
    video_id: str,
    duration_sec: Optional[float] = Query(None, ge=0),
):
    """What the detector left out, and how close each region came.

    The "un-chew" pass: `kept` is exactly what the moments route returns, so the
    two can be compared row by row; `gaps` are uncovered regions sorted by
    their ratio to the seed floor; `refused_seeds` names the rule that dropped
    each seed. `moments.detect_dropped` owns every number.
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    loop = asyncio.get_running_loop()

    def _load() -> dict:
        try:
            return _moments_memo(
                "dropped", p, video_id, duration_sec,
                lambda: moments.detect_dropped(p, video_id, duration_sec),
            )
        except moments.DetectorFault as exc:
            raise _moments_degraded(exc) from exc

    return await loop.run_in_executor(PANEL_EXECUTOR, _load)


@router.get("/api/preview/heatmap/{platform}/{video_id}/chat")
async def preview_heatmap_chat(
    platform: str,
    video_id: str,
    at: float = Query(..., ge=0),
    window: float = 30.0,
    limit: int = 20,
    platforms: Optional[str] = None,
):
    """Messages around one second — what the heatmap hover shows.

    Same `canonical_key` sibling set as the curve, so the words under the cursor
    belong to the bars that drew it.
    """
    p = (platform or "").strip().lower()
    if p not in archive_db.PLATFORMS:
        raise HTTPException(status_code=400, detail="Unknown platform")
    if not video_id or len(video_id) > _PANEL_VIDEO_ID_MAX:
        raise HTTPException(status_code=400, detail="Invalid video ID")
    wanted = [tok.strip().lower() for tok in (platforms or "").split(",") if tok.strip()]
    bad = [w for w in wanted if w not in archive_db.PLATFORMS]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown platform in platforms: {bad[0]}")
    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(
        PANEL_EXECUTOR,
        lambda: archive_db.chat_near(p, video_id, at, window, limit, platforms=wanted or None),
    )
    return {"at": at, "window": window, "messages": rows}


@router.get("/api/preview/cache/stats")
async def preview_cache_stats():
    """The preview cache, measured rather than assumed.

    §82.3 named the gap: the ceiling (`SESSION_CACHE_MAX_BYTES`) and the LRU
    existed since §15 but nothing reported them, so a cache pinned at its cap
    looked identical to an empty one from outside, and "is this tile warm" could
    only be answered by clicking it.

    Read-only and cheap: one lock acquisition and a sum over the session table,
    no disk walk, no network. `newest_read_age_sec` is the honest test of whether
    the strip's warm wave is still holding — a warm tile whose session has not
    been READ for longer than the popup's own open time is warm on paper only.
    """
    from services.preview.session import _manager

    return _manager.stats()


# One batch probe answers a whole channel's visible rows; a caller past this is
# walking a list, which is the client-side defect this route exists to remove.
_WARM_STATUS_BATCH_MAX = 64


@router.get("/api/preview/warm/status")
async def preview_warm_status(url: str = "", session: int = 0, prefer_height: int = 0):
    """Is the head (and its playlist) for *url* on disk?
    `{ready, bytes, seconds, platform, playlist_cached}`.

    Disk-only by contract: a handful of `stat` calls and one small JSON read, no
    network, no resolve. The gate (and the client) reads it before and after a
    warm to know whether the first seconds will come from disk. `ready=false` is
    the honest answer for anything not cached — including an unknown platform.

    `playlist_cached` is the other half of the click for Twitch/Kick (their media
    playlist is an upstream fetch). YouTube needs none: its master is synthetic
    and its media playlist is the locally muxed window, so it reports false with
    no upstream playlist fetch on the open path at all.

    `session=1` IS THE WARM CLICK'S PLAYER BODY. The client asks for it at
    `pointerdown`, and a row whose warm shell is on disk answers `session` — the
    SAME body `POST /api/preview/session` returns, rebuilt from that shell with
    no resolve and no network (`session.create_warm_session`). The click then
    attaches without the POST, which measured 48-80 ms on a warm row
    (2026-11-09). Every other row — cold, a Twitch/Kick warm head (one
    rendition, no ladder, no duration), a live/clip URL — answers NO `session`
    key and the client keeps its unchanged create path. Nothing is minted unless
    the caller asks: the plain probe stays a pure read, so the gate's
    before/after probes cannot leak sessions.
    """
    raw = (url or "").strip()
    if not raw:
        # A caller that sends the wrong parameters (platform/video_id, a typo,
        # no query at all) used to get `ready=false` for every row — MEASURED
        # 2026-11-10: an audit armed with `platform=&video_id=` read 40/40 cold
        # while the same rows answered 84/104 warm through `url=`, and the
        # false row looks exactly like a warm regression. The endpoint probes a
        # URL; say so in the status code, not in a body that reads as data.
        raise HTTPException(
            status_code=400,
            detail="url is required (this endpoint probes a preview URL; "
                   "platform/video_id are not parameters)",
        )
    return await _warm_status_payload(
        raw, session=session, prefer_height=prefer_height
    )


async def _warm_status_payload(raw: str, session: int, prefer_height: int) -> dict:
    """The `warm/status` body for one URL — the ONE implementation.

    Split out so the per-row GET and the batch route answer from the same code:
    two copies would drift and the batch would report a warm state the click
    does not act on. Disk-only, no network, and every disk read is offloaded with
    `run_in_threadpool` (the poll storm that froze the loop was these reads on
    the event loop). It mints a session ONLY when `session` is truthy — the
    batch route always passes 0.
    """
    platform = (detect_platform(raw) or "") if raw else ""
    if platform == "YouTube":
        from services.preview.prog_head import head_mode, prog_head_status

        out = await run_in_threadpool(prog_head_status, raw)
        out.setdefault("playlist_cached", False)
        # A ROW CLASS, not a warm state: `no_progressive` means YouTube serves this
        # video with no muxed progressive variant, so `ready` can never become true
        # for it however many times the leg runs. Measured 2026-11-09 on `gaveta`:
        # `KpkSfVkmZ7Y` and `4GqMGQx8_mk` were read as cold click costs while the
        # head warm had already concluded there was nothing to capture.
        out["head_mode"] = await run_in_threadpool(head_mode, raw, prefer_height)
    elif platform in ("Twitch", "Kick"):
        from services.preview.vod_head import vod_head_status

        out = await run_in_threadpool(vod_head_status, raw, platform)
    else:
        out = {
            "ready": False,
            "bytes": 0,
            "seconds": 0.0,
            "platform": platform,
            "playlist_cached": False,
        }
    # A PERSISTED TERMINAL VERDICT OUTRANKS EVERY HEAD CLASS. The platform itself
    # answered "gone / private / subscriber-only" (`services.preview.upstream`,
    # the same predicate the warm leg uses), so no head can ever land for this row
    # and `head_mode=unknown` would read as "never probed". The gate reads this
    # name and counts the row in its own class WITHOUT re-resolving it, which is
    # the whole point of persisting the verdict (MEASURED 2026-11-11: 6
    # members-only + 3 removed rows were re-resolved by every gate run and priced
    # as real misses).
    from services.preview import upstream as upstream_verdicts

    verdict_vid = ""
    if platform == "YouTube":
        from services.youtube_innertube import extract_video_id

        verdict_vid = extract_video_id(raw) or ""
    elif platform in ("Twitch", "Kick"):
        from services.preview.vod_head import vod_identity

        _ident = await run_in_threadpool(vod_identity, raw, platform)

        verdict_vid = _ident[1] if _ident else ""
    verdict = (
        await run_in_threadpool(
            upstream_verdicts.unavailable_reason, platform, verdict_vid
        )
        if verdict_vid
        else ""
    )
    if verdict:
        out["head_mode"] = "upstream_unavailable"
        out["unavailable_reason"] = verdict
    # COULD THE DISK LANE SERVE THIS ROW RIGHT NOW? Disk only, no mint, no
    # network, never throws. The client asks this BEFORE paying a round trip:
    # measured 2026-11-09 (main seat, `warm-gate-after-clicklane.log`), asking
    # `session=1` blindly on every click cost the status GET (50-130 ms) on top
    # of the unchanged POST for rows that had no snapshot, and warm sessions
    # went 48-80 ms -> 84-320 ms. With this flag a click that cannot use the
    # disk lane makes ONE request (the POST) and only a row that can pays the
    # GET.
    from services.preview.session import warm_session_available

    out["session_available"] = await run_in_threadpool(
        warm_session_available, raw, prefer_height
    )
    if session and out.get("ready") and out["session_available"]:
        from services.preview.session import UnservableSession, create_warm_session
        # ON THE LOOP THIS WAS THE FREEZE (2026-11-26: 2 628 polls of this
        # route in the 32 s before 160.9 s of total API silence). The old
        # comment claimed "blocking the loop for one disk read is the cheaper
        # contract" — measured with ONE idle poll, not with a poll storm on a
        # volume at 395 ms/op. `create_warm_session` takes the session-manager
        # lock and rewrites the registry; `_preview_session_response` reads a
        # playlist and scans segments. `run_in_threadpool` uses anyio's limiter
        # (not the starved PREVIEW_EXECUTOR that comment was measuring), so the
        # hop costs ~0.1 ms and the loop stays able to answer the client.
        def _build_warm_body() -> tuple[bool, str, object]:
            try:
                warm = create_warm_session(raw, prefer_height)
            except UnservableSession as exc:
                return True, str(exc)[:200], None
            return False, "", _preview_session_response(warm)

        has_error, error, body = await run_in_threadpool(_build_warm_body)
        if has_error:
            out["session_error"] = error
        else:
            out["session"] = body
    return out


@router.post("/api/preview/warm/status/batch")
async def preview_warm_status_batch(req: PreviewBatchWarmStatusRequest):
    """`warm/status` for MANY rows in one request — the batched probe.

    MEASURED 2026-11-26: one client put 2 628 `GET /api/preview/warm/status`
    requests on the wire in 32 s (~82 req/s) immediately before the API's event
    loop went silent for 160.9 s. Each of those was a separate connection, a
    separate route call and a separate disk read on the loop. Per-row polling
    is the defect; this route is the shape that removes it — one request, one
    JSON array, no session minting (the probe is a read, exactly like the GET).

    `rows` is `[{url, status}]` in request order, `status` being the same body
    the GET answers. A blank or repeated URL is dropped, so a caller that sends
    the whole channel still pays one read per DISTINCT row. The per-row work is
    the same disk-only predicate the GET runs — no network, every read off the
    loop.
    """
    seen: set[str] = set()
    urls: list[str] = []
    for raw in req.urls or []:
        u = (raw or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        urls.append(u)
        if len(urls) >= _WARM_STATUS_BATCH_MAX:
            break
    if not urls:
        raise HTTPException(status_code=400, detail="urls is required")
    height = int(req.prefer_height or 0)
    rows = []
    for u in urls:
        rows.append(
            {
                "url": u,
                "status": await _warm_status_payload(
                    u, session=0, prefer_height=height
                ),
            }
        )
    return {"rows": rows}


@router.get("/api/preview/warm/refresh")
async def preview_warm_refresh_status():
    """Continuous VOD-head refresher: loop state, last pass, current plan.

    Disk + settings only, no network. The plan's `planned` count is the number
    of rows the refresher keeps warm (newest 8 per platform per saved channel,
    cross-platform duplicates collapsed), and `last_pass` is the measured
    slice — `fresh_skipped` rows cost a stat, `network_calls` is what was
    actually spent.
    """
    from services.preview import warm_refresher

    return warm_refresher.status()


@router.post("/api/preview/warm/refresh")
async def preview_warm_refresh_now(force: bool = False):
    """Queue one refresher pass on its own thread (probe/operator entry point).

    Never runs inline: one Kick capture may legitimately wait 21 s inside the
    rate governor, which must not be the event loop's problem.

    `?force=1` re-fetches every channel list instead of trusting the TTL — the
    only way to repair a stale list on demand (see `warm_refresher.run_now`).
    """
    from services.preview import warm_refresher

    return warm_refresher.run_now(force=force)


@router.post("/api/preview/timing")
async def preview_timing_event(req: PreviewTimingRequest):
    """Client milestones — logged to dev console (npm run dev / uvicorn).

    Accepts either one flat event (an older client, and the shape the tests
    pin) or a coalesced batch under `events` (what the client sends now, so a
    click costs one socket instead of 4-6).
    """
    if req.events:
        for ev in req.events:
            log_preview_timing(
                platform=ev.platform,
                surface=ev.surface or "main",
                event=ev.event or "unknown",
                open_ms=ev.open_ms if ev.open_ms > 0 else None,
                seek_ms=ev.seek_ms if ev.seek_ms > 0 else None,
                session_id=ev.session_id,
                detail=ev.detail,
            )
        return {"ok": True, "accepted": len(req.events)}
    log_preview_timing(
        platform=req.platform,
        surface=req.surface or "main",
        event=req.event or "unknown",
        open_ms=req.open_ms if req.open_ms > 0 else None,
        seek_ms=req.seek_ms if req.seek_ms > 0 else None,
        session_id=req.session_id,
        detail=req.detail,
    )
    return {"ok": True}


@router.post("/api/preview/invalidate")
async def preview_invalidate(req: PreviewWarmRequest):
    """Cold-reset every in-memory preview cache for one URL (test/debug hook).

    API binds localhost only; this just forces the next session create down
    the full cold path so timing measurements are comparable across runs.
    """
    from services.preview_service import invalidate_youtube_preview_caches

    invalidate_youtube_preview_caches(req.url or "")
    return {"ok": True}


# WS-1 preview-queue priority: previewing an archived video with no transcript
# yet enqueues (or bumps) its transcribe job so the worker picks it before any
# normal-queue job AND before transcript-source search re-enqueues
# (PRIORITY_SEARCH = 100 — the focused preview wins). The value now comes
# from queue_policy's named tiers (PRIORITY_PREVIEW = 200, unchanged) instead
# of a bare number whose only other mention was a test file.
_PREVIEW_TRANSCRIBE_PRIORITY = queue_policy.PRIORITY_PREVIEW


def _preview_video_id(platform: str, url: str) -> Optional[str]:
    """Archive video_id for a preview session's (platform, url), or None."""
    p = (platform or "").strip().lower()
    if p == "youtube":
        from services.youtube_innertube import extract_video_id

        return extract_video_id(url or "")
    if p == "twitch":
        m = re.search(r"twitch\.tv/videos/(\d+)", url or "", re.I)
        return m.group(1) if m else None
    if p == "kick":
        from services.kick_models import extract_vod_id

        return extract_vod_id(url or "")
    return None


def _priority_transcribe_for_preview(session) -> None:
    """Enqueue/bump a priority-200 transcribe job for a previewed archived video.

    Fires only when the archive DB has the video and transcription is enabled
    (archive_smart_enrich — the same toggle the search enrichment uses) and
    no transcript rows exist yet. Twitch/Kick rows need no local archive file
    (the worker downloads the audio at job time). An existing *queued* job
    is bumped to priority 200; running/failed/done jobs are never touched —
    the deterministic job id (PK) keeps the dedupe, so nothing double-enqueues."""
    platform = str(getattr(session, "platform", "") or "").strip().lower()
    if platform not in archive_db.PLATFORMS:
        return
    video_id = _preview_video_id(platform, getattr(session, "vod_url", "") or "")
    if not video_id:
        return
    rows = archive_db.query(
        "SELECT archive_path FROM videos WHERE platform = ? AND video_id = ? LIMIT 1",
        (platform, video_id),
    )
    if not rows:
        return  # not archived — nothing to transcribe
    if platform not in ("twitch", "kick") and (
        not (rows[0]["archive_path"] or "").strip()
        or not Path(rows[0]["archive_path"]).is_file()
    ):
        return  # archive file evicted — whisper would fail immediately
    # Twitch/Kick rows are enqueued even without a local file (Twitch ingest
    # is metadata-only, and an evicted row still has the VOD online): the
    # worker downloads the audio at job time (_transcribe_remote_twitch_kick).
    try:
        from deps import settings_mgr  # lazy: same pattern as routers.archive

        enabled = bool(getattr(settings_mgr.get(), "archive_smart_enrich", True))
    except Exception:
        enabled = True
    if not enabled:
        return
    if archive_db.transcript_for(platform, video_id):
        return  # already transcribed
    if archive_db.transcribed_on_higher_priority_platform(platform, video_id):
        # The same VOD is transcribed on a higher-priority platform
        # (youtube > twitch > kick) — a Kick/Twitch whisper job would be
        # wasted; the worker also guards in-flight jobs.
        return
    job_id = f"transcribe-{platform}-{video_id}"
    latest = archive_db.latest_job(platform, video_id, kind="transcribe")
    if latest is None:
        try:
            archive_db.enqueue_job(
                job_id, "transcribe", platform, video_id,
                priority=_PREVIEW_TRANSCRIBE_PRIORITY,
            )
        except sqlite3.IntegrityError:
            logger.debug("preview: swallowed in a best-effort path", exc_info=True)  # raced with another enqueue — the queued row already exists
    elif latest["status"] == "queued":
        archive_db.execute(
            "UPDATE archive_jobs SET priority = ?, updated_at = ? "
            "WHERE id = ? AND status = 'queued'",
            (_PREVIEW_TRANSCRIBE_PRIORITY, archive_db._now_iso(), latest["id"]),
        )


@router.post("/api/preview/session")
async def preview_create_session(req: PreviewSessionCreateRequest):
    # A person is waiting on this one. Background work (warm waves, the archive
    # scheduler, yt-dlp extraction) checks this stamp before starting anything
    # new - measured 2026-10-20, a click answered in 8-23 s while the startup
    # warm wave held the GIL, and in 2.6 s in isolation.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    # crop_end=0 means "unknown" - let create_session fall back to
    # the extract's vod_duration so the click isn't blocked on /api/info/video
    # (which costs 30-60s on a cold YouTube URL). crop_end > 0 must still be
    # strictly greater than crop_start to avoid degenerate sessions.
    if req.crop_end <= req.crop_start and req.crop_end != 0:
        raise HTTPException(status_code=400, detail="End must be after start")
    from deps import settings_mgr
    # `get()` takes settings_mgr._lock, copies the model and starts the one-shot
    # ffmpeg probe (which stats the bundled binary on first call). Pre-fix this
    # ran ON the loop; offloading preserves the probe side effect verbatim.
    await run_in_threadpool(settings_mgr.get)
    preview_url = (req.url or "").strip()
    crop_start = float(req.crop_start or 0.0)
    crop_end = float(req.crop_end or 0.0)
    _mirror: Optional[dict] = None

    def _mirror_note() -> str:
        if _mirror is None:
            return ""
        return (
            f"switched to mirror {_mirror.get('video_id') or ''} "
            f"(offset {float(_mirror.get('offset_sec') or 0.0):+.1f} s; "
            f"{_mirror.get('evidence') or 'proven offset'})"
        )

    def _mark_mirror(session) -> None:
        if _mirror is None:
            return
        session.mirrored_from = str(_mirror.get("mirrored_from") or "")
        session.mirror_offset_sec = float(_mirror.get("offset_sec") or 0.0)
        session.mirror_platform = str(_mirror.get("platform") or "")
        session.mirror_kind = str(_mirror.get("kind") or "vod")
        session.mirror_note = _mirror_note()

    async def _mirror_live_response(local_start: float):
        """A live mirror is a DVR seek, NOT a VOD session on the same URL."""
        from models.schemas import LivePreviewRequest

        master = str(_mirror.get("url") or "")
        shift = float(_mirror.get("dvr_start_sec") or _mirror.get("offset_sec") or 0.0)
        dvr_start = max(0.0, local_start + shift)
        logger.info(
            "preview session live mirror platform=%s master=%s dvr_start=%.1fs",
            _mirror.get("platform"), master[:100], dvr_start,
        )
        response = await preview_live(LivePreviewRequest(
            url=master,
            platform=str(_mirror.get("platform") or "Unknown").capitalize(),
            headers=dict(_mirror.get("headers") or {}),
            title=str(_mirror.get("title") or ""),
            vod_url=str(_mirror.get("video_url") or ""),
            preview_url=str(_mirror.get("preview_url") or ""),
            preview_height=int(_mirror.get("preview_height") or 0),
            preview_ladder=list(_mirror.get("preview_ladder") or []),
            dvr_start_sec=dvr_start,
        ))
        body = response.model_dump()
        body.update({
            "mirrored_from": str(_mirror.get("mirrored_from") or ""),
            "mirror_offset_sec": float(_mirror.get("offset_sec") or 0.0),
            "mirror_platform": str(_mirror.get("platform") or ""),
            "mirror_kind": "live",
            "mirror_dvr_start_sec": float(_mirror.get("dvr_start_sec") or 0.0),
            "mirror_note": _mirror_note(),
        })
        inner = get_session(str(body.get("session_id") or ""))
        if inner is not None:
            _mark_mirror(inner)
        return MirroredPreviewSessionResponse(**body)

    try:
        from services.kick_models import canonical_kick_clip_url, extract_clip_id
        if "kick.com" in preview_url.lower() and extract_clip_id(preview_url):
            preview_url = canonical_kick_clip_url(preview_url)
    except ValueError:
        logger.debug("preview: swallowed in a best-effort path", exc_info=True)
    # A VOD THE RESOLVER ALREADY PROVED GONE IS REFUSED HERE, BEFORE ANY WORK.
    # Measured 2026-11-10: Twitch VOD 2883275549 paid 9.0 s of resolve (24.8 s
    # with the capped boot) on every click, forever, to learn what the previous
    # click had already learned -- and `videos.status` recorded nothing, so the
    # listing kept offering it. The verdict is written by the terminal handlers
    # below (TwitchVodUnavailable / KickNotFound / a YouTube 404) and read here
    # as one primary-key SELECT. Deliberately OUTSIDE the try below: an
    # HTTPException raised inside it would be re-wrapped as a 500.
    from services import vod_availability as _vodavail
    # THIS READ IS THE EVENT-LOOP FREEZE (measured 2026-11-26: zero API log
    # output for 160.9 s while the same process's threads kept logging every
    # 60 s). `fresh_verdict` -> `archive_db.vod_unavailable` -> `query` ->
    # `_get_read_conn` -> `_ensure_schema_ready`. A fresh thread's first read
    # takes `_lock` (RLock, NO acquisition timeout); that lock is held across
    # `_init_schema` (executescript(SCHEMA) + ~30 ALTERs + `_migrate_fts_
    # contentless`'s full-corpus INSERT ... SELECT + `_migrate_transcript_
    # data`'s leading-wildcard LIKE over 11.4M rows, measured 83.93 s on a
    # smaller corpus) and across `execute()`'s commit spinning
    # `busy_timeout=10000`. On 19 GB the wait is minutes, not milliseconds,
    # and it happened ON the loop. Off the loop it costs a worker thread.

    _gone = await run_in_threadpool(_vodavail.fresh_verdict, preview_url)
    if _gone:
        # A wall is not an answer when the SAME broadcast has a proved mirror.
        # The switch happens BEFORE any resolve, so the user never sees the
        # wall (or a 404) and the requested second is moved onto the mirror's
        # timeline by the same offset the join uses.
        # `mirror_plan_for_source` runs yt-dlp `extract_info` INLINE per
        # candidate and joins up to six source threads with a 4.5 s budget —
        # one call can hold the loop for the whole budget plus a network
        # extract. Its result (a dict) is all the loop needs back.
        from services import cross_platform as _cp

        _ids = await run_in_threadpool(_vodavail.identity, preview_url) or ("", "")
        _mirror = await run_in_threadpool(
            _cp.mirror_plan_for_source,
            platform=str(_ids[0] or ""), video_id=str(_ids[1] or ""),
            source_url=preview_url, walled=True,
        )
        if _mirror:
            if str(_mirror.get("kind") or "") == "live":
                return await _mirror_live_response(crop_start)
            _shift = float(_mirror["offset_sec"])
            logger.info(
                "preview session mirrored url=%s -> %s offset=%.1fs",
                preview_url[:100], _mirror["url"], _shift,
            )
            preview_url = str(_mirror["url"])
            crop_start = max(0.0, crop_start + _shift)
            shifted_end = crop_end + _shift
            crop_end = shifted_end if crop_end > 0 and shifted_end > crop_start else 0.0
        else:
            logger.info(
                "preview session refused from the persisted verdict url=%s: %s",
                preview_url[:100], _gone[:200],
            )
            # THE STATUS SAYS WHICH KIND OF NO THIS IS. Both are "do not retry", so
            # the client behaves the same, but 403 (needs a signed-in, age-verified
            # account) and 404 (gone) are different facts and the UI reads them.
            # `youtube_diag.youtube_http_status` is the same table that produced the
            # verdict, so the stamp and the answer cannot disagree.
            raise HTTPException(status_code=_vodavail.verdict_status(_gone), detail=_gone)
    # Twitch clips used to be REFUSED here (a 400 added 2026-10-11, when the
    # clip URL drained into the Twitch VOD chain and answered 500 after 8,034
    # ms). That refusal outlived its reason: resolve_stream_info has resolved
    # clips on the signed GQL path ever since, returning a single progressive
    # MP4 that the proxy serves at `stream.mp4` (the "progressive sources
    # (Twitch clips)" contract). Measured 2026-11-09: the 400 was the ONLY
    # thing standing between a clip click and a working preview.
    # mark the URL the user is actively previewing in a context var so
    # stale warm jobs (channel-list scroll-over, hover) yield INFO_EXECUTOR
    # workers instead of stampeding the backend.
    from services.preview_service import set_active_youtube_preview
    set_active_youtube_preview(preview_url)
    try:
        import time as _time
        t0 = _time.monotonic()
        # A WARM ROW'S CREATE IS A DISK READ, NOT A RESOLVE. `create_session`
        # already short-circuits the resolve for a Twitch/Kick warm head (and
        # reads the YouTube snapshot), but it still pays the pending shell, the
        # PREVIEW_EXECUTOR hop, the adoption, the manager sweep and a full
        # session-JSON rewrite — and this route's own comments record that hop
        # answering in seconds when its pool is starved. Measured 2026-11-09
        # (gate `--phase`, 76.6% box load): the server answered this POST in
        # 29-159 ms while the BROWSER queued it for 240-3 996 ms, i.e. the
        # request itself is the cost. A row whose warm is on disk answers here
        # with the same body `GET warm/status?session=1` builds, in single-digit
        # ms, and a cold row keeps the unchanged pending path below.
        from services.preview.session import (
            UnservableSession,
            create_warm_session,
            warm_session_available,
        )
        def _warm_click() -> Optional[object]:
            """The whole warm click's disk + DB work, off the loop thread.

            `warm_session_available` globs/reads up to 800 snapshot files and
            `create_warm_session` rewrites the session registry; `forget` is a
            write that waits `_lock` behind a 10 s busy_timeout. `_preview_
            session_response` reads a playlist with `.read_text()` and scans
            segment dirs. None of these belong on the event loop: the 160.9 s
            freeze began with a poll of the sibling route that did the same
            work inline. Return the built response so the body shape is
            unchanged and the loop only ever awaits a future.
            """
            if not warm_session_available(preview_url, req.prefer_height):
                return None
            try:
                warm = create_warm_session(preview_url, req.prefer_height)
            except UnservableSession as exc:
                logger.info(
                    "preview warm create refused url=%s: %s — taking the pending path",
                    preview_url[:80],
                    exc,
                )
                return None
            from services.preview_timing import log_server_session_created

            warm_ms = (_time.monotonic() - t0) * 1000.0
            log_server_session_created(warm, resolve_ms=warm_ms)
            _vodavail.forget(preview_url)
            _mark_mirror(warm)
            # A WARM HIT IS STILL AN OPEN: the row must be exempt from the
            # rank prune and first in the next plan, otherwise the newly
            # created warm is evicted behind the owner's back. The kickoff
            # inside the note is a no-op here (its head is on disk).
            from services.preview.warm_refresher import note_preview_resolve

            note_preview_resolve(preview_url, getattr(warm, "platform", "") or "")
            return _preview_session_response(warm, warm_ms, warm_session_used=True)

        warm_response = await run_in_threadpool(_warm_click)
        if warm_response is not None:
            return warm_response
        # INSTANT CREATE. The POST used to hold this response for the whole
        # cold YouTube resolve (10.4-13.6 s measured through the Vite proxy).
        # Every timeout tried on that wait made it worse — 4 s failed 100% of
        # cold clicks, 8 s cut the 10-13 s ones, 15 s just made failure rarer.
        # The wait was never the extract's fault: 8-13 s IS the honest cost of
        # an unauthenticated resolve. The defect was putting it in front of the
        # user's click.
        #
        # create_session_pending registers the session immediately and resolves
        # on its own pool. It waits 2.5 s inline for a resolve that is already
        # close (a warm snapshot lands in 0-47 ms; a dead Twitch VOD answers in
        # ~2.7 s) so those keep returning a COMPLETE body, and a failure that
        # lands in that window keeps its real status code. A cold YouTube
        # resolve (8-13 s) exceeds it and the POST answers with
        # resolving=true immediately; the client polls, then refetches
        # GET /api/preview/session/{id} and continues with that body.
        create_future = asyncio.get_running_loop().run_in_executor(
            PREVIEW_EXECUTOR,
            lambda: create_session_pending(
                preview_url,
                crop_start,
                crop_end,
                prefer_height=req.prefer_height,
            ),
        )
        try:
            # Pure watchdog: create_session_pending does no network I/O in this
            # thread and cannot block past its own registration, so this only
            # fires if the executor is starved by something else.
            session = await asyncio.wait_for(create_future, timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning(
                "preview session registration starved (executor busy) url=%s",
                preview_url[:100],
            )
            raise HTTPException(
                status_code=503,
                detail="Preview is busy — try again.",
            )
        # A resolve that FAILED inside the inline window still answers with its
        # real status code and message (404 "VOD removed", 503 + Retry-After
        # "temporarily restricted"). Deferring every failure to the poll would
        # have turned all of them into one generic "no response" string.
        resolve_exc = getattr(session, "resolve_exc", None)
        if resolve_exc is not None:
            raise resolve_exc
        _mark_mirror(session)
        resolve_ms = (_time.monotonic() - t0) * 1000.0
        from services.preview_timing import log_server_session_created
        log_server_session_created(session, resolve_ms=resolve_ms)
        # A stored gone-verdict is cleared by the resolve pipeline itself
        # (_resolve_pending_session), which is the writer for every resolve.
        # The badge fields this session's response will read, filled AFTER the
        # player has its `master_url` — the same fire-and-forget shape as the
        # transcribe bump below, and on the same dedicated pool so an archive
        # burst can only ever cost the badges their first paint, never the body.
        _caps_fut = asyncio.get_running_loop().run_in_executor(
            _BUMP_POOL, lambda: _preview_caps_warm(session)
        )
        _BUMP_PENDING.add(_caps_fut)
        _caps_fut.add_done_callback(_BUMP_PENDING.discard)

        # Gap 1: the priority-transcribe bump is a pure side effect — it used
        # to run *inside* the response path and blocked 43s on the archive DB
        # global lock during scheduler commit bursts (observed 08:44 probe:
        # create 16s, response 59s). Fire-and-forget on INFO_EXECUTOR instead;
        # the worker picks the job up whenever the enqueue lands.
        def _bump_transcribe():
            try:
                _priority_transcribe_for_preview(session)
            except Exception:
                logger.warning(
                    "preview priority transcribe failed id=%s",
                    session.session_id[:8],
                    exc_info=True,
                )

        # ON A POOL OF ITS OWN, not INFO_EXECUTOR.
        #
        # Measured 2026-10-13 with py-spy while the API was unresponsive and my
        # driver was creating a preview session every 1.5 s. Every INFO_EXECUTOR
        # worker was parked on:
        #
        #   Thread "info_0".."info_4" (idle):
        #       execute (services/archive_db.py:1787)
        #       _priority_transcribe_for_preview (routers/preview.py:511)
        #       _bump_transcribe (routers/preview.py:601)
        #
        # while "boot-maintenance" held the write lock in dedupe_messages. The fire
        # and forget above is right, but it shares INFO_EXECUTOR with the response
        # itself (line 611 below, _preview_session_response), so 24 pending bumps
        # - each able to wait the full 10 s busy_timeout - queue the response behind
        # them. The comment above already records the earlier symptom of this same
        # defect ("create 16s, response 59s"); this is its second half.
        #
        # A dedicated 3-worker pool means the bump can starve, and the preview
        # the user asked for still answers immediately.
        _bump_fut = asyncio.get_running_loop().run_in_executor(
            _BUMP_POOL, _bump_transcribe
        )
        _BUMP_PENDING.add(_bump_fut)
        _bump_fut.add_done_callback(_BUMP_PENDING.discard)

        # THE RESPONSE ITSELF MUST ALSO NAME ITS OWN QUEUE WAIT.
        #
        # `session_created` is logged before this hop, and on 2026-11-07 the vod
        # arm measured a POST that logged it and then never answered inside the
        # harness' 12 s window (no uvicorn access line at all, no client mark
        # after `player_box`, `video.src` empty). The remaining budget between
        # that log line and the socket is this executor hop plus the builder, so
        # both are timed: `queue_ms` is a starved INFO_EXECUTOR, `build_ms` is
        # the builder above (its archive lookups warn on their own).
        _t_sched = _time.monotonic()
        _build_started = [0.0]
        _build_done = [0.0]

        def _build() -> PreviewSessionResponse:
            _build_started[0] = _time.monotonic()
            try:
                return _preview_session_response(session, resolve_ms)
            finally:
                _build_done[0] = _time.monotonic()

        response = await asyncio.get_running_loop().run_in_executor(
            INFO_EXECUTOR, _build,
        )
        _queue_ms = max(0.0, (_build_started[0] - _t_sched) * 1000.0)
        _build_ms = max(0.0, (_build_done[0] - _build_started[0]) * 1000.0)
        if _queue_ms + _build_ms >= _RESPONSE_BUILD_SLOW_MS:
            logger.warning(
                "preview response delayed queue_ms=%.0f build_ms=%.0f sid=%s url=%s",
                _queue_ms,
                _build_ms,
                session.session_id,
                preview_url[:80],
            )
        _kickoff_clip_metadata(session, preview_url)
        return response
    except HTTPException:
        # Already-shaped responses (e.g. the 504 create hard-timeout) must not
        # be re-wrapped by the generic handler below into a 500.
        raise
    except KickNotFound as e:
        # Kick said 404 for a thing that does exist in our archive (293 merged
        # live recordings had their upstream removed). That is "gone", not a
        # bad request, and the message must name the VOD — not the channel.
        # The marker write lives in the resolve pipeline, which is where this
        # exception is actually born (deferred resolves never reach this handler).
        logger.info("preview: upstream gone url=%s: %s", preview_url[:100], e)
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        logger.warning("preview session rejected url=%s: %s", preview_url[:100], e)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # LOG IT FIRST. Before this line the generic handler swallowed the exception
        # type and message entirely, so a 500 "Preview failed — try again." carried no
        # signal about its own cause. Measured 2026-10-13: 10 consecutive
        # POST /api/preview/session 500s in the log, no traceback anywhere, while the
        # SAME create_session() call returned a valid session in a fresh process. The
        # defect is not that this handler is broad - it must be - it is that it was
        # silent, which made the difference between the live process and a fresh one
        # unobservable. exc_info=True is one line and turns this failure class into
        # something diagnosable instead of a loop of guesses.
        logger.warning(
            "preview session create failed url=%s: %s: %s",
            preview_url[:100],
            type(e).__name__,
            str(e)[:400],
            exc_info=True,
        )
        # A Twitch VOD that Twitch itself reports as having no playable source
        # is TERMINAL, and must not be dressed as "try again": the client
        # retries that wording twice, so a dead VOD cost 3 POSTs x ~13-19s
        # before the spinner stopped (measured 2026-10-11, VOD 2883275549).
        # 404 plus the explicit message also matches the client permanent-
        # failure regex, which is what makes the retry stop.
        # A Kick gate freeze / 429 run is TRANSIENT and NAMED: the gate knows
        # exactly how long it will last. Falling through to the YouTube mapper
        # turned it into a 500 "Preview failed" (measured 2026-11-07: a Kick VOD
        # pasted while the gate was armed answered 500 after 7 ms, and the card
        # arm reported a bare `NO MEDIA`), which tells the user neither that it
        # is transient nor that anything drained.
        from services.kick_api_service import KickGateError, KickRateLimitError
        if isinstance(e, (KickGateError, KickRateLimitError)):
            from services import kick_gate

            wait_s = int(kick_gate.gate_remaining_sec()) or 60
            logger.warning(
                "preview session gated url=%s kind=%s wait=%ss",
                preview_url[:100], type(e).__name__, wait_s,
            )
            raise HTTPException(
                status_code=503,
                detail=str(e),
                headers={"Retry-After": str(wait_s)},
            )
        from services.twitch_gql_service import TwitchVodUnavailable
        if isinstance(e, TwitchVodUnavailable):
            # The verdict path above handles an ALREADY-stamped wall. This arm
            # catches a wall learned during THIS resolve (the stamp is written
            # on the resolve thread), so a first click never sees the 404 either.
            if _mirror is None and "youtube.com" not in (req.url or "").lower():
                from services import cross_platform as _cp

                _ids = await run_in_threadpool(_vodavail.identity, preview_url) or ("", "")
                _mirror = await run_in_threadpool(
                    _cp.mirror_plan_for_source,
                    platform=str(_ids[0] or ""), video_id=str(_ids[1] or ""),
                    source_url=preview_url, walled=False,
                )
            if _mirror:
                if str(_mirror.get("kind") or "") == "live":
                    return await _mirror_live_response(crop_start)
                _shift = float(_mirror["offset_sec"])
                logger.info(
                    "preview session wall retried on mirror url=%s -> %s offset=%.1fs",
                    preview_url[:100], _mirror["url"], _shift,
                )
                _new_start = max(0.0, crop_start + _shift)
                _new_end = crop_end + _shift
                retry = req.model_copy(update={
                    "url": str(_mirror["url"]),
                    "crop_start": _new_start,
                    "crop_end": (
                        _new_end if crop_end > 0 and _new_end > _new_start else 0.0
                    ),
                })
                response = await preview_create_session(retry)
                response.mirrored_from = str(_mirror.get("mirrored_from") or "")
                response.mirror_offset_sec = _shift
                response.mirror_platform = str(_mirror.get("platform") or "")
                response.mirror_kind = str(_mirror.get("kind") or "vod")
                response.mirror_dvr_start_sec = float(_mirror.get("dvr_start_sec") or 0.0)
                response.mirror_note = _mirror_note()
                inner = get_session(getattr(response, "session_id", ""))
                if inner is not None:
                    _mark_mirror(inner)
                return response
            logger.warning(
                "preview session rejected url=%s status=404 msg=%s",
                preview_url[:100], e,
            )
            # No proved mirror: keep the terminal answer. The next click can
            # answer from the stored verdict in ~ms instead of paying this
            # resolve again (measured 9.0 s per click on 2883275549); the
            # write belongs to _resolve_pending_session, the sole writer.
            raise HTTPException(status_code=404, detail=str(e))
        # One structured-playability lookup for both the status and the message,
        # so a probe landing between two lookups cannot pair a 404 with "try
        # again" (or a 503 with "This video is unavailable.").
        status, message = youtube_error_response(e, preview=True, url=preview_url)
        logger.warning("preview session rejected url=%s status=%d msg=%s", preview_url[:100], status, message)
        # 404 = terminal (removed / private / does not exist) and the resolve
        # pipeline marks the row; 503 = the transient bot gate and is never
        # remembered. Same classification in one place: vod_availability.
        headers = {}
        if status == 503:
            # Gap 1: transient YouTube gate — the 30s negative cache makes an
            # immediate retry cheap; tell the client when to come back.
            headers["Retry-After"] = "30"
        raise HTTPException(status_code=status, detail=message, headers=headers)


@router.post("/api/preview/live")
async def preview_live(req: LivePreviewRequest):
    """Open a preview session for a currently-live HLS stream.

    The frontend fetches the master playlist + headers via ``/api/live/{platform}``
    and posts them here — bypasses InnerTube/yt-dlp because live HLS lives on
    token-protected CDNs (usher.ttvnw.net, manifest.googlevideo.com, etc.) those
    extractors can't resolve. Trim + download work the same as any VOD session:
    the live master is registered under the standard preview proxy.
    """
    url = (req.url or "").strip()
    platform = (req.platform or "").strip() or "Unknown"
    if not url:
        raise HTTPException(status_code=400, detail="Live preview requires a master.m3u8 url")
    # User-facing guard: this POST historically accepted ANY http(s) URL and
    # returned a session that dies later with an unexplained playback error —
    # pasting a channel page (twitch.tv/xqc) served the Twitch HTML through
    # master.m3u8 with HTTP 200, and hls.js failed silently. Reject non-HLS
    # playlists here with an actionable reason instead.
    if not _is_playlist_url(url):
        raise HTTPException(
            status_code=400,
            detail=(
                "Live preview requires an HLS playlist URL ending in .m3u8 "
                "(usher.ttvnw.net, playback.live-video.net, googlevideo master.m3u8) — "
                f"got {url!r}. Channel/video page URLs are not playable; resolve the "
                "HLS master via GET /api/live/{platform} first (login=|slug=|handle=)."
            ),
        )

    # SINGLE-FLIGHT. One click produces three identical POSTs: App.tsx's hover
    # pre-warm (fires while the pointer is over the badge), the popup's own
    # create (it only consumes a pre-warm that has ALREADY resolved, so it does
    # not join one in flight), and - in dev - React StrictMode's double effect.
    # Measured 2026-10-24 on this box: three concurrent identical POSTs took
    # 2,060/2,112/2,123 ms, while one alone takes 314 ms - i.e. the same upstream
    # resolution ran three times and each paid for the other two. The three
    # callers already share one session when a pre-warm resolves (the popup
    # consumes it), so returning the same session to all three is the existing
    # contract, not a new one.
    #
    # The join is keyed on what actually identifies the work: platform + URL +
    # vod_url. A joiner receives the leader's response object; it never starts a
    # second session and never cancels the leader (asyncio.shield), because a
    # client-side stall-guard abort must not take the shared resolution with it.
    key = f"{platform}\x1f{url}\x1f{req.vod_url or ''}"
    leader = _LIVE_CREATE_INFLIGHT.get(key)
    if leader is not None:
        outcome = await asyncio.shield(leader)
        status_code, payload = outcome
        if status_code != 200:
            raise HTTPException(status_code=status_code, detail=payload)
        return payload

    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _LIVE_CREATE_INFLIGHT[key] = fut
    try:
        # Where a slow live click spends its seconds is not visible from the arm:
        # `POST /api/preview/live` answering 3.8 s later (measured 2026-10-30,
        # live#1 trace +28ms -> +3 784ms) is either LIVE_EXECUTOR queueing or the
        # upstream chain itself, and the two want opposite fixes. The stamp below
        # separates them, for a slow create only.
        _t_submit = time.monotonic()
        _t_started = [0.0]

        def _create_with_stamp():
            _t_started[0] = time.monotonic()
            return create_live_session(
                url,
                req.headers or {},
                platform,
                req.vod_url or None,
                preview_url=req.preview_url or "",
                audio_url=req.audio_url or "",
                preview_height=int(req.preview_height or 0),
                preview_ladder=req.preview_ladder or None,
                dvr_start_sec=float(req.dvr_start_sec or 0.0),
            )

        session = await asyncio.get_running_loop().run_in_executor(
            LIVE_EXECUTOR, _create_with_stamp
        )
        _t_done = time.monotonic()
        _queue_ms = (_t_started[0] - _t_submit) * 1000.0 if _t_started[0] else -1.0
        _work_ms = (_t_done - _t_started[0]) * 1000.0 if _t_started[0] else -1.0
        if (_t_done - _t_submit) > 0.5:
            logger.info(
                "live preview create TIMED id=%s platform=%s total_ms=%.0f queue_ms=%.0f work_ms=%.0f",
                session.session_id[:8], platform, (_t_done - _t_submit) * 1000.0, _queue_ms, _work_ms,
            )
        logger.info(
            "live preview session created id=%s platform=%s url=%s",
            session.session_id[:8], platform, url[:100],
        )
        response = await asyncio.get_running_loop().run_in_executor(
            INFO_EXECUTOR, lambda: _preview_session_response(session)
        )
        fut.set_result((200, response))
        return response
    except ValueError as e:
        fut.set_result((400, str(e)))
        raise HTTPException(status_code=400, detail=str(e))
    except asyncio.CancelledError:
        fut.set_result((503, "preview create cancelled"))
        raise
    except Exception as e:
        logger.warning("live preview session failed url=%s: %s", url[:100], e)
        fut.set_result((500, str(e)))
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # Pop on the leader only: the joiners have already awaited the result.
        _LIVE_CREATE_INFLIGHT.pop(key, None)


# vaft-style midroll rotation — see services/live_capture.probe_twitch_live_master.
_USHER_CHANNEL_RE = re.compile(r"/api/channel/hls/([A-Za-z0-9_]+)\.m3u8")


def _rotate_live_twitch_session(session_id: str, player_type: Optional[str]) -> dict:
    """Swap a live Twitch session to the next vaft player type, in place.

    The proxied master URL (``/api/preview/hls/{sid}/master.m3u8``) is left
    unchanged — only the upstream ``session.master_url`` is replaced, so the
    frontend reloads the same proxy path and gets the new stream. Every player
    type is probed with a fresh GQL token; if none is ad-free the embed master
    is returned with ``ad_free=False`` and the frontend pLoader strips locally.

    The response carries the session's remaining TTL (``expires_in``) so the
    client sees lifecycle state without an extra /status round-trip: sessions
    otherwise vanish silently after SESSION_TTL_SEC of no access.
    """
    from services.live_capture import (
        _TWITCH_FALLBACK_PLAYER_TYPE,
        _TWITCH_PLAYER_TYPES,
        probe_twitch_live_master,
    )
    from services.preview.session import _hosts_for_url, peek_session

    pre = peek_session(session_id)
    # Snapshot the VALUE now — pre IS the session object and get_session
    # touches last_access in place below; reading it after would report the
    # renewed (full) TTL instead of the real pre-rotate countdown.
    pre_idle = max(0.0, time.time() - pre.last_access) if pre is not None else None
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if (session.platform or "").lower() != "twitch":
        raise ValueError("Rotation is only supported for Twitch live sessions")
    match = _USHER_CHANNEL_RE.search(session.master_url or "")
    if not match:
        raise ValueError("Session master is not a Twitch usher URL")
    login = match.group(1)

    if player_type:
        if player_type not in _TWITCH_PLAYER_TYPES:
            raise ValueError(f"Unknown player type: {player_type}")
        order = (player_type,) + tuple(p for p in _TWITCH_PLAYER_TYPES if p != player_type)
    else:
        current = getattr(session, "twitch_player_type", None) or _TWITCH_FALLBACK_PLAYER_TYPE
        try:
            idx = _TWITCH_PLAYER_TYPES.index(current)
        except ValueError:
            idx = 0
        nxt = _TWITCH_PLAYER_TYPES[(idx + 1) % len(_TWITCH_PLAYER_TYPES)]
        order = (nxt,) + tuple(p for p in _TWITCH_PLAYER_TYPES if p != nxt)

    # Fresh tokens per player type (skip_cache) — vaft rotates with a new token.
    probed = probe_twitch_live_master(login, player_types=order, skip_cache=True)
    if not probed:
        raise RuntimeError(f"No usher master reachable for {login}")

    session.master_url = probed["url"]
    session.entry_url = probed["url"]
    session.allowed_hosts = _hosts_for_url(probed["url"])
    session.twitch_player_type = probed["player_type"]
    # Fresh master → any prewarm failure recorded for the previous upstream is
    # stale; the next prewarm/status poll re-records it if the new one dies.
    session.live_upstream_error = None
    # pre_idle is elapsed-seconds at peek time (pre IS the session object;
    # get_session already renewed last_access). Fallback: peek miss means the
    # caller's get_session is not the registry's — derive from the session.
    # No last_access at all (a session the registry never stamped) has nothing
    # to age against, so count it as freshly used rather than crashing.
    last_access = getattr(session, "last_access", None)
    aged_idle = max(0.0, time.time() - last_access) if last_access is not None else 0.0
    idle = pre_idle if (pre_idle is not None and pre is session) else aged_idle
    return {
        "ok": True,
        "player_type": probed["player_type"],
        "ad_free": probed["ad_free"],
        "url": probed["url"],
        "master_url": f"/api/preview/hls/{session_id}/master.m3u8",
        "headers": probed["headers"],
        "expires_in": max(0, int(SESSION_TTL_SEC - idle)),
    }


@router.post("/api/preview/live/rotate/{session_id}")
async def preview_live_rotate(session_id: str, req: LiveRotateRequest):
    """Rotate a live Twitch session to the next vaft player type (midroll defense).

    Response: ``{ok, player_type, ad_free, url, master_url, headers, expires_in}``. The
    proxied ``master_url`` already serves the rotated upstream — reload it in
    the player. Fails 404 when the session is not a Twitch live usher session
    (e.g. YouTube or the e2e synthetic master) — the frontend then keeps
    stripping, so playback never stalls.
    """
    try:
        return await asyncio.get_running_loop().run_in_executor(
            LIVE_EXECUTOR,
            lambda: _rotate_live_twitch_session(session_id, req.player_type),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.warning("live rotate failed session=%s: %s", session_id[:8], e)
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/preview/session/{session_id}/status")
async def preview_session_status(session_id: str):
    """Poll YouTube DASH mux readiness (background job started at session create).

    Every response also carries ``expires_in`` — seconds until the session is
    wiped by the idle TTL (or LRU eviction); 0 means the next cleanup sweep
    removes it. Live sessions additionally expose ``live_upstream_error``:
    the last background master/media prewarm failure ('' = healthy) — a dead
    usher/kick/googlevideo master must surface at the poll instead of leaving
    the player spinning on an all-green status.
    """
    # A poll only happens while someone is waiting on THIS preview. Mark the
    # user active so a background warm wave yields its budgets instead of
    # competing with the click (see preview_hls_master).
    from services.user_activity import mark_user_activity

    mark_user_activity()
    try:
        status = await asyncio.get_running_loop().run_in_executor(
            PREVIEW_EXECUTOR,
            lambda: preview_session_mux_status(session_id),
        )
        return PreviewSessionStatusResponse(**status)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/api/preview/session/{session_id}")
async def preview_session_snapshot(session_id: str):
    """The CURRENT full session body — same shape as the create response.

    Instant create answers before the upstream resolve finishes, so the POST
    body holds placeholders (no variants, trim_timeline=false, duration 0).
    Once the status poll says the resolve landed, the client refetches here and
    continues with THIS body: every downstream decision (playback URL kind,
    quality menu, trim window, duration) depends on fields that only exist
    after the resolve. One body-builder for both routes, so they cannot drift.
    """
    def _build():
        session = get_session(session_id)
        if not session:
            raise ValueError("Preview session not found or expired")
        return _preview_session_response(session, 0.0)

    try:
        return await asyncio.get_running_loop().run_in_executor(INFO_EXECUTOR, _build)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.post("/api/preview/session/{session_id}/seek")
async def preview_session_seek(session_id: str, req: PreviewSeekRequest):
    """Remux a window-HLS chunk around *position_sec* (large VODs mux in ≤90s slices)."""
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Preview session not found or expired")
    window_seek = getattr(session, "platform", "") in ("Twitch", "Kick")
    if not getattr(session, "dash_window_hls", False) and not window_seek:
        return {"ok": True, "prewarmed": False, "remuxed": False}
    # A seek is the owner dragging the rail: background work yields.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    loop = asyncio.get_running_loop()
    position = float(req.position_sec)

    def _kick() -> bool:
        import time as _time
        session.timing_last_seek_mono = _time.monotonic()
        session.timing_last_seek_pos = position
        if window_seek:
            # A Twitch/Kick VOD of thousands of segments is served as a moving
            # window; the seek IS the window move, so the next playlist request
            # (hls.js reloads it on seek) already covers the new position.
            return long_vod_window_seek(session_id, position)
        return youtube_window_hls_seek_remux(session_id, position)

    remuxed = await loop.run_in_executor(PREVIEW_EXECUTOR, _kick)
    if window_seek:
        log_preview_timing(
            platform=getattr(session, "platform", "Twitch"),
            surface="server",
            event="seek_requested",
            session_id=session_id,
            detail=f"pos={position:.1f}s window_moved={remuxed}",
        )
        return {"ok": True, "prewarmed": True, "remuxed": False, "windowed": True, "moved": remuxed}
    if remuxed:
        pass
    elif not _position_in_window_hls_mux(session, position) or not _window_hls_seg0_ready(session):
        schedule_youtube_window_hls_mux(session_id)
    log_preview_timing(
        platform=getattr(session, "platform", "YouTube"),
        surface="server",
        event="seek_requested",
        session_id=session_id,
        detail=f"pos={position:.1f}s remuxed={remuxed}",
    )
    return {"ok": True, "prewarmed": True, "remuxed": remuxed}


@router.post("/api/preview/session/{session_id}/refresh")
async def preview_refresh_session(session_id: str, request: Request):
    """Re-resolve expired YouTube googlevideo URLs for an active preview session."""
    prefer_height = _parse_prefer_height_query(request) or 720
    try:
        session = await asyncio.get_running_loop().run_in_executor(
            PREVIEW_EXECUTOR,
            lambda: refresh_youtube_preview_session(session_id, prefer_height=prefer_height),
        )
        return _preview_session_response(session)
    except ValueError as e:

        raise HTTPException(status_code=404, detail=str(e))

    except Exception as e:

        raise HTTPException(status_code=500, detail=_preview_user_message(e))


@router.post("/api/preview/session/{session_id}/quality")
async def preview_set_quality(session_id: str, req: PreviewQualityUpdateRequest):
    try:
        session = await asyncio.get_running_loop().run_in_executor(
            PREVIEW_EXECUTOR,
            lambda: set_session_prefer_height(session_id, req.prefer_height),
        )
        return _preview_session_response(session)
    except ValueError as e:
        # A MISSING SESSION IS 404, LIKE EVERY OTHER SESSION ROUTE IN THIS TREE.
        # This one alone answered 400, so a client could not tell "the tier you
        # asked for does not exist" (never retry — the ladder is fixed) from
        # "this session id is gone" (stop, the id will never be valid again).
        # MEASURED 2026-11-22: one popup treated the 400 as a transient tier
        # error and re-aimed itself 1 518 times over 16 minutes.
        code = 404 if "not found or expired" in str(e) else 400
        raise HTTPException(status_code=code, detail=str(e))
    except Exception as e:
    # best-effort — network errors only
        raise HTTPException(status_code=500, detail=str(e))


async def _preview_apply_prefer_height(session_id: str, prefer_height: Optional[int]) -> None:
    if not prefer_height or prefer_height <= 0:
        return
    try:
        await asyncio.get_running_loop().run_in_executor(
            PREVIEW_EXECUTOR,
            lambda: set_session_prefer_height(session_id, prefer_height),
        )
    except ValueError:
        logger.debug("preview: swallowed in a best-effort path", exc_info=True)


# A preview body is written in chunks for as long as the person watches. The
# gate that makes background work yield (services/user_activity) expires after
# QUIET_SEC (8 s), so ONE stamp at request entry covers only the first 8 s of a
# preview that runs for minutes - after that every warm wave, the archive
# scheduler and the transcript workers resume behind the very bytes the owner is
# waiting on. Stamping while bytes actually move keeps the yield for exactly as
# long as the browser is pulling, and a paused or closed preview stops asking,
# so the archive resumes on its own within QUIET_SEC.
_WATCH_STAMP_SEC = 1.0


def _watching_stream(gen):
    """Wrap a preview body iterator so each chunk re-stamps user activity.

    Accepts what the call sites already pass - the generator OBJECT returned by
    ``open_*_proxy`` - and returns an object of the same kind, so a sync body
    stays on Starlette's threadpool path and an async body stays on the loop.
    """
    from services.user_activity import mark_user_activity

    if hasattr(gen, "__aiter__"):

        async def _aiter():
            last = time.monotonic()
            try:
                async for chunk in gen:
                    now = time.monotonic()
                    if now - last >= _WATCH_STAMP_SEC:
                        mark_user_activity()
                        last = now
                    yield chunk
            finally:
                aclose = getattr(gen, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:  # noqa: BLE001 - close must never raise
                        logger.debug("preview: swallowed in a best-effort path", exc_info=True)

        return _aiter()

    def _iter():
        last = time.monotonic()
        try:
            for chunk in gen:
                now = time.monotonic()
                if now - last >= _WATCH_STAMP_SEC:
                    mark_user_activity()
                    last = now
                yield chunk
        finally:
            close = getattr(gen, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001 - close must never raise
                    logger.debug("preview: swallowed in a best-effort path", exc_info=True)

    return _iter()


async def _preview_master_response(
    session_id: str,
    range_header: Optional[str],
    prefer_height: Optional[int] = None,
    *,
    force_streaming: bool = False,
) -> Response:
    # tier changes via POST /quality only — master?prefer_height raced POST /quality
    # and cleared ytseg cache while HLS.js fetched segments (black screen / 404).
    _ = prefer_height
    loop = asyncio.get_running_loop()
    if force_streaming:
        try:
            generate, ctype, extra_headers, status, cleanup = await loop.run_in_executor(
                PREVIEW_STREAM_EXECUTOR,
                lambda: open_progressive_proxy(session_id, range_header),
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PreviewMuxPending as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
        response_headers = dict(extra_headers or {})
        if ctype and ctype != "application/octet-stream":
            response_headers.setdefault("Content-Type", ctype)
        return StreamingResponse(
            _watching_stream(generate()),
            media_type=ctype or "application/octet-stream",
            status_code=status,
            headers=response_headers,
            background=BackgroundTask(cleanup),
        )
    try:
        data, ctype, extra_headers, status = await loop.run_in_executor(
            PREVIEW_STREAM_EXECUTOR, proxy_master, session_id, range_header
        )
    except UpstreamPreviewUnavailable as e:
        raise HTTPException(
            status_code=503,
            detail=str(e),
            headers={"Retry-After": "30"},
        )
    except PreviewMasterUnavailable as e:
        # The session EXISTS but its playback state could not be rebuilt right
        # now (upstream resolve down). A 404 here means "the session is gone"
        # to the client, which destroys it; a retryable 503 lets hls.js retry
        # the manifest while the session (and its crop window) survives.
        raise HTTPException(
            status_code=503,
            detail=str(e),
            headers={"Retry-After": "1"},
        )
    except PreviewProgressiveReady as e:
        # 409 is the instruction both players already act on: "this session is
        # progressive - use stream.mp4". This is the RACE arm of the kind check
        # above (the session flipped between the kind read and the proxy call);
        # without this branch it fell into `except Exception` and answered 500.
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=_preview_user_message(e))
    body: any = data
    response_headers = dict(extra_headers or {})
    response_headers.setdefault("Cache-Control", "no-cache")
    if ctype and ctype != "application/octet-stream":
        response_headers.setdefault("Content-Type", ctype)
    return Response(
        content=body,
        media_type=ctype or "application/octet-stream",
        status_code=status,
        headers=response_headers,
    )


_PLAYLIST_GZIP_MIN_BYTES = 1024


def _hls_proxy_http_error(msg: str) -> HTTPException:
    """Map a proxy RuntimeError message to the HTTP answer the player deserves.

    Split out of the route so the mapping is testable without driving a whole
    preview session: a wrong branch here is invisible in a latency probe and
    reads as "the stream is broken" to the user.
    """
    if "exceeds size limit" in msg or "byte cap" in msg:
        return HTTPException(status_code=413, detail=msg)
    if "googlevideo" in msg.lower() or "ffmpeg failed" in msg.lower():
        return HTTPException(
            status_code=503,
            detail=msg,
            headers={"Retry-After": "1"},
        )
    # An upstream stall is a retry-me condition, not a broken session: the
    # playlist path raises this only after it failed to serve a cached or
    # stale-but-usable rung (measured stalls: 2-20 s TTFB on Twitch's playlist
    # host). hls.js retries a 5xx promptly; a 502 reads the same to it but
    # loses the explicit Retry-After contract.
    # A HEADER STALL IS THE SAME CONDITION AS A BODY STALL, and it used to fall
    # through to 502 because `UpstreamTtfbTimeout`'s message says "no response
    # headers within Ns" — neither "stalled" nor "timed out". The streaming
    # playlist path raises it RAW (only the buffered path wraps it in
    # "Upstream playlist stalled: …"), so the player got a 502 with no
    # Retry-After for the one failure that is by definition retry-me.
    if (
        "stalled" in msg.lower()
        or "timed out" in msg.lower()
        or "no response headers" in msg.lower()
    ):
        return HTTPException(
            status_code=503,
            detail=msg,
            headers={"Retry-After": "1"},
        )
    return HTTPException(status_code=502, detail=msg)


def _playlist_response(
    request: Request,
    data,
    ctype: Optional[str],
    status: int,
    extra_headers: Optional[dict],
) -> Response:
    """Answer a proxied media playlist, gzipped when it is worth it.

    A 12-hour Twitch VOD's media playlist is ~430 KB of text listing 3 329
    segments, and the browser downloads and parses ALL of it before it can ask
    for the first fragment — measured 2026-10-28 on the vod arm: the playlist
    resource took 472–1 090 ms of the 3 485–5 937 ms to first frame, second only
    to the 917 KB first segment. Playlists are `#EXTM3U` text, so gzip takes it
    to ~1/20th of the bytes with no protocol change: hls.js uses XHR, and the
    browser decompresses `Content-Encoding: gzip` transparently.

    Deliberately narrow, because this route also carries video fragments:
    only text that actually starts with `#EXTM3U`, only at or above
    `_PLAYLIST_GZIP_MIN_BYTES` (live rungs are ~4 KB and not worth the CPU), and
    only when the client advertised gzip. Everything else is returned verbatim
    through the same headers as before.
    """
    import gzip as _gzip

    headers = dict(extra_headers or {})
    # A PROXIED PLAYLIST IS NEVER CACHEABLE. Measured 2026-11-11 on a live Kick
    # session reused by the live dedupe for eight minutes: the popup came up
    # against the session with three stale segment ids and
    # `/resource?id=…` answered `404 Unknown preview resource` for every one of
    # them, because the media playlist had been served WITHOUT a Cache-Control
    # (`curl -I` showed no such header) and the browser was free to hand hls.js
    # its heuristic copy of an eight-minute-old body. The ids in a live media
    # playlist are a window over a moving edge: a cached body is a body of dead
    # ids. `no-store` is what makes every reload the CURRENT window.
    # CASE-INSENSITIVE, or upstream's own `cache-control: public, max-age=3600`
    # survives beside ours and wins: measured 2026-11-11, the media playlist still
    # answered `public, max-age=3600` after the first attempt at this fix.
    for key in [k for k in headers if k.lower() == "cache-control"]:
        headers.pop(key, None)
    headers["Cache-Control"] = "no-store"
    accepts = "gzip" in (request.headers.get("accept-encoding") or "").lower()
    raw = data if isinstance(data, (bytes, bytearray)) else None
    if (
        accepts
        and raw is not None
        and len(raw) >= _PLAYLIST_GZIP_MIN_BYTES
        and raw.lstrip()[:7] == b"#EXTM3U"
    ):
        packed = _gzip.compress(bytes(raw), 6)
        if len(packed) < len(raw):
            # Content-Length must describe the ENCODED body; FastAPI sets it from
            # `content`, so drop any upstream copy before handing it the packed
            # bytes (a stale length makes the browser truncate the playlist).
            for stale in ("content-length", "content-encoding"):
                for key in [k for k in headers if k.lower() == stale]:
                    headers.pop(key, None)
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
            return Response(
                content=packed,
                media_type=ctype or "application/vnd.apple.mpegurl",
                status_code=status,
                headers=headers,
            )
    return Response(
        content=data,
        media_type=ctype or "application/vnd.apple.mpegurl",
        status_code=status,
        headers=headers,
    )


@router.get("/api/preview/hls/{session_id}/master.m3u8")
async def preview_hls_master(session_id: str, request: Request):
    # The player pulling the manifest IS the person watching. Marking it makes
    # every background loop (channel warm waves, the archive scheduler) yield:
    # measured 2026-10-21, a warm storm held the app's own master request past
    # hls.js's 10 s manifestLoadingTimeOut, so the preview died with "Sem
    # resposta do servidor" while the backend was busy doing work nobody asked
    # for.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    loop = asyncio.get_running_loop()
    try:
        kind = await loop.run_in_executor(
            PREVIEW_EXECUTOR, preview_session_kind, session_id
        )
    except RuntimeError as e:
        # `preview_session_kind` runs the persisted-session recovery, and a
        # recovery that cannot re-resolve (upstream down) raised straight
        # through this route as a 500. The session still exists and the retry
        # may succeed, so say so instead of looking like a crash.
        logger.warning("preview master recovery failed id=%s: %s", session_id[:8], e)
        raise HTTPException(
            status_code=503,
            detail="Preview session is being rebuilt — retry",
            headers={"Retry-After": "1"},
        )
    if kind == "progressive":
        # A progressive session has NO master playlist: its media is the source
        # MP4, and this endpoint used to answer by streaming that file. The
        # browser got HTTP 200 and then hls.js waited for a playlist that never
        # came, timing out at 10 s per attempt — measured 2026-10-21, with a
        # 9 GB body queued behind a 291-byte header. Answer with the FACT
        # instead: the client refetches the session body and switches to
        # /stream.mp4, and a stale client fails in milliseconds.
        raise HTTPException(
            status_code=409,
            detail="Preview session is progressive - use stream.mp4",
        )
    return await _preview_master_response(
        session_id,
        request.headers.get("range"),
        _parse_prefer_height_query(request),
        force_streaming=False,
    )


@router.get("/api/preview/hls/{session_id}/stream.mp4")
async def preview_stream_mp4(session_id: str, request: Request):
    """Progressive MP4 proxy — streams googlevideo/CDN with forwarded Range headers."""
    # A progressive session has no master playlist to stamp the click (that route
    # answers 409 for it), so this IS the request that says "a person is
    # watching" - and _watching_stream keeps saying it while the body moves.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    return await _preview_master_response(
        session_id,
        request.headers.get("range"),
        _parse_prefer_height_query(request),
        force_streaming=True,
    )


@router.get("/api/preview/hls/{session_id}/resource")
async def preview_hls_resource(session_id: str, request: Request, id: Optional[str] = None):
    # HLS playback is a stream of these: manifest, then one per segment. The
    # master is fetched once, so without this stamp the app stops counting the
    # preview as "in use" 8 s in (services/user_activity.QUIET_SEC) and every
    # background chokepoint resumes behind the segment the player is waiting on.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    range_header = request.headers.get("range")
    loop = asyncio.get_running_loop()
    try:
        upstream = await loop.run_in_executor(
            PREVIEW_STREAM_EXECUTOR, lambda: resolve_upstream(session_id, id),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    try:
        if upstream.startswith(WINDOW_HLS_MARKER):
            # window-playlist → dynamic media playlist, window-seg-NNN → local .ts
            generate, ctype, extra_headers, status, cleanup = await loop.run_in_executor(
                PREVIEW_STREAM_EXECUTOR,
                lambda: open_youtube_window_hls_proxy(session_id, id, range_header),
            )
            response_headers = dict(extra_headers or {})
            if ctype and ctype != "application/octet-stream":
                response_headers.setdefault("Content-Type", ctype)
            return StreamingResponse(
                _watching_stream(generate()),
                media_type=ctype or "application/octet-stream",
                status_code=status,
                headers=response_headers,
                background=BackgroundTask(cleanup),
            )
        if upstream.startswith(REPLAY_HLS_MARKER):
            # replay-playlist → ENDLIST snapshot of the archive media playlist
            generate, ctype, extra_headers, status, cleanup = await loop.run_in_executor(
                PREVIEW_STREAM_EXECUTOR,
                lambda: open_replay_hls_proxy(session_id, id, range_header),
            )
            response_headers = dict(extra_headers or {})
            if ctype and ctype != "application/octet-stream":
                response_headers.setdefault("Content-Type", ctype)
            return StreamingResponse(
                _watching_stream(generate()),
                media_type=ctype or "application/octet-stream",
                status_code=status,
                headers=response_headers,
                background=BackgroundTask(cleanup),
            )
        if _is_playlist_url(upstream):
            data, ctype, extra_headers, status = await loop.run_in_executor(
                PREVIEW_STREAM_EXECUTOR,
                lambda: proxy_playlist(session_id, upstream),
            )
            return _playlist_response(
                request, data, ctype, status, extra_headers,
            )
        if _is_rangeable_cdn_media(upstream):
            generate, ctype, extra_headers, status, cleanup = await loop.run_in_executor(
                PREVIEW_STREAM_EXECUTOR,
                lambda: open_segment_proxy(session_id, upstream, range_header),
            )
            response_headers = dict(extra_headers or {})
            if ctype and ctype != "application/octet-stream":
                response_headers.setdefault("Content-Type", ctype)
            return StreamingResponse(
                _watching_stream(generate()),
                media_type=ctype or "application/octet-stream",
                status_code=status,
                headers=response_headers,
                background=BackgroundTask(cleanup),
            )
        data, ctype, extra_headers, status = await loop.run_in_executor(
            PREVIEW_STREAM_EXECUTOR,
            lambda: proxy_segment(session_id, upstream, range_header, join_wait=LIVE_SEGMENT_JOIN_WAIT_SEC),
        )
        response_headers = dict(extra_headers or {})
        if ctype and ctype != "application/octet-stream":
            response_headers.setdefault("Content-Type", ctype)
        return Response(
            content=data,
            media_type=ctype or "application/octet-stream",
            status_code=status,
            headers=response_headers,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except StalePreviewUrls as e:
        raise HTTPException(status_code=409, detail=str(e))
    except PreviewMuxPending as e:
        raise HTTPException(
            status_code=503,
            detail=str(e),
            headers={"Retry-After": "1"},
        )
    except RuntimeError as e:
        # A 5xx THE PLAYER READS AS "STREAM DEAD" MUST BE READABLE IN THE LOG.
        # This route used to answer 502 with no line at all: measured
        # 2026-11-26, three 502s on one level id (18:48:48, 18:49:16, 18:49:18)
        # left NOTHING under them, so naming the failure meant reproducing the
        # click with an instrumented build. Name the session, the resource, the
        # resolved upstream URL and the exception here — one line, always.
        logger.warning(
            "preview resource 5xx session=%s id=%s upstream=%s error=%s: %s",
            session_id[:8],
            id or "-",
            str(upstream)[:100],
            type(e).__name__,
            str(e)[:300],
            exc_info=True,
        )
        raise _hls_proxy_http_error(str(e))
    except Exception as e:
        logger.warning(
            "preview resource failed session=%s id=%s upstream=%s error=%s: %s",
            session_id[:8],
            id or "-",
            str(upstream)[:100],
            type(e).__name__,
            str(e)[:300],
            exc_info=True,
        )
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/preview/session/{session_id}/timeline")
async def preview_live_timeline(session_id: str):
    """Coverage of the session's TEMPORARY live recording, in wall-clock epoch.

    The frontend maps a media position to a wall instant through the playlist's
    PDT anchors (`liveDelay()`), so this reports the same units and the UI never
    invents a second timeline. `now` lets the client draw the unseekable gap up to
    the live edge even before the next fragment lands.
    """
    from services.preview import live_dvr

    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Preview session not found or expired")
    loop = asyncio.get_running_loop()
    dvr = await loop.run_in_executor(PREVIEW_EXECUTOR, live_dvr.coverage, session)
    dbg = await loop.run_in_executor(PREVIEW_EXECUTOR, live_dvr.stats, session)
    return {"dvr": dvr, "now": time.time(), "is_live": bool(getattr(session, "is_live", False)), "recorder": dbg}


@router.get("/api/preview/session/{session_id}/dvr.m3u8")
async def preview_live_dvr_playlist(session_id: str):
    """Finished HLS playlist over what this session recorded (replay only)."""
    from services.preview import live_dvr

    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Preview session not found or expired")
    loop = asyncio.get_running_loop()
    body = await loop.run_in_executor(PREVIEW_EXECUTOR, live_dvr.build_playlist, session)
    if body is None:
        raise HTTPException(status_code=404, detail="Nothing recorded yet")
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/api/preview/session/{session_id}/dvr/{name}")
async def preview_live_dvr_segment(session_id: str, name: str):
    from services.preview import live_dvr

    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Preview session not found or expired")
    loop = asyncio.get_running_loop()
    body = await loop.run_in_executor(PREVIEW_EXECUTOR, live_dvr.open_segment, session, name)
    if body is None:
        raise HTTPException(status_code=404, detail="Fragment not recorded")
    return Response(content=body, media_type="video/mp2t")


@router.delete("/api/preview/session/{session_id}")
async def preview_delete_session(session_id: str):
    loop = asyncio.get_running_loop()
    # Capture the URL before deleting so we can clear the active-preview marker.
    from services.preview_service import get_session, set_active_youtube_preview
    sess = get_session(session_id)
    if sess is not None:
        from services.preview import live_dvr

        try:
            live_dvr.forget(sess)
        # Teardown must never fail a delete; the marker records the argument.
        except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT
            pass
    await loop.run_in_executor(PREVIEW_EXECUTOR, delete_session, session_id)
    if sess is not None:
        set_active_youtube_preview(None)
    return {"ok": True}
