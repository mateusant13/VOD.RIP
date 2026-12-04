"""Live-stream info and DVR endpoints."""

import asyncio
import copy
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import AsyncGenerator, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from services.content_key import channel_identity
from services.live_events import (
    CHAT_PLATFORM_KWARG,
    KEEPALIVE_SEC,
    PLATFORMS,
    attach_mux_session,
    get_mux_session,
)

from deps import settings_mgr
from services import hidden_spawn
from services import kick_api_service, twitch_gql_service
from services import live_capture as live_capture_module
from services.live_capture import (
    kick_live_info,
    twitch_live_info,
    youtube_live_info,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["live"])
_PLATFORM_LABEL = {"kick": "Kick", "twitch": "Twitch", "youtube": "YouTube"}


class LiveStatus(BaseModel):
    is_live: bool
    platform: str
    title: str = ""
    viewers: int = 0
    url: str = ""
    headers: dict = {}
    type: str = "hls"
    reason: Optional[str] = None
    # The rendition the PREVIEW should open with, when it differs from `url`
    # (YouTube live publishes one signed m3u8 per quality). `url` stays the
    # best stream: the download route records archives and must not inherit a
    # preview ceiling. Empty = no separate rendition, use `url`.
    preview_url: str = ""
    preview_height: int = 0
    audio_url: str = ""
    # Every rung the preview may climb to, OPENING RUNG FIRST. YouTube live
    # publishes one muxed m3u8 per quality: the stream carries its own audio,
    # so a preview that names only `preview_url` and no ladder gives the popup a
    # single video-only rendition and the player decodes NO audio (measured
    # 2026-11-15: `audioBytes=0` on `live#1:hold` after 20 s of playback).
    preview_ladder: List[dict] = []
    # Why a NOT-live answer is not "offline": a price on being refused (Kick
    # Cloudflare gate). Both fields default to empty/zero, so every existing
    # is_live=false consumer keeps working untouched.
    reason_code: str = ""
    retry_after_sec: int = 0


class LiveDownloadRequest(BaseModel):
    url: str
    platform: str
    title: str
    channel: str = ""
    headers: dict = {}


# ---------------------------------------------------------------------------
# Live captions (real-time ASR captions for the livestream popup)
# ---------------------------------------------------------------------------
#
# (platform, channel) polls the live audio-only HLS rendition, buffers ~2s
# windows and sends each decoded window to the optional ASR runtime over
# loopback. The runtime download is triggered only when the user opens the
# stream; the /available probe reports whether it is already installed.
#
# The caption BLOCK stream is not an endpoint any more: captions ride the
# page's single multiplexed stream (services/live_events.py), together with
# live chat, because the per-popup EventStreams were exhausting Chrome's
# six-socket budget for the origin and freezing the whole app.
@router.get("/live/captions/available")
async def live_captions_available(
    platform: str = Query(..., description="twitch | kick | youtube"),
    channel: str = Query(..., description="channel slug / login"),
) -> dict:
    """Runtime gate probe: ``{available, pending, reason, translation_available}``.

    The popup shows the CC toggle when ``available``; ``pending`` is True when
    the ASR runtime is installed but the parakeet model is still downloading
    (proceed anyway — the worker fetches it on first use); ``reason`` explains
    any non-ready state. ``translation_available`` gates the translate-subtitle
    switch (True only when the NLLB translation model files are present).
    ``low_latency`` is appended for the subtitle timing toggle."""
    plat = (platform or "").lower()
    chan = (channel or "").strip().lower()
    if plat not in PLATFORMS or not chan:
        raise HTTPException(status_code=400, detail="platform must be one of twitch/kick/youtube and channel is required")
    # Feature gate: live-captions OFF => unavailable without burning GPU
    try:
        from services.plugin_registry import is_enabled as _feat_enabled
        if not _feat_enabled("live-subtitles"):
            return {"available": False, "pending": False, "reason": "live-subtitles plugin is disabled", "plugin_enabled": False, "translation_available": False, "low_latency": False}
    except Exception:
        return {"available": False, "pending": False, "reason": "live-subtitles plugin is disabled", "plugin_enabled": False, "translation_available": False, "low_latency": False}
    import os
    from services.live_captions import (
        LOW_LATENCY_ENV,
        captions_available,
        captions_pending,
        translation_available,
    )

    ok, reason = await asyncio.to_thread(captions_available, plat)
    pending = await asyncio.to_thread(captions_pending, plat)
    translation_ok = await asyncio.to_thread(translation_available)
    # Read from settings first, fall back to env var.
    try:
        from deps import settings_mgr
        low_latency = bool(settings_mgr.get().caption_low_latency)
    except Exception:
        low_latency = False
    if not low_latency:
        low_latency = (os.environ.get(LOW_LATENCY_ENV, "0") or "0").strip() == "1"
    return {
        "available": ok,
        "pending": pending,
        "reason": reason or None,
        # Reported separately from `available`: the popup's "enable
        # live-subtitles" prompt was gated on `available`, which is FALSE
        # precisely when the plugin is off — so the one case that needed the
        # prompt never showed it (measured 2026-11-27: the owner reported "the
        # model or whatever is not working" for a healthy ASR chain with the
        # plugin disabled).
        "plugin_enabled": True,
        "translation_available": translation_ok,
        "low_latency": low_latency,
    }
@router.get("/live/captions/blocks")
async def live_caption_blocks(
    platform: str = Query(..., description="twitch | kick | youtube"),
    channel: str = Query(..., description="channel slug / login"),
    from_: float = Query(..., alias="from", description="window start, UTC epoch seconds"),
    to: float = Query(..., description="window end, UTC epoch seconds"),
) -> dict:
    """Replay cached caption blocks when the viewer seeks back inside the
    CURRENT broadcast. Read-only over the in-memory ring buffer — it never
    starts a captioner and never transcribes, so an ASR call count taken
    before and after this endpoint is identical.
    """
    plat = (platform or "").lower()
    chan = (channel or "").strip().lower()
    if plat not in PLATFORMS or not chan:
        raise HTTPException(status_code=400, detail="platform must be one of twitch/kick/youtube and channel is required")
    if to < from_:
        raise HTTPException(status_code=400, detail="to must be >= from")
    from services.live_captions import get_caption_blocks

    return await asyncio.to_thread(get_caption_blocks, plat, chan, from_, to)


# ---------------------------------------------------------------------------
# The page's ONE live event stream (live chat + live captions multiplexed)
# ---------------------------------------------------------------------------
#
# Chrome allows six HTTP/1.1 sockets per origin and the app, the API and all
# media share one origin. A popup that opened its own EventSource per chat
# platform plus one for captions held those sockets open forever: measured
# 2026-11-19, three popups starved the origin and a 70 ms preview POST took
# 12.7 s client-side while `/api/health` (0.004 s) hung for two minutes. Every
# live subscription now rides this single stream; see services/live_events.py
# for the frame contract and the socket arithmetic.


class LiveSubsRequest(BaseModel):
    subs: List[dict] = Field(default_factory=list, description='[{"kind":"chat"|"caption","platform","channel","lang"?}]')


@router.post("/live/subs")
async def live_subs(req: LiveSubsRequest, mux: str = Query("", description="page stream id from the GET below")) -> dict:
    """Declare this page's live subscriptions (idempotent, diff-based).

    The client POSTs its full desired set; the mux adds/removes only the
    difference, so a re-render or an EventSource reconnect never restarts a
    chat sink or a caption pipeline. A URL with no caption/chat topic is valid
    — the response is just ``{"ok": true, "active": 0}``.
    """
    mux_id = (mux or "").strip()
    if not mux_id:
        raise HTTPException(status_code=400, detail="mux id is required")
    session = get_mux_session(mux_id)
    if session is None:
        raise HTTPException(status_code=404, detail="no live stream for this mux id — open the stream first")
    active = await session.set_subs(req.subs)
    return {"ok": True, "active": active}


@router.get("/live/stream")
async def live_stream(request: Request, mux: str = Query(..., description="page stream id")):
    """The page's single SSE stream: chat rows, caption blocks, keepalives.

    A GET without a prior POST is a valid empty stream (EventSource
    auto-reconnect must never 4xx); the client re-sends its subscription set
    on every ``open``. Disconnect does not tear the session down immediately:
    a page reload or a network blip gets ATTACH_GRACE_SEC to come back, so a
    running ASR pipeline is not killed and restarted by a dropped socket.
    """
    session = attach_mux_session((mux or "").strip() or uuid.uuid4().hex, asyncio.get_running_loop())
    session.attach()
    return StreamingResponse(
        _live_stream_gen(request, session),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


async def _live_stream_gen(request: Request, session) -> "AsyncGenerator[str, None]":
    """SSE body generator for the mux session.

    Emits whatever the pumps queue (chat batches, caption blocks, offline and
    error frames) and a keepalive comment when idle. Extracted so tests can
    drive it directly — ASGITransport buffers an endless body.
    """
    try:
        while True:
            if await request.is_disconnected():
                break
            try:
                frame = await asyncio.wait_for(session.out.get(), timeout=KEEPALIVE_SEC)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            yield frame
    finally:
        session.detach()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Per-click live resolve memo: (platform, identifier) -> 25 s + single flight
# ---------------------------------------------------------------------------
#
# MEASURED 2026-11-10 against the live API on :7897, plain HTTP timing, each
# call its own request: `GET /api/live/twitch?login=zackrawrr` cost 3 436 /
# 6 533 / 6 445 ms on three consecutive calls and never answered from anything
# memoised, while `GET /api/live/kick?slug=nicklink` cost 936 ms then 113 ms
# (kick_api_service memoises its channel read). The Twitch cost is ONE uncached
# resolve — a GQL live-status read plus a freshly minted usher master — and the
# owner's budget is "a preview inside 3 s from the first click", so the click
# was paying the whole resolve before the player could even ask for a master.
#
# WHY 25 s: the value this call produces is a PLAYBACK TOKEN. A Twitch usher
# master carries a GQL PlaybackAccessToken that is valid for minutes, not
# seconds, so serving it for 25 s cannot hand the player an expired URL — while
# a token that IS rotated or revoked is re-resolved within the same window a
# strip poll uses. 25 s also sits UNDER the 60 s status TTL (`_LIVE_STATUS_TTL_SEC`),
# so the strip's own warm wave always lands the memo entry the click then hits.
#
# NOTHING NEGATIVE IS MEMOISED. A resolve returning None/offline, a blocked
# payload (`url: ""` from kick_gate) or a raise is never stored, so the next
# click re-asks upstream — that is the 2026-11-09 defect (an empty payload sat
# in a cache for the next 60 s and painted a live grid as offline).
_LIVE_RESOLVE_TTL_SEC = 25.0
_LIVE_RESOLVE_MAX_ENTRIES = 256
# How long a coalesced caller waits for the in-flight resolve before doing its
# own. Bounded, because the waiter holds an anyio threadpool slot; a resolve
# that outlives this is failing on its own and the retry is the honest answer.
_LIVE_RESOLVE_JOIN_SEC = 30.0
_live_resolve_memo: Dict[Tuple[str, str], Tuple[float, dict]] = {}
_live_resolve_inflight: Dict[Tuple[str, str], "Future"] = {}
_live_resolve_lock = threading.Lock()
# Value stored in the in-flight Future when the owner's resolve produced nothing
# memoise-worthy: the waiters must retry upstream themselves, never inherit it.
_LIVE_RESOLVE_FAILED = object()


def _live_resolve_uncached(plat: str, ident: str) -> Optional[dict]:
    """One real resolve — the expensive call the memo exists to absorb."""
    if plat == "kick":
        # USER origin: this call IS the click (the strip's badge is cached; an
        # uncached channel asked here is one the user is opening), so it gets
        # the short retry ladder instead of the background one — measured
        # 2026-11-09, 21 855 ms vs 452 ms on the same ladder for two live
        # channels (kick_api_service._USER_MAX_ATTEMPTS).
        return kick_live_info(ident, origin="user")
    if plat == "twitch":
        return twitch_live_info(ident)
    return youtube_live_info(ident)


def _live_resolve(plat: str, ident: str) -> Tuple[Optional[dict], str]:
    """Memoised live resolve. Returns ``(info, state)``, state = hit|miss|shared.

    ``miss``  — this caller did the upstream resolve (and memoised it if live).
    ``hit``   — served from an entry younger than ``_LIVE_RESOLVE_TTL_SEC``.
    ``shared``— a concurrent caller's resolve for the same key was awaited and
                reused, so ONE upstream call answered every caller.

    A failed resolve is reported as ``miss`` and never stored.
    """
    raw = (ident or "").strip()
    key = (plat, raw.lower())
    deadline = time.monotonic() + _LIVE_RESOLVE_JOIN_SEC
    while True:
        now = time.monotonic()
        with _live_resolve_lock:
            entry = _live_resolve_memo.get(key)
            if entry is not None and (now - entry[0]) < _LIVE_RESOLVE_TTL_SEC:
                return copy.deepcopy(entry[1]), "hit"
            fut = _live_resolve_inflight.get(key)
            owner = fut is None
            if owner:
                fut = Future()
                _live_resolve_inflight[key] = fut

        if not owner:
            remaining = max(0.001, deadline - time.monotonic())
            try:
                shared = fut.result(timeout=remaining)
            except Exception:
                shared = _LIVE_RESOLVE_FAILED
            if shared is not _LIVE_RESOLVE_FAILED:
                return copy.deepcopy(shared), "shared"
            if time.monotonic() >= deadline:
                # The shared resolve failed or timed out: ask upstream
                # ourselves rather than serve a negative nobody confirmed.
                return _live_resolve_uncached_or_none(plat, raw), "miss"
            continue  # another caller may have started a fresh resolve

        # We own this key: do the work on THIS thread (no dedicated pool — the
        # click that arrives first is the one that pays, as before) and hand the
        # result to everyone waiting.
        ok = False
        payload: Optional[dict] = None
        try:
            payload = _live_resolve_uncached(plat, raw)
            # Only a live answer with a URL is worth serving again; a negative
            # or a gate-blocked payload must be re-asked on the next click.
            ok = bool(isinstance(payload, dict) and payload.get("url"))
        finally:
            with _live_resolve_lock:
                if _live_resolve_inflight.get(key) is fut:
                    _live_resolve_inflight.pop(key, None)
                if ok:
                    _live_resolve_memo[key] = (time.monotonic(), copy.deepcopy(payload))
                    _live_resolve_trim_locked()
            fut.set_result(copy.deepcopy(payload) if ok else _LIVE_RESOLVE_FAILED)
        return copy.deepcopy(payload) if payload is not None else None, "miss"


def _live_resolve_uncached_or_none(plat: str, ident: str) -> Optional[dict]:
    """Retry path for a coalesced caller whose shared resolve produced nothing."""
    try:
        return _live_resolve_uncached(plat, ident)
    except Exception:  # noqa: BLE001 - report offline, never a 500 for the click
        logger.debug("live resolve retry failed for %s/%s", plat, ident, exc_info=True)
        return None


def _live_resolve_trim_locked() -> None:
    """Drop expired entries, then the oldest, so the memo cannot grow forever."""
    if len(_live_resolve_memo) <= _LIVE_RESOLVE_MAX_ENTRIES:
        return
    now = time.monotonic()
    for k, (ts, _payload) in list(_live_resolve_memo.items()):
        if (now - ts) >= _LIVE_RESOLVE_TTL_SEC:
            _live_resolve_memo.pop(k, None)
    while len(_live_resolve_memo) > _LIVE_RESOLVE_MAX_ENTRIES:
        oldest = min(_live_resolve_memo.items(), key=lambda kv: kv[1][0])[0]
        _live_resolve_memo.pop(oldest, None)


def _live_resolve_prime(plat: str, ident: str, info: Optional[dict]) -> None:
    """Store a live answer the strip's warm wave already paid for.

    The existing warm wave (the boot burst and every `/api/channels/live-status`
    refresh — `_fetch_channel_live_payload`, on `_PLATFORM_FETCH_POOL`) already
    resolves each saved channel's platforms every status TTL. Without this the
    click on a tile paid the SAME resolve a second time; with it the click hits
    the entry the strip pre-resolved. Same rule as `_live_resolve`: only a live
    answer carrying a URL is stored, so a negative/blocked answer is never
    primed. No thread, no second warmer — the wave that exists does the work.
    """
    if not isinstance(info, dict) or not info.get("url"):
        return
    key = (plat, (ident or "").strip().lower())
    with _live_resolve_lock:
        _live_resolve_memo[key] = (time.monotonic(), copy.deepcopy(info))
        _live_resolve_trim_locked()


# The frame decode is BLOCKING for ~2 s and up to 12 s (playlist + segment +
# ffmpeg). As a plain `def` route it ran on anyio's shared 40-thread pool, and
# a strip of 9 tiles asked for 9 of them every 30 s: measured 2026-11-24, the
# pool starved and `/api/channels/live-status` (a cache-only read that must
# answer in milliseconds) took 60-90 s from the shell and the strip never
# painted. A small dedicated pool keeps the decode cost off every other route.
_FRAME_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="live-frame")


@router.get("/live/frame")
async def live_frame(
    src: str = Query(..., description="The entry's resolved media playlist (preview_url)."),
    b: Optional[int] = Query(None, description="30 s bucket; omitted means 'now'."),
) -> Response:
    """One JPEG of the live broadcast, refreshed per 30 s bucket.

    The platform thumbnail URLs cannot do this: measured 2026-11-24, two
    fetches 32 s apart with different cache-busters returned byte-identical
    bodies and both CDNs advertise `max-age=300` — the query is not in their
    cache key. Our own rung's newest segment is the real "now", so the strip
    asks this instead and falls back to the platform image when it fails.
    """
    from services import live_frame as frame_svc

    if not frame_svc.allowed_src(src):
        raise HTTPException(status_code=400, detail="unsupported frame source")
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(_FRAME_POOL, frame_svc.frame_jpeg, src, b)
    if not data:
        raise HTTPException(status_code=404, detail="no frame decoded")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": f"public, max-age={frame_svc.BUCKET_SEC}"},
    )


@router.get("/live/{platform}")
def check_live_status(
    response: Response,
    platform: str,
    slug: Optional[str] = Query(None),
    login: Optional[str] = Query(None),
    handle: Optional[str] = Query(None),
) -> LiveStatus:
    """Check if a channel is live on a given platform.

    Query parameters are platform-specific:
    - Kick: ``slug``
    - Twitch: ``login``
    - YouTube: ``handle``

    Answered through the per-click memo above; ``X-Vodrip-Live-Cache`` says
    whether this response was a ``hit``, paid the resolve itself (``miss``), or
    shared a concurrent caller's resolve (``shared``).
    """
    plat = platform.lower()
    label = _PLATFORM_LABEL.get(plat, platform.capitalize())

    if plat == "kick":
        if not slug:
            raise HTTPException(422, "slug query parameter required for Kick")
        ident = slug
    elif plat == "twitch":
        if not login:
            raise HTTPException(422, "login query parameter required for Twitch")
        ident = login
    elif plat == "youtube":
        if not handle:
            raise HTTPException(422, "handle query parameter required for YouTube")
        ident = handle
    else:
        raise HTTPException(400, f"Unsupported platform: {platform}")

    info, cache_state = _live_resolve(plat, ident)
    response.headers["X-Vodrip-Live-Cache"] = cache_state

    if info is None:
        return LiveStatus(is_live=False, platform=label)

    reason = info.pop("reason", None) if isinstance(info, dict) else None
    if not info.get("url"):
        return LiveStatus(
            is_live=False,
            platform=label,
            reason=reason or "Stream offline or unavailable",
            reason_code=info.get("reason_code", "") or "",
            retry_after_sec=int(info.get("retry_after_sec") or 0),
        )

    return LiveStatus(
        is_live=True,
        platform=label,
        title=info.get("title", ""),
        viewers=info.get("viewers", 0),
        url=info.get("url", ""),
        headers=info.get("headers", {}),
        type="hls",
        preview_url=info.get("preview_url", "") or "",
        preview_height=int(info.get("preview_height") or 0),
        audio_url=info.get("audio_url", "") or "",
        # THE LADDER WAS DROPPED HERE, and losing it is invisible: a response
        # with `preview_url` and no ladder renders a single-rung master at the
        # opening rendition with nothing to climb to. Measured 2026-11-15 — the
        # resolver returned 5 rungs for gaules while this route answered
        # `ladder: []`, so the popup could never ABR up and the tile stayed at
        # the opening rung forever.
        preview_ladder=info.get("preview_ladder") or [],
    )


# ---------------------------------------------------------------------------
# Channel-scoped live status (with in-process cache + startup warm)
# ---------------------------------------------------------------------------
#
# Live-status reads must return in <100ms so the Channels tab can paint the
# "LIVE" badge immediately on app open — but the underlying yt-dlp extract
# (YouTube/Twitch) takes 3-5s. The cache stores the *response payload* (list
# of LiveStatus dicts) keyed by channel_id with a 60s TTL; fresh reads return
# the cached payload instantly. On a TTL-trip the read kicks a refresh and
# WAITS (bounded, `_LIVE_REFRESH_WAIT_SEC`) for it, returning the FRESH
# payload — so the poll that crosses the TTL is the one that updates the
# badge. Serving the stale payload on the trip meant the frontend saw the
# refreshed state only on its next poll (60s later), a full cycle of badge
# lag. Concurrent trips share one in-flight refresh (deduped by channel). On
# server startup we pre-warm the cache for every saved channel so the very
# first user request hits the warm cache.
#
# Concurrency: refreshes run on a dedicated pool of `_LIVE_WARM_WORKERS` (6 by
# default; 16 on 2026-10-26, cut down for the reasons noted at its definition),
# separate from the shared anyio threadpool sync routes use. We bound it so
# a 20-channel saved list does not slam YouTube at boot, while still letting
# a full list refresh in one wave. The TTL-trip wait is capped at
# `_LIVE_REFRESH_WAIT_SEC` (4s) precisely because the waiting handler is a
# sync `def` — it must not hold a threadpool slot for tens of seconds.

_LIVE_STATUS_CACHE: dict[str, tuple[float, dict]] = {}
_LIVE_STATUS_TTL_SEC = 60.0
# A channel that is OFFLINE needs a much shorter bound: that is the only state
# from which a stream can go live without any other signal reaching the app.
# MEASURED 2026-11-24, this box, 62 saved channels (46 offline), real network:
# cheap native status reads cost ~0.3 s Twitch GQL, ~0.3-1.0 s Kick channel API,
# ~0.5-1.5 s YouTube /live page; the OLD full path cost 13-29 s for an offline
# YouTube extract (and 14.3 s for a LIVE Twitch master rotation). With the old
# single 60 s TTL a stream that went live one second after a probe waited the
# rest of 60 s, plus up to 30 s of steady frontend poll, plus the fetch — and
# the 62-channel wave never fit in 60 s (`stale: 52` on every poll).
# Offline channels are probed on THIS bound with the cheap path; live channels
# keep the 60 s full-payload TTL because their URL/headers must stay clickable.
# The bound is env-tunable so it can be raised deliberately, never silently.
_LIVE_PROBE_TTL_SEC = max(
    1.0, float(os.environ.get("VODRIP_LIVE_PROBE_TTL_SEC", "8") or 8)
)
# Serving a "LIVE" badge older than this is a lie: when refreshes keep
# failing (platform outage, parse breakage) the stale-serve path must stop
# returning ancient payloads and report unknown (empty) instead.
#
# Was 60.0 - exactly the TTL - which made the bound meaningless: the poll that
# crosses the TTL is exactly the one at 60s, so a refresh slower than
# `_LIVE_REFRESH_WAIT_SEC` (a Kick extract alone is ~0.7s, YouTube ~6s) served
# EMPTY for that poll and the LIVE badge blinked out. Measured 2026-10-20: the
# owner saw "no channel is live" on a grid that had live channels, and the
# empty payload then sat in the cache for the next 60s. Ten minutes keeps the
# badge honest (a channel that went offline is corrected on the next
# successful refresh) without ever blanking a confirmed-live badge because one
# fetch was slow.
_LIVE_STATUS_MAX_STALE_SEC = 600.0
# How long a TTL-trip read waits for its kicked refresh before falling back
# to the stale serve. This is a *threadpool-slot* bound, not a correctness
# bound: `channel_live_status` is a sync `def` handler, so every second spent
# here is a second held out of the shared anyio threadpool that all other
# sync routes (disk/entities/subtitles/clips) need. At 20s with a 4-worker
# warm pool, ~19 saved channels all burned the full 20s and starved every
# other sync route.
#
# 4.0 -> 1.0 (measured 2026-10-20): the owner's requirement is a badge in
# under a second, and with 39 saved channels a poll wave of TTL-trips each
# holding a slot for up to 4s is what made the whole grid feel stuck. The
# fresh payload still wins when the refresh is fast (Kick 0.7s, Twitch ~2s);
# the slow tail returns the last-known payload, which is now allowed to be up
# to `_LIVE_STATUS_MAX_STALE_SEC` old instead of blanking to empty.
_LIVE_REFRESH_WAIT_SEC = 1.0
# channel_id -> in-flight refresh Future. TTL-trip reads WAIT on the shared
# future and return the FRESH payload — without this, the poll that crosses
# the TTL serves the stale one and the frontend only sees the refresh on its
# NEXT poll (60s later), which made LIVE badges lag a full cycle behind the
# streamer going live and blink out on every trip. The map dedupes concurrent
# trips (frontend poll + archive watchdog) so the rate-limited platform APIs
# are never double-fetched.
_LIVE_REFRESH_INFLIGHT: dict[str, "Future"] = {}
_LIVE_STATUS_LOCK = threading.Lock()
# channel_id -> monotonic timestamp when the channel was last added via
# POST /api/settings.  trigger_live_detection() stamps here; the cache-read
# fast-path (req 3) skips the TTL check so a freshly-added channel always
# gets a live fetch instead of waiting up to 60s for the next poll cycle.
_LIVE_RECENTLY_ADDED: dict[str, float] = {}
_LIVE_RECENTLY_ADDED_WINDOW_SEC = 60.0
# Refreshes run on a dedicated pool, sized so a full saved-channel list
# refreshes in ONE wave instead of queueing 4-at-a-time.
#
# MEASURED 2026-10-26, 39 saved channels: the unconditional 16-worker wave drove
# this process to 31.2 CPU-seconds per 8 wall seconds (~4 cores, 167 threads) and
# every OTHER request queued behind it - `/api/health` answered in 10,317 ms and
# 4,488 / 3,088 / 1,899 ms on consecutive probes, `/api/settings` (3.2 MB) in
# 11,756 ms, and a live click took 24,990 ms to first frame. The wave could never
# keep up anyway: 39 channels against a 60 s TTL always left `stale: 12`, so the
# pool was spending the whole box re-probing the same staleness rather than
# finishing a cycle. Concurrency is therefore bounded to what this box can
# actually serve, and both knobs are env-tunable so the bound can be raised
# deliberately instead of being a constant nobody can measure against.
#
# RE-MEASURED 2026-11-20, 51 saved channels, `_fetch_channel_live_payload` only
# (the real per-platform fetch, yield-free, CPU read from psutil on this pid):
#   6 warm x 3 platform -> 63.0 s/cycle (0.81 refresh/s), 0.21 cores
#   6 warm x 6 platform -> 31.2-32.8 s/cycle (1.63 refresh/s), 0.30 cores
# The 3-platform default was a cycle LONGER than the 60 s TTL, which is the same
# permanent-staleness arithmetic the 2026-10-26 note describes, just quieter: a
# wave that cannot finish inside one TTL reports every channel stale forever no
# matter how healthy the box is. 6 platform workers is 0.30 cores - an order of
# magnitude below the 4-core 16x wave above - and finishes the wave in half a
# TTL. Warm stays at 6 (the per-channel wall is network-bound, not CPU-bound, so
# more warm threads only queue deeper in front of the same platform slots).
_LIVE_WARM_WORKERS = max(1, int(os.environ.get("VODRIP_LIVE_WARM_WORKERS", "6") or 6))
_LIVE_PLATFORM_WORKERS = max(1, int(os.environ.get("VODRIP_LIVE_PLATFORM_WORKERS", "6") or 6))
_LIVE_WARM_POOL = ThreadPoolExecutor(max_workers=_LIVE_WARM_WORKERS, thread_name_prefix="live-warm")
# Platform fetches inside one channel run concurrently across this pool (the
# warm pool + this pool bound total concurrency). Kick/Twitch/YouTube are
# independent CDNs/APIs, so serializing them per channel only multiplied wall
# time for no reason - but every one of them is CPU-heavy in-process (yt-dlp
# plus the remote JS challenge solver), which is what saturates the box.
_PLATFORM_FETCH_POOL = ThreadPoolExecutor(max_workers=_LIVE_PLATFORM_WORKERS, thread_name_prefix="live-platform")

# --- persisted last-known live status -------------------------------------
#
# Why a file: the cache used to live only in memory, so every app start
# re-derived all 39 channels from the platforms before a single badge could be
# painted. Measured 2026-10-20: a cold /api/channels/{id}/live took 11-16 s per
# channel, the boot warm burst fired ~117 remote fetches at once, the API
# stopped answering, dev-all restarted it, and every restart launched ANOTHER
# burst - five in two minutes. The page then had nothing to paint for minutes.
#
# Persisting the last-known payload means the first render after a start
# answers from disk in microseconds and the (now paced) warm refreshes in the
# background. Entries older than `_LIVE_STATUS_MAX_STALE_SEC` are dropped on
# load, so a badge can never be resurrected from a stale file.
_LIVE_CACHE_SAVE_MIN_INTERVAL_SEC = 5.0
_live_cache_last_save = 0.0


def _live_cache_path() -> "object":
    from services.settings import _get_appdata_dir

    return _get_appdata_dir() / "live_status_cache.json"


def _save_live_status_cache() -> None:
    """Persist the cache (throttled, atomic). Never raises."""
    global _live_cache_last_save
    now_wall = time.time()
    if now_wall - _live_cache_last_save < _LIVE_CACHE_SAVE_MIN_INTERVAL_SEC:
        return
    _live_cache_last_save = now_wall
    try:
        mono_now = time.monotonic()
        with _LIVE_STATUS_LOCK:
            snapshot = {
                cid: {
                    "fetched_at": now_wall - (mono_now - ts),
                    "payload": payload,
                }
                for cid, (ts, payload) in _LIVE_STATUS_CACHE.items()
            }
        path = _live_cache_path()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - a cache write must never fail a request
        logger.debug("live status cache save failed", exc_info=True)


def _load_live_status_cache() -> None:
    """Hydrate the in-memory cache from the last run. Never raises."""
    try:
        path = _live_cache_path()
        if not path.exists():
            return
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        mono_now = time.monotonic()
        loaded = 0
        with _LIVE_STATUS_LOCK:
            for cid, entry in raw.items():
                try:
                    fetched_at = float(entry["fetched_at"])
                    payload = entry["payload"]
                except (KeyError, TypeError, ValueError):
                    continue
                age = now_wall - fetched_at
                if age < 0 or age >= _LIVE_STATUS_MAX_STALE_SEC:
                    continue
                # `payload: null` ON DISK IS A HARD 500, not a cold channel.
                # MEASURED 2026-11-15: a persisted entry whose payload was null
                # passed the `entry["payload"]` read (None does not raise), landed
                # in the cache, and every /api/channels/live-status call died at
                # `dict(payload)` with "TypeError: 'NoneType' object is not
                # iterable" — the whole strip, for every channel, from one bad
                # row. A non-dict payload is a corrupt row: skip it and let the
                # channel refresh, which is what a cold row does anyway.
                if not isinstance(payload, dict):
                    continue
                _LIVE_STATUS_CACHE[str(cid)] = (mono_now - age, payload)
                loaded += 1
        if loaded:
            logger.info("live status cache hydrated: %d channel(s) from disk", loaded)
    except Exception:  # noqa: BLE001 - a cache read must never block startup
        logger.debug("live status cache load failed", exc_info=True)


# Hydrate at import so the very first /api/channels/{id}/live after a start
# answers from the last run instead of waiting on a platform extract.
_load_live_status_cache()


def _live_preview_fields(info: dict) -> dict:
    """The preview shape every live platform now carries — one definition.

    Measured 2026-11-15: YouTube tiles opened their small rendition with a
    full ABR ladder and played in 93 ms while a cold Twitch tile took 7 108 ms
    in the same warm wave, because only the YouTube branch of this response
    named ``preview_url``/``preview_ladder``. The resolver had the rungs for all
    three platforms; this response was dropping them.

    ``preview_ladder`` carries ``muxed`` per rung: without it the popup asks the
    backend for a master naming ``preview_url`` alone, which is one video-only
    rendition, and the audio already inside a muxed m3u8 never reaches the
    decoder (measured 2026-11-15, audioBytes=0).
    """
    return {
        "preview_url": info.get("preview_url", "") or "",
        "preview_height": int(info.get("preview_height") or 0),
        "audio_url": info.get("audio_url", "") or "",
        "preview_ladder": info.get("preview_ladder") or [],
    }


def _cheap_platform_info(plat: str, ident: str) -> Optional[dict]:
    """One platform's NATIVE "is broadcasting?" read, no full resolve.

    The strip only needs to know that a broadcast STARTED. The full fetchers
    also mint ad-rotation masters (Twitch 14.3 s measured), walk HLS ladders
    (Kick) or run a yt-dlp fallback on an offline /live page (YouTube 13-29 s
    measured) — none of that is needed to detect the transition. Returns the
    same ``info`` shape the full fetchers return, so the strip entry builder
    below is shared by both paths. ``None`` means offline; a raise means
    "unknown" and must never be cached as offline.
    """
    if plat == "kick":
        ch = kick_api_service.get_channel_api(f"https://kick.com/{ident}")
        if not ch.is_live or not ch.playback_url:
            return None
        return {
            "url": ch.playback_url,
            "headers": {"Referer": "https://kick.com/", "Origin": "https://kick.com/"},
            "title": ch.live_title or ident,
            "viewers": ch.viewers or 0,
            "thumbnail": ch.thumbnail or "",
        }
    if plat == "twitch":
        status = twitch_gql_service.get_channel_stream_status_sync(ident)
        if not status or not status.get("live"):
            return None
        master = live_capture_module.probe_twitch_live_master(ident, quick=True)
        if not master or not master.get("url"):
            return None
        return {
            "url": master["url"],
            "headers": dict(master.get("headers") or {}),
            "title": status.get("title") or ident,
            "viewers": status.get("viewers") or 0,
            "started_at": status.get("started_at"),
            "player_type": master.get("player_type"),
            "ad_free": bool(master.get("ad_free")),
            "thumbnail": live_capture_module._twitch_thumbnail(ident),
        }
    if plat == "youtube":
        # fast=True: the channel's own /live page + one InnerTube probe; never
        # the 13-29 s yt-dlp fallback or the 300 s negative memo.
        return live_capture_module.youtube_live_info(ident, fast=True)
    return None


def _submit_live_platform_fetches(
    channel: dict,
    pool: ThreadPoolExecutor,
    *,
    fast: bool = False,
    twitch_statuses: Optional[dict] = None,
) -> list[tuple[str, str, "Future"]]:
    """One independent fetch per slug, ALL on the caller's bounded pool.

    Split out of the single-channel builder so a pass can submit every
    channel's fetches to one pool before settling any of them: settling one
    channel at a time left a slot idle behind that channel's slowest future.
    """
    ks = (channel.get("kickSlug") or "").strip()
    ts = (channel.get("twitchSlug") or "").strip()
    ys = (channel.get("youtubeSlug") or "").strip()

    def submit(plat: str, ident: str, full) -> "Future":
        if fast:
            return pool.submit(_cheap_platform_info, plat, ident)
        return pool.submit(full, ident)

    jobs: list[tuple[str, str, "object"]] = []
    if ks:
        jobs.append(("kick", ks, submit("kick", ks, kick_live_info)))
    if ts:
        if twitch_statuses is None:
            jobs.append(("twitch", ts, submit("twitch", ts, twitch_live_info)))
        else:
            jobs.append(("twitch", ts, pool.submit(
                twitch_live_info, ts,
                status=twitch_statuses.get(ts.strip().lower()),
            )))
    if ys:
        jobs.append(("youtube", ys, submit("youtube", ys, youtube_live_info)))
    return jobs


def _collect_live_fetch(channel: dict, plat: str, ident: str, fut: "Future",
                        infos: dict, *, fast: bool = False) -> int:
    """Settle one platform future; return 1 only for a real answer.

    A single platform outage (Kick/Twitch/YT down or parsing broken) must NOT
    fail the whole channel refresh — that drops genuinely-LIVE entries from
    the other platforms. A fetch that RETURNED (even None = "not live") is a
    real answer; one that raised is not. ``probe_failed`` is the fast YouTube
    path's "NO verdict" sentinel: caching it as offline would hide a stream
    that just went live.
    """
    try:
        info = fut.result()
    except kick_api_service.KickNotFound:
        # A removed or mistyped linked Kick account is an expected lookup
        # outcome. Keep the other platform results and leave the link editable.
        return 0
    except Exception as exc:
        logger.warning(
            "live status %s fetch failed for channel %s: %s",
            plat, channel.get("id") or "?", exc,
        )
        return 0
    if info and isinstance(info, dict) and info.get("probe_failed"):
        logger.debug(
            "live status %s probe gave no verdict for %s", plat,
            channel.get("id") or "?",
        )
        return 0
    if info and isinstance(info, dict):
        infos[plat] = info
        # The strip just paid this resolve — hand it to the click memo so
        # opening the tile does not pay it again. A cheap probe carries NO
        # HLS ladder; priming that would make the click open a single-rung
        # master, so the click re-resolves the full payload instead.
        if not fast:
            _live_resolve_prime(plat, ident, info)
    return 1


def _fetch_channel_live_payload(
    channel: dict,
    platform_pool: Optional[ThreadPoolExecutor] = None,
    *,
    fast: bool = False,
    twitch_statuses: Optional[dict] = None,
) -> dict:
    """Build the response payload for a single channel's live status.

    Kicks off the channel's three platform fetchers (Kick/Twitch/YouTube)
    CONCURRENTLY on the platform pool — serializing them cost
    sum(3-15s) per channel instead of max(3-15s). ``platform_pool`` lets the
    boot warm burst temporarily widen the 6-slot steady-state pool; the
    steady-state polls keep the small pool so periodic refreshes never slam
    the rate-limited platform APIs. The returned dict matches the live
    router response: ``{"live": [...], "channel_id": ...}``.
    ``fast=True`` swaps the three full fetchers for their native status reads;
    the response shape is identical so the rest of this builder is shared.
    ``twitch_statuses`` (login -> GQL status) lets ONE batched status request
    feed every channel of a pass; the entry builder below is unchanged.
    """
    jobs = _submit_live_platform_fetches(
        channel, platform_pool or _PLATFORM_FETCH_POOL,
        fast=fast, twitch_statuses=twitch_statuses)
    infos: dict[str, dict] = {}
    ok_fetches = 0
    for plat, ident, fut in jobs:
        ok_fetches += _collect_live_fetch(
            channel, plat, ident, fut, infos, fast=fast)

    return _build_live_payload(
        channel, infos, ok_fetches, attempted=len(jobs))


def _build_live_payload(channel: dict, infos: dict, ok_fetches: int, *,
                        attempted: int) -> dict:
    """Assemble the router's live payload from settled platform answers."""
    # No YouTube slug yet? Ask discovery to find the account the streamer
    # actually broadcasts from (owner order 2026-11-23: `cellbit`'s live account
    # is `cellbitlives`; `rodil`'s is `canalrodil`). Fire and forget — this poll
    # must never wait on a YouTube search, and the cooldown inside the module
    # keeps a 45 s cycle from queueing a thread per cycle.
    ts = (channel.get("twitchSlug") or "").strip()
    ks = (channel.get("kickSlug") or "").strip()
    ys = (channel.get("youtubeSlug") or "").strip()
    if not ys and (ts or ks):
        try:
            from services.channel_discovery import request_discovery

            request_discovery(str(channel.get("id") or ""))
        except Exception:
            logger.debug("channel discovery kick skipped", exc_info=True)

    if attempted and ok_fetches == 0:
        # Every platform errored. Caching the empty payload here is how a
        # grid of live channels renders as "nothing is live" for a whole TTL
        # (measured 2026-10-20). Raise so the caller keeps the last-known
        # payload instead of overwriting it with a false "offline".
        raise RuntimeError(
            f"all live fetches failed for channel {channel.get('id') or '?'}"
        )

    live: list[dict] = []
    kick_info = infos.get("kick")
    if kick_info and kick_info.get("url"):
        live.append({
            "is_live": True,
            "platform": "Kick",
            "title": kick_info.get("title", ""),
            "viewers": kick_info.get("viewers", 0),
            "url": kick_info.get("url", ""),
            "headers": kick_info.get("headers", {}),
            "type": "hls",
            # Live frame for the strip tile (owner order 2026-11-23). Empty
            # means "no picture known" — the tile then shows the platform label.
            "thumbnail": kick_info.get("thumbnail", "") or "",
            **_live_preview_fields(kick_info),
        })
    tw_info = infos.get("twitch")
    if tw_info and tw_info.get("url"):
        live.append({
            "is_live": True,
            "platform": "Twitch",
            "title": tw_info.get("title", ""),
            "viewers": tw_info.get("viewers", 0),
            "url": tw_info.get("url", ""),
            "headers": tw_info.get("headers", {}),
            "type": "hls",
            # Deterministic Twitch live frame; the frontend refreshes it every
            # 30 s (owner order 2026-11-23).
            "thumbnail": tw_info.get("thumbnail", "") or "",
            # vaft rotation extras — frontend ignores unknown keys.
            "player_type": tw_info.get("player_type", "embed"),
            "ad_free": bool(tw_info.get("ad_free")),
            # ISO/epoch stream start — archive chat watchdog anchors
            # message offsets to it. Frontend ignores unknown keys.
            "started_at": tw_info.get("started_at"),
            **_live_preview_fields(tw_info),
        })
    yt_info = infos.get("youtube")
    if yt_info and yt_info.get("url"):
        live.append({
            "is_live": True,
            "platform": "YouTube",
            "title": yt_info.get("title", ""),
            "viewers": yt_info.get("viewers", 0),
            "url": yt_info.get("url", ""),
            "headers": yt_info.get("headers", {}),
            "type": "hls",
            # i.ytimg live frame for the resolved videoId.
            "thumbnail": yt_info.get("thumbnail", "") or "",
            # Real videoId — archive watchdog anchors chat-capture video
            # rows to it. Frontend ignores unknown keys.
            "videoId": yt_info.get("videoId"),
            **_live_preview_fields(yt_info),
        })
    # A platform that answered "refused" (see kick_live_info) is not live, so
    # it must not become a tile — but dropping the reason entirely is what made
    # the strip render a Cloudflare block as an offline channel. Carry it beside
    # `live`; the frontend renders `blocked` and ignores the field when absent.
    blocked: list[dict] = []
    for plat, info in infos.items():
        if info.get("url") or not info.get("reason_code"):
            continue
        blocked.append({
            "platform": _PLATFORM_LABEL.get(plat, plat.capitalize()),
            "reason": info.get("reason", ""),
            "reason_code": info.get("reason_code", ""),
            "retry_after_sec": int(info.get("retry_after_sec") or 0),
        })

    payload = {"live": live, "channel_id": str(channel.get("id") or "")}
    if blocked:
        payload["blocked"] = blocked
    return payload


def _fetch_or_cached_channel_live_payload(
    channel: dict,
    max_age_sec: float = _LIVE_STATUS_TTL_SEC,
    *,
    warm_pool: Optional[ThreadPoolExecutor] = None,
    platform_pool: Optional[ThreadPoolExecutor] = None,
) -> dict:
    """Cached payload when fresher than ``max_age_sec``, else a blocking
    refresh (which also populates the shared cache).

    Used by the archive chat watchdog: it must see current live state to
    start/stop captures, but must NOT duplicate the warm pool / frontend
    poll's work — a cache entry the poll just refreshed is reused as-is.

    ``warm_pool``/``platform_pool`` let a BOOT PASS own its lookups: the
    watchdog passes its two-wide pools so a 37-row settings file cannot fill
    the shared platform pool (see
    ``services.archive_watchdog.MAX_LOOKUPS_IN_FLIGHT``).
    """
    cid = str(channel.get("id") or "")
    now = time.monotonic()
    # Fast-path (req 3): newly-added channels (<60s) skip the cache so the
    # first poll always fetches fresh live state instead of returning empty.
    recently_added = False
    with _LIVE_STATUS_LOCK:
        added_ts = _LIVE_RECENTLY_ADDED.get(cid)
        if added_ts is not None:
            recently_added = (now - added_ts) < _LIVE_RECENTLY_ADDED_WINDOW_SEC
    if not recently_added:
        with _LIVE_STATUS_LOCK:
            cached = _LIVE_STATUS_CACHE.get(cid)
            if cached and (now - cached[0]) < max_age_sec:
                return cached[1]
    fut = _submit_refresh(
        cid, channel, warm_pool=warm_pool, platform_pool=platform_pool
    )
    if fut is not None:
        try:
            return fut.result(timeout=_LIVE_REFRESH_WAIT_SEC)
        except TimeoutError:
            logger.debug("live status refresh wait timed out for %s", cid)
        except Exception as exc:
            logger.debug("live status refresh wait failed for %s: %s", cid, exc)
        # Refresh still running in the pool — reuse the cache (stale-bound)
        # rather than launching a duplicate fetch.
        with _LIVE_STATUS_LOCK:
            cached = _LIVE_STATUS_CACHE.get(cid)
        if cached and (time.monotonic() - cached[0]) < _LIVE_STATUS_MAX_STALE_SEC:
            return cached[1]
        return {"live": [], "channel_id": cid}
    # Pool unavailable (shutdown/stub): refresh synchronously — the watchdog
    # needs current state to start/stop captures and has no other path.
    if platform_pool is not None:
        return _refresh_channel_live_cache(cid, channel, platform_pool)
    return _refresh_channel_live_cache(cid, channel)


def _submit_refresh(
    channel_id: str,
    channel: dict,
    warm_pool: Optional[ThreadPoolExecutor] = None,
    platform_pool: Optional[ThreadPoolExecutor] = None,
    *,
    fast: bool = False,
) -> Optional["Future"]:
    """Submit a deduped background refresh for a channel.

    Returns the shared in-flight Future — concurrent callers (frontend poll,
    archive watchdog, warm) wait on the SAME refresh instead of double-fetching
    the rate-limited platform APIs. Returns None when the pool is unavailable
    or rejected the submit; callers then fall back to the stale-serve path.

    ``warm_pool``/``platform_pool`` let the boot warm burst widen concurrency
    temporarily; the steady-state pools (4 warm / 6 platform) stay small so
    periodic TTL-trip refreshes never slam Kick/Twitch/YouTube.
    ``fast`` selects native status reads for an OFFLINE channel — the only
    state from which a stream can just go live. Live payloads keep the full
    resolve so the click still opens an ad-checked master with a ladder.
    """
    pool = warm_pool or _LIVE_WARM_POOL
    with _LIVE_STATUS_LOCK:
        fut = _LIVE_REFRESH_INFLIGHT.get(channel_id)
        if fut is not None and not fut.done():
            return fut
    try:
        if platform_pool is not None:
            fut = pool.submit(
                _refresh_channel_live_cache, channel_id, channel, platform_pool,
                **({"fast": True} if fast else {}),
            )
        elif fast:
            fut = pool.submit(_refresh_channel_live_cache, channel_id, channel, fast=True)
        else:
            # 2-arg call keeps existing monkeypatched signatures working
            # (tests stub _refresh_channel_live_cache(cid, channel)).
            fut = pool.submit(_refresh_channel_live_cache, channel_id, channel)
    except Exception:
        logger.debug("live refresh submit failed for %s", channel_id, exc_info=True)
        return None
    if fut is None:  # stubbed/unavailable pool (tests, shutdown)
        return None
    with _LIVE_STATUS_LOCK:
        # A concurrent caller may have inserted a refresh while we were
        # submitting — reuse it instead of stacking a duplicate fetch.
        existing = _LIVE_REFRESH_INFLIGHT.get(channel_id)
        if existing is not None and not existing.done():
            return existing
        _LIVE_REFRESH_INFLIGHT[channel_id] = fut
    fut.add_done_callback(
        lambda f, cid=channel_id: _LIVE_REFRESH_INFLIGHT.pop(cid, None)
        if _LIVE_REFRESH_INFLIGHT.get(cid) is f else None
    )
    return fut


# A refresh that FAILED is not re-queued on the next poll. Without this, the
# batch endpoint saw every channel stale, queued all 45 of them on EVERY poll,
# they all failed again (the platforms throttle a box that asks for 45 channels
# a second), the cache timestamp never advanced, and the loop was permanent —
# measured 2026-10-30: `/api/channels/live-status` reported `stale: 45` on four
# polls 30 s apart, with dead streams still painted LIVE, while every preview arm
# on the same box sat above 3 s. Backoff is per channel and bounded.
_LIVE_REFRESH_BACKOFF: Dict[str, tuple] = {}  # cid -> (retry_at_monotonic, fails)
# How long the refresh WAVE stands down for a user — one shared window per
# cycle, not one wait per channel.
#
# MEASURED 2026-11-20, this box, `ch_mwoblv0q` (anniemiawn) through the real
# `_refresh_channel_live_cache`: quiet box 3.00 s/refresh, one `mark_user_activity`
# in the last 8 s 8.86 s (3.0x), a user who keeps clicking (a preview popup
# re-stamps every 1 s — `_WATCH_STAMP_SEC`, routers/preview.py:2350) 20.89 s
# (7.0x, i.e. the full old cap). The wait was paid PER CHANNEL PER PASS, so the
# 51-channel wave went 51 x 20.9 s / 6 warm workers = 178 s against a 60 s TTL:
# measured 0.29 refresh/s, `stale: 51` on every poll, forever — the owner's
# "added anniemiawn, it is online on Twitch, no info reached the app". The same
# wave measured 63.0 s/cycle (0.81/s) with the yield disabled entirely.
#
# So the stand-down is still there (the 2026-10-31 click measurement that put it
# here is unchanged), but it is now ONE window shared by the whole wave and at
# most one window per `_LIVE_REFRESH_YIELD_COOLDOWN_SEC` — the refresh lane
# loses <= 17 % of a 60 s cycle to it instead of 300 %.
_LIVE_REFRESH_YIELD_MAX_SEC = 10.0
_LIVE_REFRESH_YIELD_STEP_SEC = 0.25
_LIVE_REFRESH_YIELD_COOLDOWN_SEC = _LIVE_STATUS_TTL_SEC
_LIVE_YIELD_LOCK = threading.Lock()
# Monotonic deadline of the OPEN stand-down window (0 = none), and the earliest
# time a NEW one may open. Both are global on purpose: the thing being protected
# is the click path, and the thing being bounded is the whole lane's cost.
_live_yield_until = 0.0
_live_yield_next_ok = 0.0
_LIVE_REFRESH_BACKOFF_BASE_SEC = 15.0
_LIVE_REFRESH_BACKOFF_MAX_SEC = 240.0


def _refresh_backing_off(channel_id: str) -> bool:
    entry = _LIVE_REFRESH_BACKOFF.get(channel_id)
    return bool(entry) and time.monotonic() < entry[0]


def _note_refresh_failure(channel_id: str) -> None:
    fails = (_LIVE_REFRESH_BACKOFF.get(channel_id) or (0.0, 0))[1] + 1
    delay = min(_LIVE_REFRESH_BACKOFF_MAX_SEC, _LIVE_REFRESH_BACKOFF_BASE_SEC * (2 ** min(fails - 1, 4)))
    _LIVE_REFRESH_BACKOFF[channel_id] = (time.monotonic() + delay, fails)


def _stand_down_for_user() -> None:
    """Wait out the owner's activity — ONCE per wave, not once per channel.

    Called from `_refresh_channel_live_cache`, i.e. once per channel per pass,
    so the wait has to be cheap for the 50 channels behind it: the first caller
    that finds a person active opens ONE shared deadline (`_live_yield_until`)
    and every other channel in the wave waits on the same deadline instead of
    paying its own. Windows are rate-limited by `_LIVE_REFRESH_YIELD_COOLDOWN_SEC`
    so a user who never goes idle can never eat the cycle again (the 2026-11-20
    measurement above: 20.9 s per channel per pass, 178 s per 60 s cycle).
    """
    global _live_yield_until, _live_yield_next_ok
    try:
        from services.user_activity import user_is_active

        mono = time.monotonic()
        with _LIVE_YIELD_LOCK:
            until = _live_yield_until
            if until <= mono:
                # No open window. Open one only when somebody is active AND the
                # cooldown allows it; otherwise go straight to the fetch.
                if mono < _live_yield_next_ok or not user_is_active():
                    return
                until = mono + _LIVE_REFRESH_YIELD_MAX_SEC
                _live_yield_until = until
                _live_yield_next_ok = until + _LIVE_REFRESH_YIELD_COOLDOWN_SEC
        # Outside the lock: every channel of the wave parks on the same deadline.
        while True:
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(_LIVE_REFRESH_YIELD_STEP_SEC, remaining))
    except Exception:  # noqa: BLE001 - the yield must never fail a refresh
        logger.debug("live: swallowed in a best-effort path", exc_info=True)


def _refresh_channel_live_cache(
    channel_id: str,
    channel: dict,
    platform_pool: Optional[ThreadPoolExecutor] = None,
    *,
    fast: bool = False,
) -> dict:
    """Re-fetch a channel's live status and update the cache. Returns the payload."""
    # A PERSON'S CLICK OUTRANKS THE BACKGROUND CACHE.
    #
    # The boot burst launches up to 45 channels into 4 warm x 8 platform
    # workers, and each YouTube channel there is a yt-dlp extract (1-6 s of
    # CPU). Measured 2026-10-31 on this box: with the API just up, the gate's
    # FIRST live tile click took 3 721 / 4 298 / 4 580 ms, while the same click
    # on the same tile measured 587-1 303 ms once the burst had drained. The
    # burst is a nicety; the first click is the product. ``user_is_active()``
    # is the chokepoint the rest of the app already honours, so a refresh that
    # wakes up while somebody is previewing waits instead of competing.
    #
    # The wait is ONE shared window for the whole wave (see
    # `_stand_down_for_user`): paying it per channel is what made 51 channels
    # take 178 s against a 60 s TTL and left `stale: 51` permanent.
    # A cheap native status read costs ~0.3-1.5 s and IS the detection path:
    # parking it for up to 10 s on every owner click was how a stream that
    # just went live stayed invisible. Only the FULL fetch stands down.
    if not fast:
        _stand_down_for_user()
    try:
        if platform_pool is not None:
            payload = _fetch_channel_live_payload(channel, platform_pool, fast=fast)
        elif fast:
            payload = _fetch_channel_live_payload(channel, fast=True)
        else:
            # 1-arg call keeps existing monkeypatched signatures working
            # (tests stub _fetch_channel_live_payload(channel)).
            payload = _fetch_channel_live_payload(channel)
    except Exception as exc:
        _note_refresh_failure(channel_id)
        logger.debug("live_status refresh failed for %s: %s", channel_id, exc)
        # Keep stale cache rather than wiping it; transient failures shouldn't
        # erase a confirmed-live state from the UI — but only within the
        # max-stale bound; older than that, report unknown (empty).
        with _LIVE_STATUS_LOCK:
            cached = _LIVE_STATUS_CACHE.get(channel_id)
        if cached and (time.monotonic() - cached[0]) < _LIVE_STATUS_MAX_STALE_SEC:
            # Only stale-serve if channel was known live, never stale "not live"
            cached_live = cached[1].get("live", [])
            if cached_live:
                return cached[1]
        return {"live": [], "channel_id": channel_id}
    _LIVE_REFRESH_BACKOFF.pop(channel_id, None)
    with _LIVE_STATUS_LOCK:
        _LIVE_STATUS_CACHE[channel_id] = (time.monotonic(), payload)
        _LIVE_RECENTLY_ADDED.pop(channel_id, None)  # fast-path consumed
    _save_live_status_cache()
    return payload


# Upstream sentences that mean "this channel is NOT live right now". yt-dlp
# words it per extractor; the Twitch one is the measured string.
_NOT_LIVE_MARKERS = (
    "not currently live",
    "is offline",
    "channel is offline",
    "no live stream",
    "user is not live",
)


def invalidate_live_status_for_url(url: str, reason: str) -> bool:
    """Drop a channel's LIVE badge the moment the server PROVES it is offline.

    Measured 2026-11-15 on the owner's tab: a live tile for `lubumr` painted
    from a cache entry inside `_LIVE_STATUS_MAX_STALE_SEC` (600 s), the channel
    had gone offline, and the click then waited the full upstream resolve before
    `/status` answered `resolve_error: "ERROR: [twitch:stream] lubumr: The
    channel is not currently live"`. `GET /api/live/twitch?login=lubumr`
    answered `live=False` in 464 ms — the fact was known in half a second and
    the popup spent 30 s on it.

    A resolve error is BETTER evidence than the cached badge: it came from the
    platform, not from a poll that predates the stream ending. So the entry is
    rewritten to "not live" and the backoff is cleared, which makes the next
    poll re-probe instead of re-serving a badge the server just refuted.

    Returns True when an entry was changed. Never raises: this runs on the
    response path and a cache fix must not fail a preview.
    """
    text = (reason or "").strip().lower()
    if not text or not any(m in text for m in _NOT_LIVE_MARKERS):
        return False
    slug = _login_from_live_url(url)
    if not slug:
        return False
    try:
        with _LIVE_STATUS_LOCK:
            changed = False
            for cid, (ts, payload) in list(_LIVE_STATUS_CACHE.items()):
                live = payload.get("live") or []
                if not live:
                    continue
                still_live = [
                    row
                    for row in live
                    if _row_login(row).lower() != slug
                ]
                if len(still_live) == len(live):
                    continue
                _LIVE_STATUS_CACHE[cid] = (
                    ts,
                    {**payload, "live": still_live},
                )
                _LIVE_REFRESH_BACKOFF.pop(cid, None)
                changed = True
        if changed:
            _save_live_status_cache()
            logger.info(
                "live status invalidated by a resolve error: slug=%s reason=%.80s",
                slug,
                reason,
            )
        return changed
    except Exception:  # noqa: BLE001 - a cache fix must never fail a preview
        logger.debug("invalidate_live_status_for_url failed", exc_info=True)
        return False


def _login_from_live_url(url: str) -> str:
    """The channel login a live HLS URL names, lowercased; "" when it names none.

    Twitch masters live at `/api/channel/hls/<login>.m3u8`; Kick at
    `/stream/<slug>/...` or `/<slug>/playlist.m3u8`.
    """
    low = (url or "").lower()
    m = re.search(r"/api/channel/hls/([a-z0-9_]+)\.m3u8", low)
    if m:
        return m.group(1)
    m = re.search(r"kick\.com/stream/([a-z0-9_]+)", low)
    if m:
        return m.group(1)
    m = re.search(r"/([a-z0-9_]+)/playlist\.m3u8", low)
    if m:
        return m.group(1)
    return ""


def _row_login(row: dict) -> str:
    for key in ("login", "slug", "channel", "name"):
        val = str((row or {}).get(key) or "").strip()
        if val:
            return val
    return ""


def warm_channel_live_status(channel_id: str) -> None:
    """Kick a background refresh for one channel. Used by the polling frontend
    to refresh on every tick without waiting on a synchronous extract."""
    settings = settings_mgr.get()
    channel: Optional[dict] = None
    for ch in (settings.saved_channels or []):
        saved_id = ch.get("id")
        if saved_id is None:
            continue
        if str(saved_id) == str(channel_id):
            channel = ch
            break
    if channel is None:
        return
    _submit_refresh(str(channel_id), channel)


def _assert_live_cache_populated(channel_id: str, deadline_sec: float = 10.0) -> None:
    """Background verifier: poll until channel_id appears in _LIVE_STATUS_CACHE
    or deadline elapses. Runs on a daemon thread so it never blocks the caller.

    Logs loudly (warning) instead of asserting: this runs on a production
    daemon thread where an AssertionError is uncaught noise — the 10s window
    legitimately trips when a platform refresh is slow, and the badge being
    briefly delayed is a warning, not a crash.
    """
    deadline = time.monotonic() + deadline_sec
    while time.monotonic() < deadline:
        with _LIVE_STATUS_LOCK:
            if channel_id in _LIVE_STATUS_CACHE:
                return
        time.sleep(0.2)
    # Warn loudly so the delay is visible in logs/tests, but never raise.
    logger.warning(
        "live badge may be delayed for %s: not in _LIVE_STATUS_CACHE after %ss",
        channel_id,
        deadline_sec,
    )


def trigger_live_detection(channel_id: str) -> None:
    """Immediately kick a background refresh for ONE newly-added channel.

    Called by the settings router when a channel is added via POST /api/settings
    so the frontend sees its LIVE badge within ~10s instead of waiting for the
    next 60s poll cycle.  Also stamps the fast-path so the first cache read
    after add skips the TTL check and always fetches fresh.
    """
    with _LIVE_STATUS_LOCK:
        _LIVE_RECENTLY_ADDED[channel_id] = time.monotonic()
    # A channel the user just added/re-checked must not inherit the 300 s
    # "not live" answer the YouTube memo now keeps (live_capture
    # _YT_LIVE_NEGATIVE_TTL_SEC), or the fresh detection below would be served
    # the old negative and the badge would wait out the window.
    try:
        from services.live_capture import clear_negative_live_memo

        clear_negative_live_memo()
    except Exception:
        logger.debug("negative live memo clear failed", exc_info=True)
    warm_channel_live_status(channel_id)
    # Verify the background refresh lands in cache within 10s; logs a warning
    # on delay instead of asserting (runs on a production daemon thread).
    t = threading.Thread(
        target=_assert_live_cache_populated, args=(channel_id, 10.0), daemon=True
    )
    t.start()


def _reap_burst_pools(warm_pool: ThreadPoolExecutor, plat_pool: ThreadPoolExecutor) -> None:
    """Daemon reaper for the boot burst: wait for the burst to drain (each
    warm worker waits on its platform futures), then close both pools. Runs
    on a daemon thread so a slow yt-dlp retry can never hold the live-warm
    thread or the completion log hostage."""
    try:
        warm_pool.shutdown(wait=True)
    finally:
        plat_pool.shutdown(wait=False)


_WARM_BURST_WORKERS = 2


def _group_saved_channels(channels) -> list:
    """[(row to look up, every saved id naming it)] — one entry per channel.

    Two saved rows that name the same platform handles ask the platform the
    same question, so the warm must pay for ONE of them
    (`content_key.channel_identity` defines "same handles"). Every id is kept
    so the answer can be aliased onto the duplicates: the strip is read per
    saved id, and a deduped lookup must not leave a row's tile cold.
    """
    order: list = []
    groups: Dict[tuple, list] = {}
    for ch in channels or []:
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        key = channel_identity(ch)
        hit = groups.get(key)
        if hit is None:
            hit = groups[key] = [ch, []]
            order.append(key)
        hit[1].append(cid)
    return [(groups[key][0], groups[key][1]) for key in order]


def batch_refresh_channel_live_status(channels, *, platform_pool=None,
                                      stop_event: threading.Event | None = None) -> dict:
    """Refresh a whole watchdog pass with ONE live-status request per platform.

    Twitch: every distinct login's GQL status arrives in ONE batch POST
    (``services.twitch_gql_service.get_channels_stream_status_sync``), then
    each channel's payload is built by the SAME ``_fetch_channel_live_payload``
    builder the single-channel path uses — the ``live`` entries the watchdog
    reconciles are therefore the same dicts as before.

    Kick / YouTube: no multi-channel status endpoint exists
    (``services/kick_api_service.py`` documents only
    ``GET /api/v2/channels/{slug}``; YouTube resolves one handle at a time),
    so those stay on the per-channel fetchers, bounded by the pass's
    ``platform_pool`` == ``MAX_LOOKUPS_IN_FLIGHT`` in the watchdog.

    Returns ``ready``: the ids whose cache is fresh after this call. The
    watchdog uses it to skip its lookup jitter (a cache read is not wire work).
    """
    rows = _group_saved_channels(channels)
    if not rows:
        return {"channels": 0, "refreshed": 0, "ready": set(), "twitch_batches": 0}

    from services import twitch_gql_service

    now = time.monotonic()
    stale: list = []
    ready: set = set()
    for ch, cids in rows:
        cid = cids[0]
        cached = _LIVE_STATUS_CACHE.get(cid)
        added = _LIVE_RECENTLY_ADDED.get(cid)
        recently_added = added is not None and (now - added) < _LIVE_RECENTLY_ADDED_WINDOW_SEC
        if cached and (now - cached[0]) < _LIVE_STATUS_TTL_SEC and not recently_added:
            # A fresh entry is what `_poll_live` would have read anyway.
            ready.update(cids)
        else:
            stale.append((ch, cids))

    logins = sorted({
        (ch.get("twitchSlug") or "").strip().lower()
        for ch, _ in stale if (ch.get("twitchSlug") or "").strip()
    })
    statuses = twitch_gql_service.get_channels_stream_status_sync(logins) if logins else {}

    # One wave-wide stand-down, as the old per-channel refreshes did (they
    # shared `_live_yield_until`); a user click still outranks this pass.
    # ONE wave: every platform fetch of every stale channel is submitted to
    # the SAME bounded pool before any future is settled. Settling a whole
    # channel before starting the next left a slot idle behind that channel's
    # slowest future — MEASURED 2026-11-27, 65 channels: mean 1.09 of 2 slots
    # busy, 89 485 ms wall against an 85 734 ms YouTube tail. The number of
    # requests in flight is unchanged: it is still the pass's bounded pool.
    pool = platform_pool or _PLATFORM_FETCH_POOL
    states: list[dict] = []
    pending: dict = {}
    for ch, cids in stale:
        if stop_event is not None and stop_event.is_set():
            break
        jobs = _submit_live_platform_fetches(
            ch, pool, twitch_statuses=statuses)
        state = {"ch": ch, "cids": cids, "infos": {}, "ok": 0,
                 "left": len(jobs), "attempted": len(jobs)}
        states.append(state)
        for plat, ident, fut in jobs:
            pending[fut] = (state, plat, ident)

    refreshed = 0

    def _land(state: dict) -> None:
        nonlocal refreshed
        try:
            payload = _build_live_payload(
                state["ch"], state["infos"], state["ok"],
                attempted=state["attempted"])
        except Exception as exc:
            logger.debug("live status batch refresh failed for %s: %s",
                         state["cids"][0], exc)
            return
        with _LIVE_STATUS_LOCK:
            stamp = time.monotonic()
            for cid in state["cids"]:
                # The warm path checks payload["channel_id"] against the saved
                # id, so each aliased duplicate needs its OWN id — the live
                # entries themselves stay the same list objects.
                first = state["cids"][0]
                aliased = dict(payload, channel_id=cid) if cid != first else payload
                _LIVE_REFRESH_BACKOFF.pop(first, None)
                _LIVE_RECENTLY_ADDED.pop(cid, None)
                _LIVE_STATUS_CACHE[cid] = (stamp, aliased)
        ready.update(state["cids"])
        refreshed += 1

    # A channel with no platform slug asks nothing; its empty payload still
    # lands, as it did when the serial loop built it.
    for state in states:
        if not state["attempted"]:
            _land(state)

    while pending:
        if stop_event is not None and stop_event.is_set():
            for fut in pending:
                fut.cancel()
            break
        done, _ = wait(
            pending, timeout=0.25 if stop_event is not None else None,
            return_when=FIRST_COMPLETED,
        )
        for fut in done:
            state, plat, ident = pending.pop(fut)
            state["ok"] += _collect_live_fetch(
                state["ch"], plat, ident, fut, state["infos"])
            state["left"] -= 1
            if not state["left"]:
                _land(state)

    if refreshed:
        _save_live_status_cache()
    limit = twitch_gql_service.TWITCH_STATUS_BATCH_LIMIT
    return {
        "channels": len(rows),
        "refreshed": refreshed,
        "ready": ready,
        "twitch_batches": (len(logins) + limit - 1) // limit,
    }


def _alias_live_payload(channel_ids: tuple, fut) -> None:
    """Give every duplicate saved row the payload ONE refresh paid for."""
    try:
        payload = fut.result()
    except Exception as exc:  # noqa: BLE001 - a failed refresh leaves the siblings cold
        logger.debug("live payload alias failed for %s: %s", channel_ids, exc)
        return
    if not isinstance(payload, dict):
        return
    with _LIVE_STATUS_LOCK:
        now = time.monotonic()
        for cid in channel_ids:
            _LIVE_STATUS_CACHE[cid] = (now, payload)
    _save_live_status_cache()


def warm_all_saved_channel_live_status() -> None:
    """Pre-warm the live-status cache for every saved channel at server startup.

    Runs on the daemon warm thread spawned from app.py lifespan — never blocks
    the API. The first detection after boot is a BURST, but a two-wide one:
    the first screen fills from the PERSISTED cache
    (`_load_live_status_cache`, so a restart paints instantly) and the burst
    only refreshes it. The steady-state pools (6 warm / 6 platform,
    `_LIVE_WARM_WORKERS` x `_LIVE_PLATFORM_WORKERS`) stay theirs; this pass
    owns `_WARM_BURST_WORKERS` x `_WARM_BURST_WORKERS`.

    The width has been falling for a measured reason each time. Measured on
    19 channels (2026-08): 4x6 = 18.6-24.5s, 8x12 = 10.6-14.2s, 12x18 =
    12.5-13.7s, 16x24 = 29.7s (the widest burst thunders the herd). On 39
    channels (2026-10-20) 8x12 launched ~117 remote fetches in one wave, the
    API stopped answering and dev-all reclaimed :7897 - five bursts in two
    minutes - so it became 4x8. MEASURED 2026-11-21 00:13:40-42
    (tmp/vodrip-api-quiet.log): 4x8 plus the archive watchdog's own six-wide
    steady pool put 13+ sockets on www.youtube.com in the same second - 20+
    "urllib3 ... Connection pool is full, discarding connection:
    www.youtube.com" lines, then `services.yt_gate: YouTube bot-gate cooldown`
    and three `services.rate_budget: youtube limit event`s. Two by two is the
    current answer: the warm is a nicety, the boot is the product.

    Rows naming the same handles are looked up ONCE (`_group_saved_channels`)
    and the payload is aliased onto the duplicate ids, so a settings file
    with 37 rows over 17 channels costs 17 lookups, not 37.

    The burst is fire-and-forget: this function submits the channels then
    returns (never waits on the pools). A channel whose payload is still
    inside `_LIVE_STATUS_MAX_STALE_SEC` is NOT re-probed — the persisted
    cache already answers the first strip, and anything stale is refreshed
    on demand by `/api/channels/live-status`. The remaining submissions are
    batched with no per-channel sleep; the 2x2 pool is their only bound.
    """
    try:
        settings = settings_mgr.get()
    except Exception:
        logger.debug("live warm: settings unavailable", exc_info=True)
        return
    channels = settings.saved_channels or []
    if not channels:
        logger.debug("live warm: no saved channels")
        return
    groups = _group_saved_channels(channels)
    deduped = len(channels) - len(groups)
    started = time.monotonic()
    # A restart must not redo what disk already answered. The live-status
    # cache is hydrated from disk before the lifespan starts (49 entries in
    # the seat log), so a channel whose payload is inside the stale bound is
    # ALREADY what the first strip paints. The old code re-submitted all 63
    # channels with a jittered sleep each (~6-8 s of submission) and paid 63
    # platform fetches behind the owner's first paint. The cache key is the
    # channel id plus the payload's own channel_id, so a remapped row is not
    # mistaken for a warm one.
    now = time.monotonic()
    stale_groups: list[tuple[dict, list[str]]] = []
    skipped = 0
    for ch, cids in groups:
        cached = _LIVE_STATUS_CACHE.get(cids[0])
        if (
            cached
            and (now - cached[0]) < _LIVE_STATUS_MAX_STALE_SEC
            and cached[1].get("channel_id") == cids[0]
        ):
            skipped += 1
        else:
            stale_groups.append((ch, cids))
    count = 0
    n = 0
    if stale_groups:
        # Tests (and embedders) monkeypatch _LIVE_WARM_POOL with a stub pool
        # that never executes; the burst pools would bypass it and run real
        # platform fetches. Fall back to the queued path for a stub pool.
        if not isinstance(_LIVE_WARM_POOL, ThreadPoolExecutor):
            for ch, cids in stale_groups:
                if _submit_refresh(cids[0], ch) is not None:
                    count += 1
            if count:
                logger.info(
                    "live warm: channels=%d lookups=%d deduped=%d ms=%d "
                    "(queued) skipped_fresh=%d",
                    len(channels), count, deduped,
                    int((time.monotonic() - started) * 1000), skipped,
                )
            return
        n = max(1, min(len(stale_groups), _WARM_BURST_WORKERS))
        warm_pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="live-boot-warm")
        plat_pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="live-boot-plat")
        try:
            for ch, cids in stale_groups:
                fut = _submit_refresh(
                    cids[0], ch, warm_pool=warm_pool, platform_pool=plat_pool
                )
                if fut is None:
                    continue
                count += 1
                if len(cids) > 1:
                    fut.add_done_callback(
                        lambda f, extra=tuple(cids[1:]): _alias_live_payload(extra, f)
                    )
        finally:
            # Reap in a daemon thread, do NOT shut down here: an immediate
            # shutdown(wait=False) makes the pools reject the warm workers'
            # platform submits mid-burst ("cannot schedule new futures after
            # shutdown") and silently drops channels. The reaper waits for
            # the burst to drain; the cache fills incrementally as each
            # channel settles and the 3s polls pick each entry up.
            threading.Thread(
                target=_reap_burst_pools,
                args=(warm_pool, plat_pool),
                daemon=True,
                name="live-boot-reap",
            ).start()
    logger.info(
        "live warm: channels=%d lookups=%d deduped=%d ms=%d burst=%dx%d skipped_fresh=%d",
        len(channels), count, deduped,
        int((time.monotonic() - started) * 1000), n, n, skipped,
    )


@router.get("/channels/live-status")
def channels_live_status_batch() -> dict:
    """Live status for EVERY saved channel in ONE request, always from cache.

    Why this exists: the Channels tab used to poll one channel at a time
    (``/api/channels/{id}/live``), so a 39-channel grid meant 39 requests, and
    each request that crossed the 60s TTL WAITED on a platform fetch (Kick
    ~0.7s, Twitch ~2s, YouTube ~6s). The owner saw "clicked Canais, ~5s until
    the livestreams of all appeared" — that wait was this wave, not the cache.

    This endpoint never waits: it returns whatever the cache holds (the cache
    is persisted to disk, so a restart paints immediately) and kicks a
    background refresh for anything stale or missing. The next poll — 3 s on
    the visible cadence — picks the refreshed entry up. An OFFLINE channel is
    re-probed every ``_LIVE_PROBE_TTL_SEC`` with native platform status reads
    (that is the transition we must catch); a LIVE channel keeps the 60 s TTL
    because its cached HLS URL/headers must stay clickable. Staleness is
    bounded by ``_LIVE_STATUS_MAX_STALE_SEC``: past that a channel reports
    unknown rather than a days-old "LIVE" lie.

    Response: ``{"statuses": {channel_id: {live: [...], channel_id: ...}},
    "stale": <n>}`` — same per-channel payload shape as the single endpoint.
    """
    try:
        settings = settings_mgr.get()
    except Exception:
        logger.debug("live batch: settings unavailable", exc_info=True)
        return {"statuses": {}, "stale": 0}
    channels = settings.saved_channels or []
    now = time.monotonic()
    statuses: Dict[str, dict] = {}
    refresh: list = []
    with _LIVE_STATUS_LOCK:
        for ch in channels:
            cid = str(ch.get("id") or "")
            if not cid:
                continue
            # The display name travels with the status so the START VIEW can paint
            # live tiles from this 20 KB response alone, without waiting for
            # /api/settings - which carries the whole saved-channel graph and was
            # measured at 3.2 MB / 4-12 s on 2026-10-26. The strip is the first
            # thing the owner sees; it must not be serialized behind that blob.
            name = str(ch.get("displayName") or "")
            cached = _LIVE_STATUS_CACHE.get(cid)
            if not cached:
                statuses[cid] = {"live": [], "channel_id": cid, "name": name}
                refresh.append((cid, ch, True))  # cold: cheap first probe
                continue
            ts, payload = cached
            age = now - ts
            if age >= _LIVE_STATUS_MAX_STALE_SEC:
                payload = {"live": [], "channel_id": cid}
            known_live = isinstance(payload, dict) and bool(payload.get("live"))
            ttl = _LIVE_STATUS_TTL_SEC if known_live else _LIVE_PROBE_TTL_SEC
            if age >= ttl and not _refresh_backing_off(cid):
                refresh.append((cid, ch, not known_live))
            # Copy, never mutate: the cached dict is shared with every other reader.
            # A payload that is not a dict cannot be copied and must not take the
            # whole response down with it — treat it as the cold row it is.
            if not isinstance(payload, dict):
                statuses[cid] = {"live": [], "channel_id": cid, "name": name}
                refresh.append((cid, ch, True))
                continue
            payload = dict(payload)
            payload["name"] = name
            statuses[cid] = payload
    # Background only — never block the request path on a platform fetch.
    for cid, ch, fast in refresh:
        _submit_refresh(cid, ch, fast=fast)
    return {"statuses": statuses, "stale": len(refresh)}


@router.get("/channels/{channel_id}/live")
def channel_live_status(channel_id: str) -> dict:
    """Aggregate live status for a saved channel across all platforms.

    Returns the cached payload (warm or last-refreshed) immediately while it
    is younger than the TTL. On a TTL-trip it kicks a refresh and WAITS for
    it (bounded by ``_LIVE_REFRESH_WAIT_SEC``) so this poll returns the
    FRESH payload — the poll that crosses the TTL is the one that updates the
    badge. The old fire-and-forget path served the stale payload here and the
    frontend only saw the refresh on its next poll (60s later), which made
    LIVE badges lag a full poll cycle behind the streamer going live. A true
    cold miss returns an empty payload instantly and lets the warm pool fill
    the cache. The response shape is unchanged from the prior synchronous
    version: ``{"live": [...], "channel_id": ...}``.
    """
    settings = settings_mgr.get()
    channel: Optional[dict] = None
    for ch in (settings.saved_channels or []):
        saved_id = ch.get("id")
        if saved_id is None:
            continue
        if str(saved_id) == str(channel_id):
            channel = ch
            break

    if channel is None:
        raise HTTPException(404, "Channel not found")

    cid = str(channel_id)
    now = time.monotonic()
    with _LIVE_STATUS_LOCK:
        cached = _LIVE_STATUS_CACHE.get(cid)

    if cached:
        ts, payload = cached
        known_live = isinstance(payload, dict) and bool(payload.get("live"))
        ttl = _LIVE_STATUS_TTL_SEC if known_live else _LIVE_PROBE_TTL_SEC
        if (now - ts) < ttl:
            return payload
        # TTL-trip: WAIT (bounded) on the kicked refresh and return the FRESH
        # payload. An offline channel takes the cheap path here too: the poll
        # that crosses its probe bound is the one that sees the new stream.
        fut = _submit_refresh(cid, channel, fast=not known_live)
        if fut is not None:
            try:
                return fut.result(timeout=_LIVE_REFRESH_WAIT_SEC)
            except TimeoutError:
                logger.debug("live status refresh wait timed out for %s", cid)
            except Exception as exc:
                logger.debug("live status refresh wait failed for %s: %s", cid, exc)
        # Refresh unavailable/timed out: serve last-known only within the
        # max-stale bound (never a days-old "LIVE" lie); older → unknown.
        if (time.monotonic() - ts) >= _LIVE_STATUS_MAX_STALE_SEC:
            payload = {"live": [], "channel_id": cid}
        return payload

    # True cold miss (boot before the warm finishes): return empty instantly
    # and schedule the cheap background probe.
    _submit_refresh(cid, channel, fast=True)
    return {"live": [], "channel_id": cid}


# ---------------------------------------------------------------------------
# Live download endpoint — registered in downloads.py router
# ---------------------------------------------------------------------------


def _build_live_output_path(title: str, platform: str, channel: str) -> str:
    """Build output filename for a live recording.

    reuses UserSettings output dir. Upgrade to a dedicated output dir
    for DVR recordings when the settings schema supports it.
    """
    from pathlib import Path
    import re

    settings = settings_mgr.get()
    out_dir = Path(settings.output_folder or "downloads")
    safe_ch = re.sub(r"[^\w.-]", "_", (channel or "live").strip())
    safe_title = re.sub(r"[^\w.-]", "_", (title or "stream").strip())
    out_dir.mkdir(parents=True, exist_ok=True)
    # Sequential number dedup
    candidate = out_dir / f"{safe_ch}_{safe_title}_{platform}.mp4"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{safe_ch}_{safe_title}_{platform}_{counter}.mp4"
        counter += 1
    return str(candidate)


# ---------------------------------------------------------------------------
# Live chat stream (per-viewer SSE) + fast-clip capability
# ---------------------------------------------------------------------------
#
# The livestream popup docks a LIVE chat panel right of the video. There is no
# archived chat for a viewer session, so each SSE connection builds a fresh
# per-viewer sink (reusing the SAME capture classes as the archive watchdog —
# Twitch anon IRC / Kick Pusher / yt-dlp live_chat) with a flush callback that
# pushes rows into the connection's asyncio queue instead of writing to the
# archive. `video_id` is viewer-scoped (never a saved video id), so a viewer
# stream can never collide with or pollute archive rows. Disconnect stops the
# sink (interrupting the IRC socket / pusher ws / yt-dlp process).

@router.get("/chat/emotes")
def chat_emotes(
    platform: Optional[str] = Query(None, description="twitch | kick | youtube"),
    slug: Optional[str] = Query(None, description="channel login"),
) -> dict:
    """Custom + official emotes for one channel (render-only; Twitch + Kick).

    Twitch returns BTTV/FFZ/7TV customs plus official Twitch globals, merged
    in Chatterino priority order (FFZ channel > BTTV channel > 7TV channel >
    FFZ global > BTTV global > 7TV global > Twitch global); name collisions
    keep the first (highest-priority) provider, so channel/global customs
    shadow official Twitch emotes like LUL. Kick returns 7TV channel emotes
    plus BTTV/7TV custom globals (no FFZ, no official Twitch emotes).
    Unknown platform or network failure returns ``{"emotes": []}`` — chat
    rendering must never break because emotes fail. Emotes are display-only:
    stored message text and search indexes are never touched. The service is
    lazy-imported so this router never pulls chat-emote deps into the app
    boot path.
    """
    if not platform or not slug:
        raise HTTPException(status_code=400, detail="platform and slug are required")
    from services.chat_emotes import fetch_emotes

    return {"emotes": fetch_emotes(platform, slug)}


# Heavy archive reads get their own pool. A `def` route runs on AnyIO's shared
# worker pool, and a chat-backlog query is a multi-second SQLite read on a 9.6 GB
# archive that spins on the archive's write lock. Measured 2026-10-30 with
# py-spy while the preview arms were failing: several AnyIO workers parked in
# `archive_db.query -> chat_history_for_channel`, and `GET /api/health` itself
# timed out at 90 s in the same window — i.e. the backlog was occupying the pool
# that every other sync route (live-status, previews/status, settings) needs.
# This pool is small and separate for the same reason `HEALTH_EXECUTOR` is.
_CHAT_BACKLOG_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-backlog")


@router.get("/chat/history")
async def chat_history(
    platform: str = Query(..., description="twitch | kick | youtube"),
    slug: str = Query(..., description="channel login"),
    limit: int = Query(50, ge=1, le=500, description="max backlog rows"),
) -> dict:
    """Archived chat captured BEFORE the current session for one channel —
    the Chatterino-style backlog the live panel pre-fills on open (e.g. a
    channel added now still shows earlier captured chat). Spans every
    archived video of the channel (watchdog live captures included, matched
    case-insensitively on videos.channel), ordered oldest→newest. Best-
    effort: empty DB / no captures / unknown channel → ``{"messages": []}``,
    never 500 — the panel treats the backlog as optional. The service is
    lazy-imported so this router never pulls archive deps into boot.
    """
    plat = (platform or "").lower()
    if plat not in CHAT_PLATFORM_KWARG or not slug:
        raise HTTPException(status_code=400, detail="platform must be one of twitch/kick/youtube and slug is required")
    from services.archive_db import chat_history_for_channel

    loop = asyncio.get_running_loop()
    messages = await loop.run_in_executor(
        _CHAT_BACKLOG_POOL, chat_history_for_channel, plat, slug, limit
    )
    return {"messages": messages}


class FastClipRequest(BaseModel):
    platform: str = Field(..., description="twitch | kick | youtube")
    slug: str = Field(..., description="channel slug / login / @handle")
    duration_sec: int = Field(30, ge=1, le=60, description="clip duration in seconds (1..60)")


@router.post("/live/clip")
def fast_live_clip(req: FastClipRequest) -> dict:
    """Fast live-clip: Kick/YouTube cut via ffmpeg, Twitch via browser editor.

    Kick/YouTube resolve the live HLS master, ffmpeg -c copy to a temp file
    and return available:true only if the file exists and is >1 KiB. Twitch
    still routes to the browser clip editor (cookie flow) and always returns
    available:false with the needed cookie hint.
    Offloaded via to_thread-capable helper: callers should still rate-limit.
    Temp files older than 24h are reaped on each request.
    """
    plat = (req.platform or "").lower()
    slug = (req.slug or "").strip()
    if not slug:
        raise HTTPException(status_code=400, detail="channel is required")
    # whitelist slug charset — prevents path-injection via slug "a/b"
    import re as _re
    if plat in ("twitch", "kick"):
        if not _re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", slug):
            raise HTTPException(status_code=400, detail="invalid channel slug")
    elif plat == "youtube":
        if not _re.fullmatch(r"@?[A-Za-z0-9_\.\-]{1,64}", slug):
            raise HTTPException(status_code=400, detail="invalid channel slug")
    if plat not in ("twitch", "kick", "youtube"):
        raise HTTPException(status_code=400, detail="platform must be one of twitch/kick/youtube")
    if plat == "twitch":
        return {
            "available": False,
            "reason": "Twitch live clips are created in the browser clip editor (cookie extension flow).",
            "needed": [
                "Logged-in Twitch session cookie in the browser",
                "VOD.RIP cookie extension (clip_assist content script)",
            ],
        }
    try:
        from services.live_capture import kick_live_info, youtube_live_info
        from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe
        import tempfile, time as _tm
        from pathlib import Path as _P
        # reap stale clips (>24h) — best-effort, keeps temp bounded
        try:
            _clip_dir = _P(tempfile.gettempdir()) / "VOD.RIP-live-clips"
            if _clip_dir.exists():
                _now = _tm.time()
                for _f in _clip_dir.iterdir():
                    try:
                        if _now - _f.stat().st_mtime > 86400:
                            _f.unlink(missing_ok=True)
                    except Exception:
                        logger.debug("live: swallowed in a best-effort path", exc_info=True)
        except Exception:
            logger.debug("live: swallowed in a best-effort path", exc_info=True)
        info = (kick_live_info if plat == "kick" else youtube_live_info)(slug)
        if not info or not info.get("url"):
            reason = (info or {}).get("reason") or f"{plat} channel offline or no live master"
            return {"available": False, "reason": reason, "needed": [reason]}
        ffmpeg = _resolve_ffmpeg_exe()
        out_dir = _P(tempfile.gettempdir()) / "VOD.RIP-live-clips"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in slug)[:40]
        out = out_dir / f"{plat}_{safe}_{req.duration_sec}s.mp4"
        cmd = [ffmpeg, "-y", "-i", info["url"], "-t", str(req.duration_sec), "-c", "copy", str(out)]
        hdrs = info.get("headers") or {}
        if hdrs:
            hdr_str = "\r\n".join(f"{k}: {v}" for k, v in hdrs.items()) + "\r\n"
            idx = cmd.index("-i")
            cmd[idx:idx] = ["-headers", hdr_str]
        # runs synchronously on the worker thread; upgrade to BackgroundTasks or capped threadpool when clipping rate grows.
        proc = hidden_spawn.run(cmd, capture_output=True, timeout=30 + req.duration_sec)
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 1024:
            return {"available": True, "path": str(out), "reason": "local HLS segment"}
        err = (proc.stderr or b"").decode("utf-8", "replace")[-400:]
        return {"available": False, "reason": f"ffmpeg clip failed: {err or proc.returncode}", "needed": ["ffmpeg available and a live stream"]}
    except Exception as exc:
        return {"available": False, "reason": str(exc)[:400], "needed": [str(exc)[:80]]}
