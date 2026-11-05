"""Session-scoped HLS proxy for in-browser VOD trim preview (no ffmpeg)."""
from __future__ import annotations
import hashlib
import json
import logging
import math
import os
import re
import socket
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
# `concurrent.futures.TimeoutError` is the one `Future.result(timeout=...)`
# raises. Aliased so it cannot be confused with a socket read timeout.
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse
from services.ytdlp_service import (
    MIN_VALID_OUTPUT_BYTES,
    _build_ydl_opts,
    _extract_hls_info,
    _find_hls_format,
    build_url,
    detect_platform,
    is_clip_url,
)
# session.py — Preview sessions
logger = logging.getLogger(__name__)

from services.preview.warm import (
    _warm_rate_limit_check, _record_warm_failure,
    _put_resolved_stream_cache, _get_resolved_stream_cached,
    _build_youtube_session_snapshot, _put_session_snapshot,
    _get_session_snapshot, _get_session_snapshot_closest, invalidate_session_snapshot,
    invalidate_resolved_stream_cache, _build_and_cache_youtube_snapshot,
    _resolve_and_cache_youtube_snapshot, _invalidate_youtube_resolve_caches,
    invalidate_youtube_preview_caches, _youtube_warm_inflight_key,
    kickoff_youtube_warm, kickoff_youtube_full_mux_warm,
    set_active_youtube_preview, await_youtube_warm_if_pending,
    youtube_warm_is_pending,
    _await_youtube_warm_catchup, _enqueue_full_warm,
    warm_youtube_preview_resolve, warm_youtube_resolve_only,
    kickoff_youtube_batch_warm, kickoff_youtube_preflight_mux,
    _youtube_preflight_mux, _preflight_seg0_ready,
    _preflight_mux_dir, _try_adopt_preflight_mux,
)

SESSION_TTL_SEC = 1800  # 30 min — long browsing rarely exceeds 30 min; channels page keeps last-touched in localStorage so re-opening is cheap.
LRU_SIZE_HARD_LIMIT = 12
_SESSION_DELETE_GRACE_SEC = 3.0
# A session that is still being READ is never destroyed — not by DELETE, not by
# the LRU. MEASURED (runs/TC-20261022-vodrip-live-stall.md): the live popup
# streamed from a session while the warm wave created new ones; the soft LRU
# evicted it mid-playback, every segment 404'd 3 s later, the <video> fired
# `emptied` and never recovered ("nada que eu clico como preview carrega de
# verdade"). The 3 s DELETE grace is too short for a live player: a 5 s segment
# cadence plus playlist reloads means a healthy stream can be quiet for ~10 s,
# so protection uses a longer idle window than the byte grace.
_SESSION_READ_PROTECT_SEC = 15.0
# ...but "being read" must not be an immortal lease: a page that leaked a
# session id and keeps polling would pin its cache dir forever. Past this age a
# closed session is wiped regardless of reads.
_SESSION_CLOSED_MAX_LINGER_SEC = 300.0

_PERSISTED_SESSION_VERSION = 1
_PERSISTED_SESSION_MAX_AGE_SEC = SESSION_TTL_SEC
PLAYLIST_REWRITE_TTL_SEC = 2
def _run_ffmpeg_in_session_ctx(session_id: str, fn: Callable[[], None]) -> None:
    """Run *fn* with the ffmpeg child-pid download context scoped to *session_id*.

    ``ytdlp_ffmpeg._track_ffmpeg_proc`` registers each spawned ffmpeg PID under
    the active download context (in addition to the process-global set used at
    shutdown). Running the session's mux threads under the session id means
    session cleanup can kill ONLY that session's ffmpeg children instead of
    every session's mux via the process-global ``kill_child_processes``.
    """
    from services.ytdlp_ffmpeg import (
        reset_download_context,
        set_download_context,
    )

    token = set_download_context(session_id)
    try:
        fn()
    finally:
        reset_download_context(token)
# Live sessions refetch media playlists far more often than VODs. A LONG TTL is
# what makes the create-time warm usable by the click.
#
# MEASURED 2026-10-27 (Kick, pinned channel, browser trace + server log): the
# first open pays three SERIAL upstream round trips — master, rung media
# playlist, first fragment — and each one was 0.15-1.7 s, so the total crossed
# the 3000 ms budget whenever one of them spiked (live#1 3592 ms in an otherwise
# green batch). At 0.5 s the rung warm is ALWAYS already expired when the player
# asks (create -> warm -> click is 0.6-1.2 s), i.e. the warm could never be
# served; the player refetched every time. 2 s covers the open window and keeps
# the window at most one segment stale — hls.js then snaps to the live edge on
# its next reload. The cost is stated, not hidden: a rotate/ad-break inside that
# window replays up to 2 s of old fragments instead of 0.5 s.
LIVE_MEDIA_PLAYLIST_TTL_SEC = 2.0
# Same lever for the master: it is the FIRST thing hls.js asks for and the warm
# already holds the rewritten text from create. The old value was the shared VOD
# default (2 s), which a slow create could outlive; the master's rung URLs are
# stable for the life of a live session (verified 2026-10-27: two consecutive
# Kick media playlists carried byte-identical segment URLs), so serving it from
# cache cannot hand the player a dead rung.
#
# 60 s, not 10: a Kick master fetch measured 690-907 ms (TTFB 656-797 ms at
# us-west-2.playback.live-video.net) on EVERY open that missed it, and the misses
# were the whole first-frame budget. The cost of the longer window is a stream
# that restarts inside it: the player keeps rung URLs from before the restart and
# the segment fetch fails. That path is already handled (preview.hls
# authenticated-URL recovery + the popup's one invisible recreate on a fatal
# network error), and a restart is rare compared with a re-open.
LIVE_MASTER_PLAYLIST_TTL_SEC = 60.0
# How long past its TTL a LIVE RUNG playlist may still be SERVED (from cache,
# instantly) while a background refresh replaces it.
#
# Why this exists at all: the rung fetch is a full upstream round trip and it
# sits dead centre of the first-frame path — measured on this box at 156-1740 ms
# on the good runs and multi-second on the bad ones (the same upstream GET
# distribution that makes a 1080p fragment cost 7 s). A player that opens with a
# slightly old rung does NOT wait: hls.js computes its start position from that
# playlist's edge, so it opens a couple of segments further behind live, and the
# next scheduled rung reload (1-2 s later) brings it to the edge. The user sees a
# frame sooner and a preview popup that is 2-8 s behind live is invisible.
# The master is deliberately NOT covered by this grace: a stale rung LIST can
# point at variants that were retired (403), which is a dead preview, not a slow
# one.
LIVE_PLAYLIST_STALE_GRACE_SEC = 8.0
# How long after the player asks for the master the stale-rung shortcut stays
# available — i.e. the OPEN window, not the whole session.
#
# This bound is the difference between a shortcut and a stall. Serving an old
# rung is exactly what makes the first frame fast (its segment URLs are the ones
# the create-time warm already holds, and Kick rotates the CDN edge host on every
# fresh fetch, so a fresh rung INVALIDATES every cached fragment). But a player
# kept on that same rung for the whole session never learns about new segments
# and stops ~one buffer in. hls.js reloads the rung every segment duration, so
# after this window every request takes the normal path and the player advances
# again; the window only covers the seconds where the first frame is at stake.
LIVE_OPEN_WINDOW_SEC = 10.0
_MAX_REWRITTEN_PLAYLIST_BYTES = 32 * 1024 * 1024  # long YouTube VOD media playlists
# Warmed tail fragments: init + the ONE the player opens on (edge-3).
# Measured 2026-10-30: warming five 4-11 MB googlevideo fragments put 25-50 MB
# of background GETs on the same link the click's fragment needs, and the click
# landed LAST (7 444 ms in one run, 480/623 ms in the two beside it). The other
# tail fragments are fetched by the player itself, after the first frame.
PREWARM_SEGMENT_COUNT = 1
# ...AND ONE MORE WHEN THE SEGMENT IS CHEAP. The rule above is about YouTube's
# 4-11 MB googlevideo fragments, where five tail fragments put 25-50 MB in front
# of the click. A Twitch VOD segment is 362 KB, and on that platform the SECOND
# segment is what the player's first frame waits on - measured 2026-11-01,
# sid=ab3b59c1: segment 1 was a 31 ms prefetch hit, segment 2 was a cold upstream
# fetch that took 825 ms server-side, and `canplay` fired 1.1 s after it. So a
# tail whose first fragment came back small warms one more, and a tail of large
# fragments (YouTube) stays at exactly one, as measured.
PREWARM_SMALL_SEGMENT_BYTES = 1_500_000
PREWARM_SMALL_EXTRA_COUNT = 1
# How many of those tail fragments are fetched at once. Independent GETs, so the
# only thing serialising them is this number: the player joins whichever fetch
# owns its first fragment (hls.py:750), and a queue there is paid by the click.
PREWARM_PARALLELISM = 5
# The live popup opens at startLevel 0 (the LOWEST rung) and positions its first
# fragment `liveSyncDurationCount` (3) segments behind the live edge — so the
# segments a live click blocks on are the tail of the window, never its head.
# Kept beside PREWARM_SEGMENT_COUNT because the two are read together by
# _live_prewarm_targets; LivePlayerPopup.tsx is the other half of this contract.
LIVE_PREWARM_SYNC_COUNT = 3
WINDOW_HLS_SEGMENT_SEC = (
    4.0  # HLS segment target duration — short for fast first segment·
)
WINDOW_HLS_MUX_TIMEOUT_SEC = 300.0  # 5 min — generous for long remux
WINDOW_HLS_MUX_CHUNK_SEC = 20.0  # seek remux byte-window cap (VODs under 30 min)
WINDOW_HLS_MUX_CHUNK_LONG_SEC = 40.0  # seek remux for long VODs — fewer remuxes
WINDOW_HLS_LONG_VOD_MIN_SEC = 1800.0  # 30 min — use long seek window above this
WINDOW_HLS_INITIAL_CHUNK_SEC = 2.0  # first-play chunk — smaller = faster seg0
WINDOW_HLS_SHORT_VOD_MAX_SEC = 60.0  # mux entire crop on first play when trim ≤ this
WINDOW_HLS_CACHE_MB = 500  # total disk budget for window-HLS segment cache
WINDOW_HLS_MARKER = (
    "youtube-window-hls:"  # resource_map marker for window HLS resources
)
YOUTUBE_WINDOW_HLS_MARKER = WINDOW_HLS_MARKER
WINDOW_HLS_PLAYLIST_RESOURCE = "window-playlist"
WINDOW_HLS_SEGMENT_RESOURCE_PREFIX = "window-seg-"
# --- second tier (the "engaged" quality) -------------------------------------
# Owner requirement: the preview opens at the small tier (fast, 480p) and must
# reach 1080p the moment the user enlarges it or goes fullscreen, WITHOUT a
# stall. A single-tier session is why that used to re-mux and freeze: the only
# way to change quality was to throw the muxed window away.
#
# The HD tier is a SECOND mux of the SAME window bounds (`window_hls_mux_start/
# end`), so every segment boundary is identical and hls.js can switch level
# mid-playback without a discontinuity. It lives in its own directory because
# segment numbering is shared by construction: seg_000 of the HD tier covers
# exactly the same [start, start+SEG] interval as seg_000 of the small tier.
WINDOW_HLS_HD_PLAYLIST_RESOURCE = "window-playlist-hd"
WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX = "window-hd-seg-"
WINDOW_HLS_HD_TARGET_HEIGHT = 1080  # ceiling for the engaged tier
WINDOW_HLS_INIT_RESOURCE = "window-init"  # fMP4 init segment (init.mp4)
USE_FMP4 = os.getenv("VODRIP_PREVIEW_FMP4", "1") == "1"
# REPLAY (DVR) — the live popup plays the channel's in-progress VOD via an
# ENDLIST snapshot of the archive media playlist. Same resource pattern as
# window-playlist: a marker URL in resource_map + a dedicated open_*_proxy.
REPLAY_HLS_MARKER = "replay-hls:"  # resource_map marker for replay resources
REPLAY_PLAYLIST_RESOURCE = "replay-playlist"  # archive snapshot media playlist
from services.preview._state import (
    _ACTIVE_YOUTUBE_PREVIEW_KEY,
    _CHANNEL_WARM_SLOTS,
    _CREATE_INFLIGHT,
    _CREATE_INFLIGHT_LOCK,
    _full_warm_queued,
    _PREFLIGHT_MUX_INFLIGHT,
    _RESOLVED_STREAM_CACHE,
    _SESSION_SNAPSHOT,
    mark_warmed,
    _YOUTUBE_WARM_CACHE,
    _YOUTUBE_WARM_COOLDOWN_UNTIL,
    _YOUTUBE_WARM_INFLIGHT,
    _YOUTUBE_WARM_LOCK,
    _validate_proxy_url,
)
from services.preview.warm import (
    _ANON_PROBE_EXECUTOR,
    _ANON_PROBE_HEAD_START_SEC,
    _await_youtube_warm_catchup,
    _FULL_WARM_BACKOFF_SEC,
    _get_resolved_stream_cached,
    _get_resolved_stream_cached_any_height,
    _get_session_snapshot,
    _get_session_snapshot_closest,
    _invalidate_youtube_resolve_caches,
    _put_resolved_stream_cache,
    _resolve_and_cache_youtube_snapshot,
    _try_adopt_preflight_mux,
    _warm_bot_gate_pause_until,
    _youtube_warm_inflight_key,
    await_youtube_warm_if_pending,
    youtube_warm_is_pending,
)
MAX_SEGMENT_BYTES = 100 * 1024 * 1024
SESSION_CACHE_MAX_BYTES = 100 * 1024 * 1024
_UPSTREAM_CHUNK_BYTES = 64 * 1024
_UPSTREAM_CONNECT_TIMEOUT_SEC = 15

from services.preview._state import preview_root

def _full_mux_cache_dir() -> Path:
    return preview_root() / "full_mux_cache"

# Gap 1: bounded follower wait for a concurrent cold create on the same video.
# Kept under the router hard timeout so a follower never 504s. That invariant is
# load-bearing and was broken once: the router cap was cut to 4s (then 8s) to
# stop a 26s dead UI, which silently turned every FOLLOWER into a 504 as well,
# even though a follower is only waiting for work somebody else is already
# doing. routers/preview.py now grants a follower its own longer budget
# (_PREVIEW_CREATE_FOLLOW_TIMEOUT_SEC) and keeps the short cap for the leader.
_CREATE_FOLLOW_WAIT_SEC = 35.0


def youtube_create_inflight(url: str) -> bool:
    """Is another create_session already resolving this very video?

    The router asks this BEFORE it starts one, to decide which budget applies:
    a leader does the work, so it gets the short fail-fast cap; a follower only
    waits for the leader's snapshot, so it gets the longer wait. Without the
    distinction, the retry the client sends 1.2s after a 504 is capped by the
    same short budget even though the answer is already being computed.
    """
    try:
        from services.youtube_innertube import extract_video_id

        vid = extract_video_id(url or "")
    except Exception:  # noqa: BLE001 - a non-YouTube URL has no inflight leader
        return False
    if not vid:
        return False
    with _CREATE_INFLIGHT_LOCK:
        return vid in _CREATE_INFLIGHT

FULL_MUX_CACHE_TTL_SEC = 86400 * 7  # 7 days
def _prog_head_dir() -> Path:
    return preview_root() / "prog_head"
# A 2 MiB head is ~20-35 s of 360p: enough for instant start + early playback.
# It is NOT enough to answer `loadedmetadata`, which is the number the person
# actually feels - see _PROG_HEAD_MAX_FILE_BYTES.
_PROG_HEAD_BYTES = 2 * 1024 * 1024
# Ceiling while chasing a leading `moov`. Measured 2026-10-21 on a 7.5 h YouTube
# VOD (k3gYX1c0wKI): ftyp 24 B, then `moov` 8,407,304 B ending at 8,407,328 —
# so a browser pointed at the raw stream cannot answer `loadedmetadata` before
# it has pulled 8.4 MB, which is 8.0 s at the 1.9 MB/s this box got through the
# app's own proxy. The fixed 2 MiB head therefore cut off 6.4 MB short of the
# index it exists to deliver, and every progressive preview paid that 8 s.
# The cap stays bounded because a `moov` in a trailer (mdat first) must NOT be
# chased: that would download the whole VOD to reach the index. In that case the
# box walk below decides immediately and the 2 MiB playback head is kept.
_PROG_HEAD_MAX_FILE_BYTES = 64 * 1024 * 1024
# Below this the head is useless for instant start; derived so a future
# _PROG_HEAD_BYTES reduction can't silently self-delete every warm.
_PROG_HEAD_MIN_BYTES = _PROG_HEAD_BYTES // 4
_PROG_HEAD_MAX_BYTES = 256 * 1024 * 1024
_PROG_HEAD_TTL_SEC = 86400
_PROG_HEAD_MIN_EVICT_AGE_SEC = 180
# Wall-clock cap for ONE head download. The per-read timeout (10, 30) only
# bounds a single recv — a CDN trickle (0.00B/s crawling, observed on this
# IP) delivers bytes often enough to never trip it and pins one of the 2
# GESTURE_WARM_EXECUTOR workers for 27+ min. The head can now be as large as a
# leading moov (8.4 MB measured) instead of a fixed 2 MiB, and the ceiling is
# 64 MB: at the 1.9 MB/s this box measured through its own proxy that is 34 s,
# with 90 s leaving room for a link ten times slower. Exceeded = the warm gives
# up (worker freed, cache miss) rather than download for minutes.
_PROG_HEAD_STALL_S = 90.0
# How long the head stream waits for a splice opened in parallel with it. The
# head itself is small (8 MB measured) and the open is a HEAD-ish round trip, so
# a splice that has not opened by then is not coming; failing beats hanging a
# response that the player is already buffering.
_PROG_HEAD_SPLICE_JOIN_S = 30.0
# Top-level boxes that may precede a leading `moov` without meaning "the index
# is a trailer". Anything else (mdat in particular) settles the question at once.
_PROG_HEAD_PRELUDE_BOXES = (b"ftyp", b"styp", b"free", b"skip", b"wide")


def _prog_head_target(buf: bytes) -> Tuple[Optional[int], bool]:
    """How many leading bytes a browser needs before it can answer `loadedmetadata`.

    Returns ``(end_of_leading_moov, decided)``:

    * ``(N, True)``  — the leading boxes end with a complete `moov` at byte N.
      Everything before N is what the player must have before first frame.
    * ``(None, True)`` — a box other than the prelude appears first (`mdat`), so
      the index is a trailer. Chasing it would mean downloading the whole VOD,
      so the caller stops at the small playback head instead.
    * ``(None, False)`` — the prefix is still inside a box; read more.

    Pure on purpose: the warm loop below makes a network decision from it, and a
    wrong answer here either truncates the index it exists to deliver (the bug
    measured on 2026-10-21) or downloads gigabytes to reach a trailer.
    """
    off = 0
    while True:
        if off + 8 > len(buf):
            return None, False
        size = int.from_bytes(buf[off : off + 4], "big")
        box = buf[off + 4 : off + 8]
        header = 8
        if size == 1:
            if off + 16 > len(buf):
                return None, False
            size = int.from_bytes(buf[off + 8 : off + 16], "big")
            header = 16
        elif size == 0:
            # "box runs to EOF" - no usable index to bound the head with.
            return None, True
        if size < header:
            return None, True
        end = off + size
        if box == b"moov":
            if end > len(buf):
                return None, False
            return end, True
        if box not in _PROG_HEAD_PRELUDE_BOXES:
            return None, True
        if end > len(buf):
            return None, False
        off = end


def _prog_head_paths(video_id: str, height: int) -> Tuple[Path, Path]:
    base = _prog_head_dir() / f"{video_id}_{height}"
    return base.with_suffix(".bin"), base.with_suffix(".json")
def _prog_head_index_complete(video_id: str, height: int) -> bool:
    """True when the cached head carries the verdict on where the index ends.

    A head written before the box walk existed has no ``index_end`` key: it was
    truncated at a fixed 2 MiB and cannot be told apart from a complete one by
    size alone. Those heads are re-warmed instead of trusted, which is how the
    already-cached (and already-truncated) set upgrades itself instead of asking
    every click to wait for the TTL to expire.
    """
    _bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return "index_end" in meta


def _prog_head_lookup(video_id: str, height: int) -> Optional[Tuple[Path, int]]:
    bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        if time.time() - bin_path.stat().st_mtime > _PROG_HEAD_TTL_SEC:
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        total = int(meta.get("total") or 0)
        if total <= 0 or bin_path.stat().st_size < _PROG_HEAD_MIN_BYTES:
            return None
        return bin_path, total
    except Exception:
        return None
def _prog_head_enforce_budget() -> None:
    try:
        cutoff = time.time() - _PROG_HEAD_MIN_EVICT_AGE_SEC
        files = [
            p
            for p in _prog_head_dir().glob("*.bin")
            if p.is_file() and p.stat().st_mtime <= cutoff
        ]
        if not files:
            return
        total = sum(p.stat().st_size for p in files)
        if total <= _PROG_HEAD_MAX_BYTES:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= _PROG_HEAD_MAX_BYTES:
                break
            size = p.stat().st_size
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
            total -= size
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
def kickoff_youtube_prog_head_warm(
    url: str,
    prefer_height: int = 360,
) -> None:
    """Background: download the head (ftyp+moov+opening media) of the muxed
    progressive tier so the browser's canplay path reads from disk."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id((url or "").strip())
    if not vid:
        return
    if _prog_head_lookup(vid, prefer_height) and _prog_head_index_complete(
        vid, prefer_height
    ):
        return
    key = f"proghead:{vid}:{prefer_height}"
    with _YOUTUBE_WARM_LOCK:
        if key in _YOUTUBE_WARM_INFLIGHT:
            return
        done = threading.Event()
        _YOUTUBE_WARM_INFLIGHT[key] = done

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE
        if time.monotonic() < _warm_bot_gate_pause_until:
            return
        try:
            with WARM_WORK_SEMAPHORE:
                _youtube_prog_head_warm(url, vid, prefer_height=prefer_height)
        finally:
            with _YOUTUBE_WARM_LOCK:
                ev = _YOUTUBE_WARM_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)
def _youtube_prog_head_warm(
    url: str, vid: str, prefer_height: int
) -> bool:
    try:
        _raw, headers, _platform, variant_formats, kind, yt_info = resolve_stream_info(
            url, prefer_height=prefer_height
        )
    except Exception as exc:
        from services.ytdlp_hls import _youtube_soft_neg_error

        if _youtube_soft_neg_error(exc):
            global _warm_bot_gate_pause_until
            if time.monotonic() >= _warm_bot_gate_pause_until:
                _warm_bot_gate_pause_until = time.monotonic() + _FULL_WARM_BACKOFF_SEC
                logger.warning(f"YouTube bot-gate detected; warm paused {int(_FULL_WARM_BACKOFF_SEC // 3600)}h")
        logger.debug("prog head warm resolve failed %s: %s", vid, exc)
        return False
    from services.youtube_innertube import _dedupe_youtube_formats

    merged = _dedupe_youtube_formats((yt_info or {}).get("formats") or [])
    muxed = _deduped_progressive_variants({"formats": merged})
    if not muxed:
        logger.info(
            "prog head warm: %s no muxed tier (info=%s merged=%d)",
            vid, "yes" if yt_info else "no", len(merged),
        )
        return False
    prog_url = _pick_variant_by_height(
        [(int(f.get("height") or 0), f.get("url") or "") for f in muxed],
        prefer_height,
    )
    if not prog_url:
        logger.info("prog head warm: %s no prog url at h=%d", vid, prefer_height)
        return False
    # Key the cache by the PICKED tier's real height, not the requested one:
    # _try_prog_head_proxy looks up by session_active_height (the tier actually
    # being played). Keying by request (360) while the only muxed tier is 640
    # made every click miss the warm cache and re-fetch the moov upstream (~3s).
    picked_height = next(
        (int(f.get("height") or 0) for f in muxed if (f.get("url") or "") == prog_url),
        prefer_height,
    )
    mux_hdrs = _merge_youtube_session_cookies(headers or {}, url)
    bin_path, meta_path = _prog_head_paths(vid, picked_height or prefer_height)
    tmp = bin_path.with_suffix(".part")
    try:
        from curl_cffi import requests as cffi_requests

        _prog_head_dir().mkdir(parents=True, exist_ok=True)
        # Open-ended range: how much of it we keep is decided by the box walk
        # below, not by a fixed byte count (see _PROG_HEAD_MAX_FILE_BYTES).
        resp = cffi_requests.get(
            prog_url,
            headers={**mux_hdrs, "Range": "bytes=0-"},
            impersonate="chrome",
            stream=True,
            timeout=(10, 30),
        )
        try:
            if resp.status_code not in (200, 206):
                logger.info("prog head warm: %s upstream HTTP %s", vid, resp.status_code)
                return False
            total = _total_from_content_range(resp.headers.get("Content-Range", "")) or 0
            written = 0
            # Bytes kept for the box walk. Bounded by the moov end (or by
            # _PROG_HEAD_BYTES once the walk says the index is a trailer), never
            # by the whole response: iter_content is drained only as far as the
            # decision needs.
            head = bytearray()
            target: Optional[int] = None
            decided = False
            stall_deadline = time.monotonic() + _PROG_HEAD_STALL_S
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=262144):
                    if not chunk:
                        break
                    if time.monotonic() > stall_deadline:
                        logger.info(
                            "prog head warm: %s stalled >%.0fs at %d bytes, aborting",
                            vid, _PROG_HEAD_STALL_S, written,
                        )
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    if not decided:
                        head.extend(chunk)
                        target, decided = _prog_head_target(bytes(head))
                        if decided and target is None:
                            # Index is a trailer: keep the playback head only.
                            head = bytearray()
                    if decided:
                        need = target if target is not None else _PROG_HEAD_BYTES
                        if written >= need:
                            break
                    elif written >= _PROG_HEAD_MAX_FILE_BYTES:
                        logger.info(
                            "prog head warm: %s no leading moov in %d bytes — "
                            "keeping the playback head",
                            vid, written,
                        )
                        break
        finally:
            try:
                resp.close()
            except OSError:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if written < _PROG_HEAD_MIN_BYTES or not total:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, bin_path)
        meta = {"total": total, "ts": time.time()}
        if decided:
            # The verdict, not just the bytes: `index_end` is the byte after the
            # leading moov (or 0 when the index is a trailer, so the head is the
            # playback head by design). Its ABSENCE means the walk did not
            # finish, and _prog_head_index_complete() re-warms those.
            meta["index_end"] = int(target or 0)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        _prog_head_enforce_budget()
        logger.info(
            "prog head warm: %s h=%d bytes=%d%s",
            vid,
            picked_height or prefer_height,
            written,
            f" (leading moov ends at {target})" if target else " (playback head only)",
        )
        return True
    except Exception as exc:
        logger.info("prog head warm failed %s: %s", vid, exc)
        tmp.unlink(missing_ok=True)
        return False
def _prog_head_range(
    range_header: Optional[str], head_len: int, total: int
) -> Optional[Tuple[int, int]]:
    """Resolve (start, end) for a head-spliced response, or None when the
    request lies entirely beyond the cached head (plain upstream path)."""
    start = 0
    end = total - 1
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if not m:
            return None
        start = int(m.group(1))
        if m.group(2):
            end = min(end, int(m.group(2)))
    if start >= head_len or end < start:
        return None
    return start, end
assert _prog_head_range(None, 100, 1000) == (0, 999)
assert _prog_head_range("bytes=0-", 100, 1000) == (0, 999)
assert _prog_head_range("bytes=50-149", 100, 1000) == (50, 149)
assert _prog_head_range("bytes=50-5000", 100, 1000) == (50, 999)  # clamp to EOF
assert _prog_head_range("bytes=100-", 100, 1000) is None  # beyond head → upstream
assert _prog_head_range("bytes=500-100", 100, 1000) is None  # empty range
assert _prog_head_range("nonsense", 100, 1000) is None
def _try_prog_head_proxy(
    session: PreviewSession,
    range_header: Optional[str],
) -> Optional[Tuple[Callable[[], object], str, dict, int, Callable[[], None]]]:
    """Serve the request's cached-head portion from disk, splicing the upstream
    for anything beyond. Returns None when no usable head cache exists."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return None
    height = session_active_height(session) or int(session.prefer_height or 360)
    found = _prog_head_lookup(vid, height)
    if not found:
        return None
    bin_path, total = found
    head_len = bin_path.stat().st_size
    bounds = _prog_head_range(range_header, head_len, total)
    if bounds is None:
        return None  # beyond the cached head — plain upstream path
    start, end = bounds

    def _generate():
        head_end = min(end, head_len - 1)
        remaining = head_end - start + 1
        # Measured 2026-10-21 (VOD k3gYX1c0wKI, 8.02 MB leading moov): the cached
        # head left the disk at 8.0 MB/s, and the FIRST byte past it cost 3.2 s —
        # a fresh mid-file range against googlevideo. The player had been reading
        # ahead, so that open landed inside the buffering window as a freeze
        # right after the cached head. Opening it WHILE the head is streaming
        # costs nothing on the first byte (a thread, not a wait) and removes the
        # stall from the splice point.
        splice_from = head_len if end >= head_len else None
        holder: dict = {}
        opener = None
        cancelled = threading.Event()
        if splice_from is not None:
            def _open_splice() -> None:
                try:
                    resp = _open_upstream_stream(
                        session,
                        session.entry_url,
                        f"bytes={splice_from}-{'' if end == total - 1 else end}",
                    )
                    if cancelled.is_set():
                        try:
                            resp.close()
                        except OSError:
                            logger.debug("session: swallowed in a best-effort path", exc_info=True)
                        return
                    holder["resp"] = resp
                except Exception as exc:  # noqa: BLE001 — surfaced at the splice
                    holder["error"] = exc

            opener = threading.Thread(
                target=_open_splice, name="prog-head-splice", daemon=True
            )
            opener.start()
        resp = None
        try:
            with open(bin_path, "rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(262144, remaining))
                    if not chunk:
                        break
                    yield chunk
                    remaining -= len(chunk)
            if splice_from is None:
                return
            from services.preview.hls import (
                _UPSTREAM_SEGMENT_DEADLINE_SEC,
                _iter_upstream_bounded,
            )

            opener.join(timeout=_PROG_HEAD_SPLICE_JOIN_S)
            resp = holder.get("resp")
            if resp is None:
                err = holder.get("error")
                if err is not None:
                    raise err
                raise RuntimeError("preview upstream splice did not open in time")
            # Wall-clock watchdog — same stall bound as segment fetches — AND a
            # BYTE BUDGET. The splice opens an upstream range and forwards what
            # comes back; when the upstream honours the range loosely (or answers
            # 200 with the whole body) the response carried MORE bytes than the
            # Content-Length we declared, and uvicorn raised
            # `RuntimeError: Response content longer than Content-Length`
            # mid-stream - the player then saw a truncated/garbled body (measured
            # 2026-10-31 in the dev stack's own traceback). The declared length is
            # the contract, so the generator enforces it.
            budget = max(0, end - start + 1) - (head_end - start + 1)
            for chunk in _iter_upstream_bounded(
                resp, _UPSTREAM_SEGMENT_DEADLINE_SEC, session.entry_url[:80]
            ):
                if not chunk:
                    continue
                if len(chunk) > budget:
                    chunk = chunk[:budget]
                if chunk:
                    yield chunk
                budget -= len(chunk)
                if budget <= 0:
                    break
        finally:
            if opener is not None:
                cancelled.set()
            if resp is not None:
                try:
                    resp.close()
                except OSError:
                    logger.debug("session: swallowed in a best-effort path", exc_info=True)

    status = 206 if (range_header or start or end < total - 1) else 200
    hdrs = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(end - start + 1),
    }
    if not range_header and start == 0 and end == total - 1:
        status = 200
        hdrs.pop("Content-Range", None)
    return _generate, "video/mp4", hdrs, status, lambda: None
# Import-time self-check: a missing prog-head must read as a miss. The root
# resolver now touches settings/deps (unreachable mid-import) — pin the root
# to the temp dir for the check only.
_orig_preview_root = preview_root
preview_root = lambda: Path(os.environ.get("TEMP") or "/tmp")  # type: ignore[assignment]
try:
    assert _prog_head_lookup("__none__", 360) is None
finally:
    preview_root = _orig_preview_root
from services.http_fingerprint import BROWSER_USER_AGENT, twitch_http_headers

_DEFAULT_UA = BROWSER_USER_AGENT
_DEFAULT_TWITCH_HEADERS: dict = twitch_http_headers()
_ALLOWED_HOST_SUFFIXES = (
    "kick.com",
    "clips.kick.com",
    "live-video.net",  # covers playback.live-video.net + any other Kick CDN subdomain — missing = live preview 403s on every resource
    "twitch.tv",
    "ttvnw.net",
    "jtvnw.net",
    "cloudfront.net",
    "amazonaws.com",
    "akamaized.net",
    "fastly.net",
    "llnwi.net",
    "edgecastcdn.net",
    "googlevideo.com",
    "googleusercontent.com",
    "youtube.com",
    "youtu.be",
    "ytimg.com",
)
_URI_IN_TAG = re.compile(r'URI="([^"]+)"')
# scheme://host[:port] - everything before the first path slash of a URL.
_ORIGIN_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*://[^/]+)")


def _resolve_playlist_uri(uri: str, base: str, playlist_url: str) -> str:
    """``urljoin`` without urllib's parser for the shapes playlists use.

    A Twitch DVR playlist for a 29-hour VOD carries ~32k segment lines, and
    resolving each one with ``urljoin`` + ``urlparse`` cost **4.0 s of pure CPU**
    inside the click that creates the session (profiled 2026-10-20: 32,324
    ``_rewrite_playlist_line`` calls, 2.2 s in ``urlparse`` alone). Almost every
    line is a bare filename, which needs only concatenation; the shapes that
    genuinely need the parser still get it.
    """
    if "://" in uri:
        return uri
    if uri.startswith("//"):
        return playlist_url.split(":", 1)[0] + ":" + uri
    if uri.startswith("/"):
        m = _ORIGIN_RE.match(playlist_url)
        return (m.group(1) + uri) if m else urljoin(base, uri)
    if uri.startswith("?"):
        return urljoin(playlist_url, uri)
    if uri.startswith("./") or "../" in uri:
        return urljoin(base, uri)
    return base + uri

_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
_RESOURCE_ID_RE = re.compile(r"resource\?id=([0-9a-fA-F]{8,32})")
_MAX_SESSIONS = 20
class PreviewManager:
    _max_sessions = LRU_SIZE_HARD_LIMIT

    """Manages preview session lifecycle — create, get, delete, cleanup."""

    # _sessions dict + _lock moved from module-level into a class.
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, "PreviewSession"] = {}
        self._last_cleanup_time = 0.0
        self._cleanup_interval = 60  # seconds
        self._load_persisted_sessions()

    @staticmethod
    def _registry_path() -> Path:
        return preview_root() / "sessions.json"

    def _persist_sessions(self) -> None:
        """Persist restart-safe VOD metadata, never signed CDN credentials."""
        now = time.time()
        with self._lock:
            rows = [
                {
                    "session_id": session.session_id,
                    "vod_url": session.vod_url,
                    "platform": session.platform,
                    "kind": session.kind,
                    "crop_start": session.crop_start,
                    "crop_end": session.crop_end,
                    "prefer_height": session.prefer_height,
                    "last_access": session.last_access,
                }
                for session in self._sessions.values()
                if (
                    not session.closed
                    and not session.is_live
                    and now - session.last_access <= _PERSISTED_SESSION_MAX_AGE_SEC
                )
            ]
        path = self._registry_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps(
                    {"version": _PERSISTED_SESSION_VERSION, "sessions": rows},
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("preview session registry write failed: %s", exc)

    def _load_persisted_sessions(self) -> None:
        path = self._registry_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(payload, dict) or payload.get("version") != _PERSISTED_SESSION_VERSION:
            return
        now = time.time()
        restored: Dict[str, PreviewSession] = {}
        for row in payload.get("sessions") or []:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("session_id") or "")
            url = str(row.get("vod_url") or "")
            try:
                last_access = float(row.get("last_access") or 0)
            except (TypeError, ValueError):
                continue
            if (
                not re.fullmatch(r"[0-9a-f]{16}", sid)
                or not url.lower().startswith(("http://", "https://"))
                or row.get("kind") != "hls"
                or now - last_access > _PERSISTED_SESSION_MAX_AGE_SEC
            ):
                continue
            try:
                prefer_height = max(0, int(row.get("prefer_height") or 0))
                crop_start = max(0.0, float(row.get("crop_start") or 0))
                crop_end = max(0.0, float(row.get("crop_end") or 0))
                last_access = float(row.get("last_access") or now)
            except (TypeError, ValueError):
                continue
            cache_dir = preview_root() / sid
            cache_dir.mkdir(parents=True, exist_ok=True)
            restored[sid] = PreviewSession(
                session_id=sid,
                vod_url=url,
                master_url="",
                entry_url="",
                platform=str(row.get("platform") or "Unknown"),
                cache_dir=cache_dir,
                kind="hls",
                crop_start=crop_start,
                crop_end=crop_end,
                prefer_height=prefer_height,
                last_access=last_access,
                needs_recovery=True,
            )
        with self._lock:
            self._sessions.update(restored)

    def _recover_persisted_session(self, session: "PreviewSession") -> None:
        if not session.needs_recovery:
            return
        with session.recovery_lock:
            if not session.needs_recovery:
                return
            raw_entry, headers, platform, variant_formats, kind, _yt_info = (
                resolve_stream_info(
                    session.vod_url,
                    prefer_height=session.prefer_height or 360,
                )
            )
            if kind != "hls":
                raise RuntimeError("Persisted preview no longer resolves to HLS")
            session.master_url = raw_entry
            session.entry_url = raw_entry
            session.platform = platform
            session.http_headers = dict(headers or {})
            session.allowed_hosts = _hosts_for_url(raw_entry)
            session.variant_entries = [
                (int(fmt.get("height") or 0), fmt.get("url") or "")
                for fmt in (variant_formats or [])
                if int(fmt.get("height") or 0) > 0 and fmt.get("url")
            ]
            for _height, variant_url in session.variant_entries:
                session.allowed_hosts.update(_hosts_for_url(variant_url))
            if session.variant_entries:
                session.entry_url = (
                    _pick_variant_by_height(
                        session.variant_entries,
                        session.prefer_height,
                    )
                    or session.variant_entries[0][1]
                )
            if len(session.variant_entries) >= 2 and platform != "YouTube":
                session.custom_master = _build_synthetic_master_playlist(
                    session, variant_formats
                )
            session.needs_recovery = False
            session.recovery_error = None
            self._persist_sessions()

    def _maybe_cleanup(self) -> None:
        """Run stale session cleanup at most once per interval."""
        now = time.monotonic()
        if now - self._last_cleanup_time >= self._cleanup_interval:
            self._last_cleanup_time = now
            self._cleanup_stale_sessions()

    def _cleanup_stale_sessions(
        self,
    ) -> None:
        now = time.time()
        # closed sessions get a grace window before cache wipe; open
        # sessions follow the normal SESSION_TTL_SEC.
        # The grace is measured from the LAST READ, not from the DELETE: a
        # closed session that is still answering segment requests is a stream
        # in progress, and wiping it here would bypass the protection
        # _finalize_delete enforces (both paths must agree or the protection is
        # only as strong as the quieter one).
        to_wipe: List[str] = []
        stale_open: List[str] = []
        for sid, s in self._sessions.items():
            if s.closed:
                last_read = max(
                    getattr(s, "closed_at", 0.0), float(s.last_access or 0.0)
                )
                if (
                    now - last_read >= _SESSION_READ_PROTECT_SEC
                    or now - getattr(s, "closed_at", 0.0) >= _SESSION_CLOSED_MAX_LINGER_SEC
                ):
                    to_wipe.append(sid)
            elif now - s.last_access > SESSION_TTL_SEC:
                stale_open.append(sid)
        for sid in to_wipe:
            self._finalize_delete(sid)
        for sid in stale_open:
            self._finalize_delete(sid)

    def _finalize_delete(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None and session.closed:
                now = time.time()
                last_read = max(
                    getattr(session, "closed_at", 0.0),
                    float(session.last_access or 0.0),
                )
                idle = now - last_read
                lived = now - getattr(session, "closed_at", 0.0)
                if idle < _SESSION_READ_PROTECT_SEC and lived < _SESSION_CLOSED_MAX_LINGER_SEC:
                    # Still being read: re-arm for the remainder instead of
                    # pulling the session out from under the player.
                    timer = threading.Timer(
                        max(0.05, _SESSION_READ_PROTECT_SEC - idle),
                        self._finalize_delete,
                        args=(session_id,),
                    )
                    timer.daemon = True
                    timer.start()
                    return
            session = self._sessions.pop(session_id, None)
        _PREVIEW_MUX_LOCKS.pop(session_id, None)
        if not session:
            return
        # Kill ONLY this session's ffmpeg children (registered under the
        # session download-context by the mux threads). The process-global
        # kill_child_processes() would tear down every session's active mux.
        from services.ytdlp_ffmpeg import kill_download_ffmpeg_pids

        kill_download_ffmpeg_pids(session_id)
        try:
            import shutil

            if session.cache_dir.is_dir():
                shutil.rmtree(session.cache_dir, ignore_errors=True)
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        self._persist_sessions()

    def _enforce_session_lru_locked(self) -> None:
        """Trim the session table to `_max_sessions`, never evicting a session
        that is still being READ.

        The caller holds `self._lock`. Two tiers, because "never evict a live
        stream" and "never grow without bound" are both hard requirements:

          * down to the soft limit, a victim must have been idle for
            `_SESSION_READ_PROTECT_SEC` — a session answerable right now is a
            stream in progress, and evicting it is indistinguishable from a
            DELETE of live playback;
          * past the hard cap (`_MAX_SESSIONS`) the coldest go regardless:
            that ceiling exists precisely so protection cannot become a leak.
        """
        over = len(self._sessions) - self._max_sessions
        if over <= 0:
            return
        now = time.time()
        victims: List[Tuple[str, PreviewSession]] = sorted(
            (
                (sid, s)
                for sid, s in self._sessions.items()
                if now - float(s.last_access or 0.0) >= _SESSION_READ_PROTECT_SEC
            ),
            key=lambda item: item[1].last_access,
        )[:over]
        hard_over = len(self._sessions) - _MAX_SESSIONS
        if hard_over > len(victims):
            chosen = {sid for sid, _ in victims}
            rest = sorted(
                ((sid, s) for sid, s in self._sessions.items() if sid not in chosen),
                key=lambda item: item[1].last_access,
            )
            victims.extend(rest[: hard_over - len(victims)])
        for popped_sid, popped_session in victims:
            self._sessions.pop(popped_sid, None)
            cache_dir = popped_session.cache_dir
            threading.Thread(
                target=lambda d=cache_dir: shutil.rmtree(d, ignore_errors=True),
                daemon=True,
            ).start()

    def live_sessions_for_keepwarm(self, idle_sec: float) -> list:
        """Live sessions a person is plausibly still watching.

        Used by `hls._live_keepwarm_pass` to re-fetch a live MASTER before its
        60 s TTL lapses. The bound is `last_access`, not the TTL: a session
        whose player has not asked for anything for `idle_sec` is left alone,
        so an abandoned tab costs nothing.
        """
        now = time.time()
        with self._lock:
            return [
                s
                for s in self._sessions.values()
                if getattr(s, "is_live", False)
                and not getattr(s, "closed", False)
                and (now - float(getattr(s, "last_access", 0.0) or 0.0)) <= idle_sec
            ]

    def live_sessions_by_touch(self) -> list:
        """Live sessions a TILE can be clicked from, oldest-touched first.

        MEASURED DEFECT this addresses (2026-10-30): the click path pays a live
        MASTER fetch whenever the cached master lapsed, and `live_sessions_for_keepwarm`
        only refreshes masters for sessions whose player asked for something in the
        last 90 s. A home/Channels tile nobody has clicked yet is exactly the wrong
        side of that filter, so the FIRST click on it went upstream for the master:

            GET /api/preview/hls/<sid>/master.m3u8   click+281 -> click+3108  (2 827 ms)
            (the same route the keeper keeps at ~25 ms on a watched session)

        and that 2.8 s is inside the owner's 3 s budget for the whole preview.

        Sorted oldest-touched first, and NOT capped here: which masters are
        actually stale is the playlist cache's business (`preview.hls`), and the
        caller caps its own refreshes per pass so the 5 s tick cannot become an
        upstream storm. Oldest-touched first is fair between tiles.
        """
        with self._lock:
            rows = [
                s
                for s in self._sessions.values()
                if getattr(s, "is_live", False)
                and not getattr(s, "closed", False)
            ]
        rows.sort(key=lambda s: float(getattr(s, "last_access", 0.0) or 0.0))
        return rows

    def delete_session(self, session_id: str) -> bool:
        self._maybe_cleanup()
        # mark closed + schedule the actual wipe after the grace
        # window so in-flight byte requests from the browser still hit the
        # proxy and don't 404.
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return False
            session.closed = True
            session.closed_at = time.time()
        self._persist_sessions()
        _PREVIEW_MUX_LOCKS.pop(session_id, None)
        # The scoped ffmpeg kill happens in _finalize_delete after the grace
        # window, so in-flight window-HLS segment writes finish first.
        timer = threading.Timer(
            _SESSION_DELETE_GRACE_SEC,
            self._finalize_delete,
            args=(session_id,),
        )
        timer.daemon = True
        timer.start()
        return True

    def get_session(self, session_id: str) -> Optional[PreviewSession]:
        self._maybe_cleanup()
        with self._lock:
            session = self._sessions.get(session_id)
        if session:
            # A CLOSED session is touched too: its wipe is scheduled on IDLE,
            # so every read has to be visible to the reaper — otherwise the
            # player's own segment fetches would not count as "still in use"
            # and the session would be wiped mid-stream.
            if not session.closed and session.needs_recovery:
                self._recover_persisted_session(session)
            session.touch()
        return session

    def peek_session(self, session_id: str) -> Optional["PreviewSession"]:
        """Read a session WITHOUT touching it — no TTL refresh, no recovery.

        Status-style pollers use this to snapshot lifecycle state (idle age,
        TTL countdown) that ``get_session`` would reset as a side effect.
        """
        self._maybe_cleanup()
        with self._lock:
            return self._sessions.get(session_id)

    def _reuse_youtube_snapshot(
        self,
        url: str,
        crop_start: float,
        crop_end: float,
        prefer_height: int,
        snapshot: dict,
        anonymous: bool = False,
    ) -> PreviewSession:
        """rebuild a PreviewSession from the warm's prebuilt snapshot.

        All post-resolve work (variant build, custom-master, audio URL, host
        set, window-HLS bounds, format stash, duration clamp) is done once
        during the warm. The click path just creates the live session object
        and registers it — no extract, no network, no variant-build.

        The session_id and cache_dir come from the snapshot so the window-HLS
        master (which bakes session_id into the resource URL) matches the
        live session. The cache_dir was already created by the warm.
        """
        from services.youtube_innertube import extract_video_id

        session_id = snapshot["session_id"]
        cache_dir = Path(snapshot["cache_dir"])
        cache_dir.mkdir(parents=True, exist_ok=True)

        session = PreviewSession(
            session_id=session_id,
            vod_url=url,
            master_url=snapshot["master_url"],
            entry_url=snapshot["entry_url"],
            platform=snapshot["platform"],
            http_headers=dict(snapshot.get("http_headers") or {}),
            allowed_hosts=set(snapshot.get("allowed_hosts") or set()),
            cache_dir=cache_dir,
            kind=snapshot["kind"],
            crop_start=crop_start,
            crop_end=crop_end,
            preview_audio_url=snapshot.get("preview_audio_url"),
            variant_muxed=dict(snapshot.get("variant_muxed") or {}),
            variant_entries=list(snapshot.get("variant_entries") or []),
            custom_master=snapshot.get("custom_master"),
            preview_audio_fmt=snapshot.get("preview_audio_fmt"),
            vod_duration=float(snapshot.get("vod_duration") or 0.0),
            cached_progressive_path=snapshot.get("cached_progressive_path"),
            mux_status=snapshot.get("mux_status") or "pending",
            prefer_height=prefer_height,
            anonymous=anonymous,
        )
        # A snapshot warmed BEFORE the progressive gate carries kind="hls", and
        # every click on it then pays the window remux (measured 2026-10-31 on
        # the URL card: session_ready 1.19 s, first frame 4.05 s, of which 2.75 s
        # was the mux). The snapshot also carries the MUXED tier, and the tier is
        # still the fastest thing YouTube offers - so the click proves it and
        # promotes, with the same evidence the resolve uses. A refused tier keeps
        # the ladder; nothing is decided on doubt.
        if session.kind != "progressive" and session.variant_muxed:
            muxed_urls = [
                (int(h), u)
                for h, u in session.variant_entries
                if u and session.variant_muxed.get(int(h))
            ]
            if muxed_urls:
                from services.youtube_innertube import anon_answer_serves_bytes

                candidate = _pick_variant_by_height(
                    muxed_urls, prefer_height=prefer_height
                ) or muxed_urls[0][1]
                if candidate and anon_answer_serves_bytes(
                    {"formats": [{"url": candidate, "acodec": "mp4a", "vcodec": "avc1"}]}
                ):
                    session.kind = "progressive"
                    session.entry_url = candidate
                    session.master_url = (
                        f"/api/preview/hls/{session_id}/master.m3u8"
                    )
                    session.dash_window_hls = False
        # dynamic attrs restored from snapshot
        if snapshot.get("dash_window_hls"):
            session.dash_window_hls = True
        if snapshot.get("preview_video_fmt"):
            session.preview_video_fmt = snapshot["preview_video_fmt"]
        # explore_yt_info is a dynamic attribute set by _stash_youtube_preview_formats
        # on the live session; restore it here so post-register code can use it.
        explore_info = snapshot.get("explore_yt_info")
        if explore_info is not None:
            session.explore_yt_info = explore_info
        # Re-clamp crop_end to the VOD's actual duration (snapshot stored the
        # last-known value but the click may have a different crop window).
        if getattr(session, "explore_yt_info", None):
            _clamp_session_crop_to_vod_duration(session, session.explore_yt_info)
        self._cleanup_stale_sessions()
        with self._lock:
            self._sessions[session_id] = session
            session.timing_created_mono = time.monotonic()
            self._enforce_session_lru_locked()
        self._persist_sessions()
        return session

    def create_session(
        self,
        url: str,
        crop_start: float = 0.0,
        crop_end: float = 0.0,
        prefer_height: int = 360,
        origin: str = "user",
    ) -> PreviewSession:
        self._cleanup_stale_sessions()
        # _resolve_and_cache_youtube_snapshot stores at key (vid, int(height or 0)).
        # The batch warm defaults to prefer_height=360 too, so normalizing None/0 here ensures
        # the snapshot lookup key matches the warm's stored key — primary divergence fix.
        prefer_height = prefer_height or 360
        youtube_anonymous = False
        if detect_platform(url) == "YouTube":
            # Anonymity is surfaced to the client (the frontend clamps its own
            # menu); the served tier ladder itself is NOT capped — cookieless
            # DASH formats resolve from this IP, so anonymous sessions expose
            # every adaptive height up to 1080p (muxed via window-HLS).
            youtube_anonymous = _youtube_preview_is_anonymous()
            # Wait briefly for a genuinely in-flight hover/paste warm so
            # create_session reuses the resolved-stream cache (avoids a second
            # ~3s extract). capped low — during a startup/channel warm
            # storm the warm for this URL may be *queued* (not running); waiting
            # 8s for it burns the whole preview SLA. A running warm is still
            # joined via the extract dedup inside cached_extract_info.
            # MEASURED 2026-10-12 on the user's click: the warm for the clicked
            # URL was QUEUED behind the process-wide guarded_youtube_dl lock (the
            # archive scheduler and its chat jobs hold it), so at click time no
            # snapshot existed yet and the click paid a full cold resolve -
            # session_created server_ms=18703, dash_window=True, then 3 failed
            # window-mux attempts. Event.wait returns the instant the warm sets
            # its event, so a longer ceiling costs nothing on a fast warm and
            # buys the join on a queued one. 1.5s measured too short.
            # Short wait, not a bet on the warm.
            #
            # Measured 2026-10-12 (this box, fresh server, live HTTP), with the
            # playability classifier fixed so warms actually produce snapshots:
            #   snapshot ready ......... 0-47 ms      (read just below)
            #   click alone ............ 2,172-2,797 ms
            #   warm alone ............. 1,718-3,938 ms
            #   click + warm together .. 5,625-39,563 ms
            #
            # The warm and the click's own resolve are the SAME computation, so a
            # warm in flight cannot deliver the answer sooner than the click can
            # get it itself - and the two running together contend upstream and
            # make both slower. Every budget tried here (0.5 s, 3.05 s, 5.8 s)
            # only added its own duration to a click that would otherwise have
            # resolved in ~2.5 s, so this is deliberately the shortest wait that
            # still catches a warm finishing in the gap, and the snapshot read on
            # the next line is what catches one that already finished.
            # Short wait. Measured 2026-10-12 (fresh server, live HTTP): a 4.5 s
            # join made EVERY warm-in-flight click fail at 4,531-4,563 ms with
            # "temporarily restricted" - waiting longer walked the click into
            # the bot-gate window instead of out of it. 0.5 s total was the best
            # of the four budgets measured (0.5 / 3.05 / 4.5 / 5.8 s), and the
            # snapshot read below catches a warm that already finished for free.
            await_youtube_warm_if_pending(url, timeout_sec=0.35)
            # the warm prebuilt a full session shell — reuse it to
            # skip the ~5s extract + variant-build + custom-master work.
            from services.youtube_innertube import extract_video_id

            vid = extract_video_id(url or "")
            snap = _get_session_snapshot(vid, prefer_height) if vid else None
            if vid and snap is None:
                # One line that says WHY the 3-second path was missed. Without it
                # the next measurement cannot separate "warm was queued" from
                # "snapshot expired" from "height mismatch" - and those have
                # three different fixes.
                logger.info(
                    "preview snapshot MISS vid=%s h=%s pending_warm=%s — trying closest height / disk tier",
                    vid[:11],
                    prefer_height,
                    youtube_warm_is_pending(url),
                )
            if snap:
                session = self._reuse_youtube_snapshot(
                    url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                )
                logger.info(
                    "preview session reused from snapshot sid=%s vid=%s h=%d",
                    session.session_id[:8], vid[:11], prefer_height,
                )
                return _finalize_youtube_session(session, crop_start)
            # the initial warm wait may have timed out while the
            # extract was still running. Give it a second chance before paying
            # the full ~5s resolve cost — a running warm is ~any-ms from done.
            if vid:
                # Second chance, same law: the tail of the same budget
                # (0.35 + 0.15 = 0.5 s) rather than the old 8.5 s. A 5.8 s join
                # budget was measured at 39,563 ms worst case, because the click
                # then fell through to a resolve that competed with the warm it
                # had just finished waiting for.
                _await_youtube_warm_catchup(url, timeout_sec=0.15)
                snap = _get_session_snapshot(vid, prefer_height)
                if snap is None:
                    # A snapshot built at ANY height serves this click: it carries
                    # the whole variant ladder and prefer_height only chooses the
                    # starting tier. Without this, the client warm (always
                    # PREVIEW_FAST_START_HEIGHT = 360) missed every click that
                    # asked for another height and the FIRST click paid a full
                    # cold resolve - measured 2026-10-11 on SrDoglol: 11 ms reuse
                    # at 360 vs 6,342 ms at 720 for the same warmed video.
                    closest = _get_session_snapshot_closest(vid, prefer_height)
                    if closest is not None:
                        snap_height, snap = closest
                        logger.info(
                            "preview snapshot reused across heights vid=%s want=%d have=%d",
                            vid[:11], prefer_height, snap_height,
                        )
                if snap:
                    session = self._reuse_youtube_snapshot(
                        url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                    )
                    logger.info(
                        "preview session reused from warm catchup sid=%s vid=%s h=%d",
                        session.session_id[:8], vid[:11], prefer_height,
                    )
                    return _finalize_youtube_session(session, crop_start)
            # neither snapshot nor catchup hit — resolve and cache now
            # through the same helper warm uses, so the NEXT click is fast AND
            # the key shape matches what create_session will look up.
            # NOTE: helper returns (vid, height, snapshot_dict) — the reuse path
            # wants the bare dict (passing the tuple 500'd every cold first click).
            # Gap 1: concurrent cold clicks on the same video dedup here — the
            # leader resolves; followers wait bounded and reuse its snapshot
            # instead of stampeding the extract chain (each cold grind up to
            # ~32s). Followers never share the leader's PreviewSession:
            # session_id registration is single-owner.
            resolved = None
            if vid:
                with _CREATE_INFLIGHT_LOCK:
                    ev = _CREATE_INFLIGHT.get(vid)
                    leader = ev is None
                    if leader:
                        ev = threading.Event()
                        _CREATE_INFLIGHT[vid] = ev
                if leader:
                    try:
                        resolved = _resolve_and_cache_youtube_snapshot(
                            url, prefer_height=prefer_height,
                        )
                    finally:
                        with _CREATE_INFLIGHT_LOCK:
                            _CREATE_INFLIGHT.pop(vid, None)
                        ev.set()
                else:
                    ev.wait(_CREATE_FOLLOW_WAIT_SEC)
                    snap = _get_session_snapshot(vid, prefer_height)
                    if snap:
                        resolved = (vid, prefer_height, snap)
                    else:
                        # leader failed/timed out — resolve ourselves; the
                        # 30s neg-cache / 5min fatal-cache / extract dedup
                        # inside cached_extract_info make this return fast.
                        resolved = _resolve_and_cache_youtube_snapshot(
                            url, prefer_height=prefer_height,
                        )
            else:
                resolved = _resolve_and_cache_youtube_snapshot(
                    url, prefer_height=prefer_height,
                )
            if resolved:
                snap = resolved[2]
                session = self._reuse_youtube_snapshot(
                    url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                )
                logger.info(
                    "preview session from inline resolve+cache sid=%s vid=%s h=%d",
                    session.session_id[:8], resolved[0][:11], prefer_height,
                )
                return _finalize_youtube_session(session, crop_start)
        # Gap 1: no in-request retry. A soft-negative (bot-gate) failure used
        # to sleep 5-15s and re-grind the whole chain inside the click — the
        # dominant cost behind 45s 504s. The first failure now raises and the
        # router maps it to 503 + Retry-After (youtube_diag); the 30s negative
        # cache (ytdlp_hls._EXTRACT_NEG_TTL_SEC), the frontend's bounded
        # retries (createPreviewSessionWithRetry), and the background warm
        # cover transient gates far cheaper than holding the request open.
        raw_entry, headers, platform, variant_formats, kind, yt_info = (
            resolve_stream_info(
                url,
                prefer_height=prefer_height,
                origin=origin,
            )
        )

        preview_audio_url: Optional[str] = None
        variant_muxed: Dict[int, bool] = {}
        if platform == "YouTube" and yt_info:
            preview_audio_url = _resolve_youtube_preview_audio(yt_info)
        for fmt in variant_formats:
            h = int(fmt.get("height") or 0)
            if h > 0:
                variant_muxed[h] = fmt.get("acodec") not in ("none", None)
        session_id = secrets.token_hex(8)
        cache_dir = preview_root() / session_id
        cache_dir.mkdir(parents=True, exist_ok=True)

        # For progressive sources (Twitch clips) the "master" is a single MP4
        # we'll route through the proxy; the master endpoint then streams the
        # bytes with video/mp4 so the frontend can use a native <video> element.
        proxy_master_url: Optional[str] = None
        if kind == "progressive":
            proxy_master_url = f"/api/preview/hls/{session_id}/master.m3u8"

        session = PreviewSession(
            session_id=session_id,
            vod_url=url,
            master_url=proxy_master_url or raw_entry,
            entry_url=raw_entry,
            platform=platform,
            http_headers=headers,
            allowed_hosts=_hosts_for_url(raw_entry),
            cache_dir=cache_dir,
            kind=kind,
            crop_start=crop_start,
            crop_end=crop_end,
            preview_audio_url=preview_audio_url,
            variant_muxed=variant_muxed,
            prefer_height=prefer_height,
            anonymous=youtube_anonymous,
        )
        _clamp_session_crop_to_vod_duration(session, yt_info)
        if preview_audio_url:
            session.allowed_hosts.update(_hosts_for_url(preview_audio_url))

        if variant_formats:
            session.variant_entries = [
                (int(fmt.get("height") or 0), fmt.get("url") or "")
                for fmt in variant_formats
                if int(fmt.get("height") or 0) > 0 and fmt.get("url")
            ]
            if kind == "hls":
                # YouTube-specific DASH/window-HLS master logic must not be
                # applied to Twitch/Kick HLS — it produces an invalid custom
                # master and the player never reaches canplay.
                if platform == "YouTube":
                    _apply_youtube_custom_master(session, variant_formats, yt_info)
                elif len(session.variant_entries) >= 2:
                    session.custom_master = _build_synthetic_master_playlist(
                        session, variant_formats
                    )
                for _height, upstream in session.variant_entries:
                    session.allowed_hosts.update(_hosts_for_url(upstream))
        if kind == "progressive":
            session.allowed_hosts.update(_hosts_for_url(session.entry_url))
        elif session.custom_master:
            if session.variant_entries:
                session.entry_url = (
                    _pick_variant_by_height(
                        session.variant_entries,
                        prefer_height,
                    )
                    or session.variant_entries[0][1]
                )
            session.allowed_hosts.update(_hosts_for_url(session.entry_url))
        else:
            session.entry_url = _resolve_preview_entry(
                session, raw_entry, prefer_height
            )
            session.allowed_hosts.update(_hosts_for_url(session.entry_url))

        # In-progress Twitch/Kick VODs have no ENDLIST and a growing duration
        # that metadata under-reports — probe the media playlist so the preview
        # rail is alive and hls.js gets live knobs (growing_vod flag).
        _apply_growing_vod_duration(session)

        if platform == "YouTube" and variant_formats:
            _stash_youtube_preview_formats(
                session,
                variant_formats,
                yt_info,
                prefer_height,
                session.entry_url,
            )

        with self._lock:
            self._sessions[session_id] = session
            session.timing_created_mono = time.monotonic()  # dynamic attr
            self._enforce_session_lru_locked()

        self._persist_sessions()
        return _finalize_youtube_session(session, crop_start)

    # live HLS (Kick/Twitch/YouTube live) — bypass InnerTube/yt-dlp.
    # The frontend already has the master.m3u8 + headers (live_capture service),
    # so we just register a session and proxy the playlist like any HLS source.
    # Live has no fixed duration — cap crop_end at 4h so the trim UI has a
    # sensible window (trim downloads the actual slice via ffprobe later).
    def create_live_session(
        self,
        url: str,
        headers: dict,
        platform: str,
        vod_url: Optional[str] = None,
        preview_url: str = "",
        audio_url: str = "",
        preview_height: int = 0,
    ) -> "PreviewSession":
        self._cleanup_stale_sessions()
        from services.preview.hls import proxy_playlist

        # Start the live master keeper on the FIRST live session of this process,
        # not only on the first master served. It used to be started from
        # `proxy_master` alone, which meant a freshly booted app had no keeper
        # until somebody had already clicked: every live tile sat in the cache
        # with no master, and the first click after every restart paid the full
        # upstream fetch (measured 2026-10-30: 2 827 ms on the master route).
        # `_start_live_keepwarm` is idempotent and starts nothing when it is
        # already running, so calling it per create costs one set-check.
        try:
            from services.preview.hls import _start_live_keepwarm

            _start_live_keepwarm()
        except Exception:  # noqa: BLE001 - a keeper must never fail a create
            logger.debug("session: swallowed in a best-effort path", exc_info=True)

        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("Live preview requires an http(s) HLS URL")

        def _ensure_preview_master(target: "PreviewSession") -> None:
            """Every live session this create returns plays the SMALL rendition.

            Applied on the fresh path AND on both dedupe hits: a session opened
            before this ceiling existed (or opened through an older pre-warm)
            would otherwise keep serving the DVR manifest, and the dedupe hit is
            the hot path once the strip has warmed the tiles.
            """
            if not preview_url or target.custom_master:
                return
            if preview_url == url:
                return
            try:
                _apply_live_preview_master(
                    target, preview_url, audio_url or None, preview_height
                )
            except Exception as exc:  # noqa: BLE001 - a ceiling must never fail a create
                logger.debug("live preview master failed: %s", exc)
        # Dedupe: an ACTIVE live session for the same platform+master URL is
        # reused — duplicate popups / rapid re-clicks must not spawn parallel
        # backend sessions (each pins a LIVE_EXECUTOR worker and a 30min-TTL
        # session). Closed or TTL-expired sessions still create fresh.
        # the scan isn't atomic against a concurrent create for the
        # same URL; the frontend popup dedup (App.openLivePreview) makes that
        # a non-issue — a session-id-keyed pending map would close it if it
        # ever shows up in metrics.
        now = time.time()
        platform_key = (platform or "").strip().lower()
        # PURE INSERTION (2026-10-28): stable-key dedupe, BEFORE the exact-URL
        # scan below. The scan below is left completely untouched; this only
        # catches the case it structurally cannot catch - a re-resolved live
        # URL for the SAME stream, whose query was re-signed. Measured cause of
        # the last 3 s tail: session 066050d9 created twice, then a brand new
        # dddcde17 one second later, so one click paid create+master twice.
        # Fail-closed: `_live_dedupe_key` keeps every parameter it does not
        # recognise, so an unrecognised volatile parameter yields a MISS (today's
        # behaviour) and never folds two different streams into one session.
        _stable_key = _live_dedupe_key(url)
        if _stable_key:
            with self._lock:
                for _sid, existing in self._sessions.items():
                    if (
                        existing.is_live
                        and not existing.closed
                        and (existing.platform or "").strip().lower() == platform_key
                        and _live_dedupe_key(existing.master_url) == _stable_key
                        and now - existing.last_access <= SESSION_TTL_SEC
                    ):
                        existing.touch()
                        # THE FRESH URL WINS (review 2026-10-30). This branch
                        # exists BECAUSE the two URLs differ — they are the same
                        # stream signed a second time — so keeping the old
                        # `master_url` hands the player (and the keeper) a URL
                        # whose signature may already be expired, which is the
                        # exact failure this dedupe was meant to prevent.
                        if existing.master_url != url:
                            # Already under `self._lock` (a plain Lock, NOT
                            # reentrant): assign in place, never re-acquire.
                            existing.master_url = url
                            existing.entry_url = url
                            # The cached master is keyed by URL, so a new URL is a
                            # cold entry: warm it now instead of making the click
                            # pay the fetch.
                            threading.Thread(
                                target=_prewarm_live_edge,
                                args=(existing.session_id,),
                                daemon=True,
                                name=f"live-edge-{existing.session_id[:8]}",
                            ).start()
                        logger.info(
                            "live dedupe STABLE KEY hit id=%s platform=%s key=%s"
                            " (the exact-URL scan missed; re-resolve collision)",
                            existing.session_id,
                            platform_key,
                            _stable_key,
                        )
                        _ensure_preview_master(existing)
                        return existing
            logger.info(
                "live dedupe stable key=%s no-hit platform=%s (creating)",
                _stable_key,
                platform_key,
            )
        with self._lock:
            for _sid, existing in self._sessions.items():
                if (
                    existing.is_live
                    and not existing.closed
                    and (existing.platform or "").strip().lower() == platform_key
                    and existing.master_url == url
                    and now - existing.last_access <= SESSION_TTL_SEC
                ):
                    existing.touch()
                    # WARM OPEN. The session outlives the popup (SESSION_TTL_SEC
                    # with dedupe on platform+master), so its playlists are
                    # already cached — but the live edge moved, and the first
                    # fragment of the new open is a URL nobody fetched yet.
                    # Re-warm the tail in the background. Throttled by
                    # live_prewarm_at so a hover storm (one pre-warm POST per
                    # hover) cannot start a warm thread per hover.
                    if now - getattr(existing, "live_prewarm_at", 0.0) > 1.0:
                        existing.live_prewarm_at = now
                        threading.Thread(
                            target=_prewarm_live_edge,
                            args=(existing.session_id,),
                            daemon=True,
                            name=f"live-edge-{existing.session_id[:8]}",
                        ).start()
                    _ensure_preview_master(existing)
                    return existing
        session_id = secrets.token_hex(8)
        cache_dir = preview_root() / session_id
        cache_dir.mkdir(parents=True, exist_ok=True)
        session = PreviewSession(
            session_id=session_id,
            vod_url=url,
            master_url=url,
            entry_url=url,
            platform=platform or "Unknown",
            http_headers=dict(headers or {}),
            allowed_hosts=_hosts_for_url(url),
            cache_dir=cache_dir,
            kind="hls",
            crop_start=0.0,
            crop_end=4 * 3600.0,
            vod_duration=4 * 3600.0,
            is_live=True,
            playlist_ttl_sec=LIVE_MEDIA_PLAYLIST_TTL_SEC,
            # Quality policy: YouTube live previews follow the same anonymous
            # 360p-only rule as VODs (surfaced to the frontend via the
            # response so the live popup can clamp its quality menu).
            anonymous=(platform or "").lower() == "youtube" and _youtube_preview_is_anonymous(),
        )
        _ensure_preview_master(session)
        with self._lock:
            self._sessions[session_id] = session
            session.timing_created_mono = time.monotonic()  # dynamic attr
            self._enforce_session_lru_locked()
        # warm the master playlist through the proxy so the first
        # browser <video src> request gets an instant 200 instead of cold fetch.
        # The master fetch (proxy_playlist) and the media-entry resolution
        # (_resolve_preview_entry) are INDEPENDENT CDN fetches of the same
        # upstream — run them concurrently so the POST's serial fetch chain
        # (master -> entry -> LL probe) collapses to max() instead of sum().
        def _resolve_and_warm_master(pool, upstream_url: str) -> str:
            mf = pool.submit(proxy_playlist, session_id, upstream_url)
            try:
                return _resolve_preview_entry(session, upstream_url)
            finally:
                # CEILING, not a wall clock. This used to be a bare
                # `mf.result()`: an unbounded wait inside a `finally`, on a
                # pool task that is an upstream CDN fetch. The fetch is still
                # allowed to finish and fill the playlist cache - we only stop
                # waiting on it, and the silence is named with its stage.
                _bounded_future(
                    mf, "proxy_playlist", _PREVIEW_RESOLVE_FIRST_OUTPUT_SEC, session
                )

        # Prewarm off the POST critical path - return session_id immediately so
        # the popup can attach hls.js while the master/variant resolve runs.
        def _bg_prewarm_live() -> None:
            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="live-create")
            started = time.monotonic()
            try:
                try:
                    entry = _resolve_and_warm_master(
                        pool, (session.entry_url if session.custom_master else url) or url
                    )
                    # The resolve is the part of the prewarm no other timing
                    # event covers: `live edge prewarm ... wall=` measures only
                    # the segment loop AFTER it. Measured 2026-10-27 14:03 on a
                    # slow Kick click (live#1 4509 ms): create at 03:01.248, the
                    # segment loop's first fetch at 03:03.38 — 2.1 s of resolve
                    # that produced no line anywhere. Now it does.
                    logger.info(
                        "live prewarm resolve session=%s resolve_ms=%.0f",
                        session_id,
                        (time.monotonic() - started) * 1000.0,
                    )
                finally:
                    # `with ThreadPoolExecutor(...)` calls shutdown(wait=True)
                    # on exit, which would re-introduce exactly the unbounded
                    # wait the ceiling just bounded.
                    pool.shutdown(wait=False)
                session.entry_url = entry
                session.allowed_hosts.update(_hosts_for_url(entry))
                # The master is now cached; the two fetches the player blocks on
                # next are the LOWEST rung's media playlist and its tail
                # segments. Warm them here, in the same background thread, so
                # they overlap the hover/click gap instead of the first frame.
                session.live_prewarm_at = time.time()
                _prewarm_live_edge(session_id)
            except Exception as exc:
                # Never raise from the prewarm thread (the POST already
                # returned), but RECORD the reason: a dead/403 master means
                # the user stares at a spinner while /status reports
                # all-green. Surfaced verbatim by preview_session_mux_status
                # → live_upstream_error.
                session.live_upstream_error = str(exc)[:240]
                logger.info("live session %s media resolve failed: %s", session_id[:8], exc)

        threading.Thread(
            target=_bg_prewarm_live,
            daemon=True,
            name=f"live-prewarm-{session_id[:8]}",
        ).start()
        # DVR archive resolution is deferred to the first replay-playlist
        # request (_ensure_live_archive) — playback start must not wait on the
        # Twitch GQL / Kick API probe (1-2s). The frontend warms the rail by
        # fetching the replay snapshot right after session creation; failures
        # degrade gracefully (rail off), as before.
        session.archive_candidate_url = vod_url
        return session

    def _resolve_live_archive(
        self,
        session: "PreviewSession",
        vod_url: Optional[str],
    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """Resolve the channel's current in-progress VOD to (master, media).

        Primary: the frontend passes the VOD URL it already lists for the
        channel. Fallback: resolve the most recent VOD per platform (Twitch
        GQL lastBroadcast via channel videos, Kick channel videos API).
        """
        platform = (session.platform or "").lower()
        master: Optional[str] = None
        if platform == "twitch":
            if vod_url:
                from services.twitch_gql_service import (
                    get_channel_stream_status_sync,
                    get_vod_playback_sync,
                    is_vod_previous_broadcast,
                    twitch_video_created_at,
                )

                # Same previous-broadcast guard as twitch_archive_info: while
                # the channel is live its current VOD is unpublished, so the
                # URL the frontend lists resolves to a PREVIOUS broadcast →
                # refuse replay. Stream offline / status failure → allow.
                login = _twitch_login_from_master(session.master_url)
                status = get_channel_stream_status_sync(login) if login else None
                created = twitch_video_created_at(vod_url) if (status or {}).get("live") else None
                if is_vod_previous_broadcast(created, status):
                    logger.debug(
                        "live session %s: VOD %s predates the live stream — no replay",
                        session.session_id[:8],
                        vod_url,
                    )
                    return None
                master, _hdrs, _variants = get_vod_playback_sync(vod_url)
            else:
                from services.live_capture import twitch_archive_info

                info = twitch_archive_info(_twitch_login_from_master(session.master_url))
                master = (info or {}).get("url")
        elif platform == "kick":
            if vod_url:
                from services.kick_api_service import resolve_kick_stream_api

                # origin='user': this is the on-demand preview the user
                # is watching, so a rate-limit row for it must not be
                # labelled background work a policy lane would throttle.
                info = resolve_kick_stream_api(vod_url, origin="user")
                master = info.m3u8_url
            else:
                from services.live_capture import kick_archive_info

                info = kick_archive_info(_kick_slug_from_master(session.master_url))
                master = (info or {}).get("url")
        elif platform == "youtube":
            # YouTube live has no DVR archive in this app — rail stays disabled.
            return None
        if not master:
            return None
        try:
            media = _resolve_preview_entry(session, master)
        except Exception:
            media = master
        return master, media

    def _ensure_live_archive(self, session: "PreviewSession") -> bool:
        """Lazily resolve the live DVR archive on the first replay request.

        Session creation is deliberately archive-free so playback starts
        fast; the rail resolves on demand when the frontend warms the replay
        snapshot (a request that runs parallel to hls.js attach). Idempotent
        and locked so concurrent warm/seek requests resolve exactly once.
        """
        if session.archive_entry_url:
            return True
        lock = getattr(session, "_archive_lock", None)
        if lock is None:
            lock = threading.Lock()
            session._archive_lock = lock
        with lock:
            if session.archive_entry_url:
                return True
            try:
                archive = self._resolve_live_archive(
                    session,
                    getattr(session, "archive_candidate_url", None),
                )
            except Exception as exc:
                logger.debug(
                    "live session %s lazy archive resolve failed: %s",
                    session.session_id[:8],
                    exc,
                )
                return False
            if not archive:
                return False
            session.archive_url, session.archive_entry_url = archive
            session.allowed_hosts.update(_hosts_for_url(session.archive_url or ""))
            session.allowed_hosts.update(_hosts_for_url(session.archive_entry_url or ""))
            session.resource_map[REPLAY_PLAYLIST_RESOURCE] = f"{REPLAY_HLS_MARKER}playlist"
            return True

@dataclass
class PreviewSession:
    session_id: str
    vod_url: str
    master_url: str
    entry_url: str
    platform: str
    http_headers: Dict[str, str] = field(default_factory=dict)
    allowed_hosts: Set[str] = field(default_factory=set)
    resource_map: Dict[str, str] = field(default_factory=dict)
    rewritten_playlists: Dict[str, Tuple[bytes, float]] = field(default_factory=dict)
    custom_master: Optional[str] = None
    kind: str = "hls"
    # when set, the proxy serves this local MP4 directly instead of
    # the upstream stream. Original session state (variant_entries, audio_url,
    # etc.) is preserved for diagnostics so we don't have to mutate multiple
    # fields to flip a session to progressive.
    cached_progressive_path: Optional[str] = None
    variant_entries: List[Tuple[int, str]] = field(default_factory=list)
    variant_muxed: Dict[int, bool] = field(default_factory=dict)
    preview_audio_url: Optional[str] = None
    preview_audio_fmt: Optional[dict] = None
    crop_start: float = 0.0
    crop_end: float = 0.0
    vod_duration: float = 0.0  # seconds from extract — clamps crop_end
    cache_bytes: int = 0
    last_access: float = field(default_factory=time.time)
    cache_dir: Path = field(default_factory=Path)
    # Live sessions (create_live_session): proxy_playlist uses this TTL for
    # media playlists (0 = module default). Master keeps the longer default.
    is_live: bool = False
    playlist_ttl_sec: float = 0.0
    # True when the VOD media playlist has no #EXT-X-ENDLIST (in-progress
    # broadcast) — hls.js must run it with live knobs, not a dead VOD timeline.
    growing_vod: bool = False
    # DVR archive (REPLAY mode): archive_url is the archive master, the
    # archive_entry_url is the resolved media playlist the snapshot is taken
    # from, archive_duration is its current totalduration (grows over time).
    archive_url: Optional[str] = None
    archive_entry_url: Optional[str] = None
    archive_duration: float = 0.0
    # when True, DELETE has been called but the session is kept in
    # the dict for _SESSION_DELETE_GRACE_SEC so in-flight byte requests from
    # the browser don't 404. Late GETs still hit the proxy, just won't be
    # touched/extended. cleanup_stale_sessions sweeps expired sessions later.
    closed: bool = False
    mux_status: str = "unnecessary"  # unnecessary | pending | ready | error
    mux_error: Optional[str] = None
    prefer_height: int = 0  # last applied preview tier (0 = unset)
    # Quality policy: True when a YouTube session was resolved without user
    # auth (anonymous bootstrap jar only) — previews stay 360p-only.
    anonymous: bool = False
    # Restored VOD sessions resolve fresh signed URLs on their first request.
    needs_recovery: bool = False
    recovery_error: Optional[str] = None
    recovery_lock: threading.Lock = field(
        default_factory=threading.Lock,
        repr=False,
        compare=False,
    )

    # Live sessions only: last background prewarm failure (upstream master/
    # media fetch died). Surfaced verbatim by GET /status as live_upstream_
    # error so a dead/invalid master surfaces at the poll instead of the
    # player spinning forever on a 403/404 upstream. Cleared on rotate.
    live_upstream_error: Optional[str] = None
    # Upstream master text, kept by _resolve_preview_entry so the live edge
    # prewarm can pick a rung WITHOUT a second upstream fetch (see
    # _prewarm_live_edge).
    master_text: Optional[str] = None
    # Monotonic-ish stamp (time.time) of the last live edge prewarm, so a hover
    # storm cannot start one background warm per hover.
    live_prewarm_at: float = 0.0

    # Instant (pending) create: the session is registered before the upstream
    # resolve finishes, so the click answers in milliseconds instead of holding
    # the HTTP response for the whole extract (measured 10-13 s cold through
    # the Vite proxy). `resolving` is the ONE flag every readiness predicate
    # must honour — without it a pending Twitch/Kick shell reads as
    # "playlist ready" (those platforms are ready by default) and the player
    # attaches to an empty playlist. `resolve_error` is the terminal failure
    # the status poll surfaces (fail fast) instead of a 504 on the POST.
    resolving: bool = False
    resolve_error: Optional[str] = None
    # The ORIGINAL exception, so a failure that lands inside the create's
    # inline window can be re-raised through the router's existing error
    # mapping (404 "VOD removed", 503 + Retry-After "temporarily restricted")
    # instead of collapsing into a generic message.
    resolve_exc: Optional[BaseException] = field(
        default=None, repr=False, compare=False
    )

    def touch(self) -> None:
        self.last_access = time.time()

def _vod_duration_from_info(info: Optional[dict]) -> float:
    if not info:
        return 0.0
    raw = info.get("duration")
    if raw is None:
        return 0.0
    try:
        dur = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return dur if dur > 0 else 0.0
_AUDIO_SERVE_TTL_SEC = 180.0
_AUDIO_SERVE_CACHE: Dict[str, Tuple[float, str]] = {}
# The whole auth-extract answer, kept beside the serving audio URL so the HLS
# upgrade below can reuse its ladder instead of extracting the same video twice.
# Each value is a multi-MB extract dict, and the reader only checks the TTL on
# a HIT — so without a prune-on-write this map held one extract per video ever
# previewed for the life of the process (audit 2026-11-01, P1). Read TTL stays
# _AUDIO_SERVE_TTL_SEC; the cap covers a burst of distinct videos inside it.
_FULL_INFO_CACHE: Dict[str, Tuple[float, dict]] = {}
_FULL_INFO_CACHE_MAX = 8
_AUDIO_SERVE_LOCK = threading.Lock()


def _https_url_serves(url: str, timeout: float = 1.5) -> bool:
    """Does this googlevideo URL actually hand back bytes?

    One 1-byte range request. ``False`` only on an OBSERVED non-2xx refusal;
    transport doubt (timeout, DNS, reset) answers ``True`` - the caller uses
    this to OVERRIDE a URL, and acting on doubt would replace a working answer
    with a second extract.
    """
    if not url:
        return False
    try:
        from curl_cffi import requests as _cr

        resp = _cr.get(
            url,
            headers={"Range": "bytes=0-0"},
            impersonate="chrome",
            timeout=timeout,
        )
        return 200 <= int(resp.status_code) < 300
    except Exception:
        return True


def _resolve_youtube_preview_audio(yt_info: Optional[dict]) -> Optional[str]:
    """Attach best HTTPS audio stream for DASH segment mux.

    MEASURED DEFECT (2026-10-31, this box, dQw4w9WgXcQ): the audio URL the FAST
    InnerTube preview answer hands over answers **403** - the same signing
    problem as the muxed progressive tier - while the video-only DASH URLs of
    the same answer serve at 5-7 MB/s. The window-HLS mux then paid the whole
    "stale URL" recovery loop (re-extract, retry, re-extract) before it could
    start: `wait_mux 1831 -> mux_ready 8242 ms`, i.e. most of the owner's
    YouTube card cost was a DEAD URL, not the remux.

    The audio the FULL extract returns (auth tower: visitor data + PO token)
    answers **206 in 110 ms** for the same video. So: prove the cheap answer's
    audio, and only when it is refused fall back to the full extract - which is
    ~2.4 s of background-able work, never the 6.4 s re-extract loop.
    """
    if not yt_info:
        return None
    from services.ytdlp_hls import _resolve_youtube_audio_format

    audio = _resolve_youtube_audio_format(yt_info)
    url = (audio or {}).get("url") or ""
    if not url:
        tagged = yt_info.get("_preview_audio_format") or {}
        audio, url = tagged, tagged.get("url") or ""
    if url and _https_url_serves(url):
        yt_info["_preview_audio_format"] = audio
        return url
    # No audio URL AT ALL is not a refusal: the muxed progressive tier needs no
    # audio, the DASH-without-audio case is re-extracted further down, and a full
    # extract here would be paid for nothing (review finding 3).
    if not url:
        return None

    vid = ""
    try:
        from services.youtube_innertube import extract_video_id

        vid = extract_video_id((yt_info or {}).get("webpage_url") or "") or ""
    except Exception:
        vid = ""
    if vid:
        with _AUDIO_SERVE_LOCK:
            hit = _AUDIO_SERVE_CACHE.get(vid)
        if hit and time.time() - hit[0] < _AUDIO_SERVE_TTL_SEC and _https_url_serves(hit[1]):
            yt_info["_preview_audio_format"] = {"url": hit[1], "acodec": "mp4a"}
            return hit[1]
    try:
        from services.youtube_innertube import innertube_extract_info

        # source="user": this runs INSIDE the click's own resolve. The default
        # ("auto") paces through `wait_until_idle`, which waits for the user to
        # go quiet - i.e. the click would wait on its own activity stamp for up
        # to 10 s (review finding 1). `_reextract_youtube_for_preview` tags its
        # legs the same way.
        full = innertube_extract_info(
            (yt_info or {}).get("webpage_url") or vid,
            preview_fast=False,
            source="user",
        ) or {}
        signed = full.get("_preview_audio_format") or {}
        signed_url = signed.get("url") or ""
    except Exception as exc:
        logger.info("preview audio: full-extract fallback failed: %s", exc)
        signed_url = ""
    if signed_url and _https_url_serves(signed_url):
        yt_info["_preview_audio_format"] = signed
        if vid:
            with _AUDIO_SERVE_LOCK:
                # Prune on write: the TTL is otherwise only consulted on read,
                # so every previewed video would keep its signed URL for the
                # process lifetime (review finding 5).
                now = time.time()
                for _k, (_t, _u) in list(_AUDIO_SERVE_CACHE.items()):
                    if now - _t >= _AUDIO_SERVE_TTL_SEC:
                        _AUDIO_SERVE_CACHE.pop(_k, None)
                _AUDIO_SERVE_CACHE[vid] = (now, signed_url)
            # Finding 2: the auth upgrade downstream needs this answer's HLS
            # ladder. Handing it over avoids a SECOND full extract (and the
            # cache invalidation that came with `_reextract_...`).
            with _AUDIO_SERVE_LOCK:
                for _k, (_t, _v) in list(_FULL_INFO_CACHE.items()):
                    if now - _t >= _AUDIO_SERVE_TTL_SEC:
                        _FULL_INFO_CACHE.pop(_k, None)
                while len(_FULL_INFO_CACHE) >= _FULL_INFO_CACHE_MAX:
                    _FULL_INFO_CACHE.pop(
                        min(_FULL_INFO_CACHE, key=lambda k: _FULL_INFO_CACHE[k][0]),
                        None,
                    )
                _FULL_INFO_CACHE[vid] = (now, full)
        logger.info("preview audio: fast answer refused, full extract serves (vid=%s)", vid)
        return signed_url
    # Nothing proven: hand back what we have and let the mux's own recovery
    # decide. Refusing outright would turn "unproven" into "no preview".
    if url:
        yt_info["_preview_audio_format"] = audio
    return url or None
def _boost_youtube_duration_if_underreported(
    session: PreviewSession,
    info: Optional[dict],
    client_end: float,
    dur: float,
) -> float:
    """Fast InnerTube preview extract can return ~20s for full VODs — re-check lengthSeconds."""
    if session.platform != "YouTube" or dur <= 0:
        return dur
    if client_end < 3600:
        return dur
    from services.youtube_innertube import (
        extract_video_id,
        innertube_video_row_metadata,
    )

    vid = extract_video_id(session.vod_url)
    if not vid:
        return dur
    meta = innertube_video_row_metadata(vid, read_timeout=5.0)
    if not meta:
        return dur
    try:
        fallback = float(meta.get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0
    if fallback > dur:
        if info is not None:
            info["duration"] = int(fallback)
        return fallback
    return dur
def _clamp_session_crop_to_vod_duration(
    session: PreviewSession,
    info: Optional[dict],
) -> None:
    """Never let placeholder crop_end (3600/7200) exceed real VOD length.
    crop_end=0 means "unknown" (frontend couldn't fetch /api/info/video
    in time) — fall back to the extract's duration or a large placeholder so the
    session is usable.
    """
    client_end = float(session.crop_end or 0)
    dur = _vod_duration_from_info(info)
    if client_end <= 0:
        # client sent 0 (placeholder) — use extract dur or a generous
        # fallback. The next mux/playlist pass clamps to real bytes anyway.
        session.crop_end = dur if dur > 0 else 7200.0
        client_end = session.crop_end
        if dur > 0:
            session.vod_duration = dur
        return
    if dur <= 0:
        if 0 < client_end < 3600:
            session.vod_duration = client_end
        return
    # Channel/info often has the true length when fast extract under-reports (e.g. ~19s vs 50s).
    if 0 < client_end < 3600 and client_end > dur:
        session.vod_duration = client_end
        return
    dur = _boost_youtube_duration_if_underreported(session, info, client_end, dur)
    session.vod_duration = dur
    if session.crop_end > dur:
        session.crop_end = dur
    if session.crop_start >= session.crop_end:
        session.crop_start = max(0.0, session.crop_end - 0.5)
def _playlist_cache(session: PreviewSession) -> Dict[str, Tuple[bytes, float]]:
    cache = getattr(session, "rewritten_playlists", None)
    if cache is None:
        cache = {}
        session.rewritten_playlists = cache
    return cache


# A rewritten playlist is a few KB, and even a multi-hour VOD media playlist is
# 0.5-2 MB. The cache used to be unbounded: every distinct playlist URL kept
# its body for the life of the session, and nothing stopped a NON-playlist
# body (an MP4 served from a master URL) from being pinned there too. That is
# an unbounded resident set per session, multiplied by however many sessions
# are live - the shape of a multi-GB RSS.
_MAX_PLAYLIST_CACHE_ENTRIES = 12
_MAX_PLAYLIST_CACHE_BYTES = 6_000_000

# The cache dict is touched from the request thread (a hit touches an entry), from
# background rung-refresh threads (they store) and from the eviction pass inside
# that store. `_playlist_cache_evict` ITERATES the dict while another thread can
# pop+insert into it, which is the documented way to get
# `RuntimeError: dictionary changed size during iteration` — inside a request, i.e.
# a 500 on the click path.
#
# HARDENING, NOT A FIX FOR AN OBSERVED CRASH: an 8-writer x 400-insert hammer
# (tmp/race_playlist_cache.py) did not reproduce it in three runs, because the
# eviction loop walks ~13 keys in microseconds and the GIL rarely switches inside
# it. The race is established by inspection only, so it is closed by construction
# here rather than chased. RLock because a store takes it and then calls eviction,
# which takes it again.
_PLAYLIST_CACHE_LOCK = threading.RLock()


def _playlist_cache_evict(session: PreviewSession) -> None:
    with _PLAYLIST_CACHE_LOCK:
        _playlist_cache_evict_locked(session)


def _playlist_cache_evict_locked(session: PreviewSession) -> None:
    """Enforce both bounds, oldest first (dicts keep insertion order).

    The MASTER is pinned. It is the first thing the player asks for, and on
    Kick a rung URL ROTATES its CDN edge host on every upstream fetch
    (`fa723fc1b171.sae11|sae12|sae13.playlist.live-video.net` in one session,
    measured 2026-10-27), so every rung fetch can be a NEW cache key. Oldest-first
    eviction therefore threw away the master while it was still hot and the
    session paid a fresh 690-907 ms master fetch over and over — measured
    `GET master.m3u8` 6 times in 15 s on one session, each one landing a new rung
    URL, which invalidated every cached fragment key behind it. A playlist cache
    that cannot hold the ONE entry every player request depends on is a cache
    that manufactures its own misses.
    """
    cache = _playlist_cache(session)
    protected = getattr(session, "master_url", None)

    def _victim() -> Optional[str]:
        for key in cache:
            if key != protected:
                return key
        return None

    while len(cache) > _MAX_PLAYLIST_CACHE_ENTRIES:
        key = _victim()
        if key is None:
            break
        cache.pop(key, None)
    total = sum(len(v[0]) for v in cache.values())
    while total > _MAX_PLAYLIST_CACHE_BYTES and len(cache) > 1:
        key = _victim() or next(iter(cache))
        body = cache.pop(key, None)
        if body is not None:
            total -= len(body[0])


def _playlist_cache_touch(session: PreviewSession, url: str) -> None:
    """Mark an entry as just used, so eviction is LRU and not insertion-order."""
    with _PLAYLIST_CACHE_LOCK:
        cache = _playlist_cache(session)
        entry = cache.pop(url, None)
        if entry is not None:
            cache[url] = entry


def _playlist_url_fp(url: str) -> str:
    """Fingerprint (8 hex) of a playlist URL and of its query-stripped form.

    Two Twitch VOD URLs can serve byte-identical playlists and still differ — the
    CDN host or a signed query changes between extracts. The cache is keyed by
    the whole URL, so a seed written under one form is a permanent miss for the
    other. `fp`/`fp_nq` is what tells those two cases apart without logging a URL.
    """
    parts = urlparse(url or "")
    base = (url or "").split("?", 1)[0]
    return (
        hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:8]
        + "/"
        + hashlib.sha256(base.encode("utf-8")).hexdigest()[:8]
        + "/"
        + (parts.hostname or "?")[:14]
        + "/"
        + (parts.path or "")[-30:]
    )


# WARMING EVERY VARIANT WAS TRIED AND REVERTED (2026-10-28, measured).
#
# Idea: the player opens the highest level its size cap allows (a 640x360 popup
# opens 360p — measured through the real browser, `tmp/probe-vod.mjs`, Twitch VOD
# 92271708: warm seeded 160p30, browser asked for 360p30, both 429 660 B), so seed
# every playlist variant and let whichever one the player opens be a cache hit.
#
# It broke playback. Six variants x ~5 000 segments registers ~30 000 resource ids
# in one session, and the very next arm failed with `resource:404` +
# `preview_failed reason=main:session` (page timeline, 22:26 run). The warm also
# competes with the segments it is supposed to fetch first. Do not reintroduce it
# without a bound on resource_map growth AND a browser arm that plays.
#
# The real answer is a hint, not a shotgun: the client knows the player height it
# caps to (`capLevelToPlayerSize`), so it should ask for THAT height and the warm
# follows `entry_url`.


def _prewarm_open_rung_url(session: PreviewSession) -> str:
    """The rung hls.js will OPEN ON: the LOWEST level, or "" when unknown.

    hls.js 1.6.2 sorts levels by bitrate internally and starts on the lowest one
    whatever order the master lists them in (measured 2026-10-14, A/B in
    `tests/test_master_lowest_first.py`: extract order 2.74 s median, reordered
    8.23 s — reordering moved the warm's target, not the start level). So the
    rung the player asks for first is the cheapest rung, and that is what the
    warm must hold.

    Measured 2026-10-28 (§54, Twitch VOD 2912371546): the warm seeded the
    prefer_height rung (720p60, `entry_url`), the browser opened on the lowest
    level, and the media playlist it asked for was a guaranteed cache miss -
    the bytes were in memory under another key. The LIVE warm has always picked
    `_pick_preview_variant(text, master, 0)` for exactly this reason; the
    VOD/archive warm warmed `entry_url` and inherited the mismatch.
    """
    entries = [
        (int(height), url)
        for height, url in (getattr(session, "variant_entries", None) or [])
        if url and int(height or 0) > 0 and _is_playlist_url(url)
    ]
    if entries:
        entries.sort(key=lambda t: t[0])
        return entries[0][1]
    # No variant table (rehydrated or single-variant session): fall back to the
    # master text when it carries real upstream URLs.
    master_text = (getattr(session, "master_text", "") or "").strip()
    if master_text and "#EXT-X-STREAM-INF" in master_text:
        try:
            picked = _pick_preview_variant(
                master_text, getattr(session, "master_url", "") or "", 0
            )
        except Exception:  # noqa: BLE001 - a failed pick is "unknown", not fatal
            picked = ""
        if picked and _is_playlist_url(picked):
            return picked
    return ""


def _cache_playlist(
    session: PreviewSession, url: str, body: bytes, now: float
) -> bool:
    """Store a rewritten playlist body. False when it was refused.

    Refusal matters as much as storage: a body over the byte budget is not a
    playlist, and pinning it is how a single malformed session turned into a
    resident 92MB.
    """
    if not body:
        return False
    if len(body) > _MAX_PLAYLIST_CACHE_BYTES:
        logger.warning(
            "playlist cache refused a %d byte body for session=%s (not a playlist)",
            len(body),
            getattr(session, "session_id", "?")[:8],
        )
        return False
    with _PLAYLIST_CACHE_LOCK:
        cache = _playlist_cache(session)
        cache.pop(url, None)  # re-insert at the end = most recently used
        cache[url] = (body, now)
        _playlist_cache_evict_locked(session)
    return True
# Query parameters that are re-issued on every resolve of the SAME live stream.
# Both live platforms sign their master URL with short-lived material, so a
# whole-URL comparison makes every re-resolve look like a different stream.
# Anything NOT listed here is treated as identity and kept in the key: an
# unknown volatile parameter therefore causes a dedupe MISS (a duplicate
# session, i.e. what already happens today) and can never cause a wrong match
# onto a different stream. That direction is deliberate.
_VOLATILE_LIVE_PARAMS = frozenset({
    # YouTube (googlevideo manifest): expiry, client/fingerprint, throttling
    "expire", "expire_in", "ei", "ip", "ipbits", "itag", "mt", "mh", "mm",
    "mn", "ms", "mv", "mvi", "pl", "initcwndbps", "spc", "vprv", "svpuc",
    "ns", "gir", "clen", "dur", "lmt", "fvip", "c", "txp", "n", "sparams",
    "sig", "lsig", "lsparams", "cpn", "keepalive", "requiressl", "source",
    "host", "ratebypass", "mime", "gcr", "adformat", "xpc", "bui", "bsp",
    "bwm", "ctier", "beids", "aitags", "alr", "cms_redirect", "txp",
    # Twitch (usher.ttvnw.net): per-request cache buster + signed token pair
    "p", "token", "sig", "nauth", "nauthsig", "ts", "tkn",
})

# Path segments that carry the identity of a stream. YouTube's live manifest
# puts EVERYTHING in the path (`/api/manifest/hls_variant/id=<vid>/expire/<e>/…`),
# so a whole-path key is re-signed just like a whole-URL key. Measured by the
# gate in tmp/test-live-key.py: same video id, two resolves, whole-path key
# DIFFERED before this, which would have left the dedupe broken on YouTube.
_IDENTITY_PARAM_NAMES = frozenset({
    "id", "video_id", "videoid", "channel", "channel_id", "channelid",
    "live_id", "cid",
})
_PATH_PARAM_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# YouTube also emits SLASH-style manifest paths
# (`/api/manifest/hls_playlist/expire/17931/ei/abc/ip/1.2.3.4/id/AbC123/...`),
# where the parameter name and its value are two separate segments. Measured
# 2026-10-28: without pair handling the `expire` value stayed in the key, so one
# of five clicks missed the stable key and paid a second master fetch
# (media 1340 ms against 311-551 ms for the four hits).
_SLASH_PARAM_NAMES = _VOLATILE_LIVE_PARAMS | frozenset({
    "id", "video_id", "videoid", "channel", "channel_id", "channelid",
    "live_id", "cid",
})


def _live_dedupe_key(url: str) -> str:
    """Stable stream identity for a LIVE upstream URL (added 2026-10-28).

    Why this exists, measured: one user click created live session 066050d9,
    created it again 8.4 s later (same id - so the frontend retried), then
    created a NEW id dddcde17 one second after that. The click paid
    create+master twice. The only thing that differed between the retry's URL
    and the original was the volatile query, so `existing.master_url == url`
    could never match a re-resolved URL.

    Identity = scheme + host + port + path + every query parameter that is NOT
    in `_VOLATILE_LIVE_PARAMS`, sorted. Returns "" when the URL carries no host,
    in which case callers fall back to the exact comparison they already do.
    """
    try:
        from urllib.parse import parse_qsl as _parse_qsl, urlencode as _urlencode
        parsed = urlparse(url or "")
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    try:
        port = parsed.port or ""
    except ValueError:
        port = ""
    keep = []
    for name, value in _parse_qsl(parsed.query or "", keep_blank_values=True):
        if name.strip().lower() in _VOLATILE_LIVE_PARAMS:
            continue
        keep.append((name, value))
    keep.sort()
    # Split the path into its structural prefix and its manifest parameters.
    # Twitch keeps no `k=v` segments, so its whole path survives; YouTube keeps
    # `/api/manifest/hls_variant` and then only the identity segments.
    _struct = []
    _pairs = []
    _segs = [s for s in (parsed.path or "/").split("/") if s]
    _i = 0
    while _i < len(_segs):
        _seg = _segs[_i]
        _low = _seg.strip().lower()
        if _PATH_PARAM_RE.match(_seg):
            _name, _, _value = _seg.partition("=")
            _pairs.append((_name.strip().lower(), _value))
            _i += 1
            continue
        if _low in _SLASH_PARAM_NAMES and _i + 1 < len(_segs):
            _pairs.append((_low, _segs[_i + 1]))
            _i += 2
            continue
        _struct.append(_seg)
        _i += 1
    _ident = [p for p in _pairs if p[0] in _IDENTITY_PARAM_NAMES]
    if _pairs and not _ident:
        # Param-shaped path with no identity segment: the key could fold two
        # different streams together. FAIL CLOSED - exact matching only.
        return ""
    _ident.sort()
    _path = "/" + "/".join(_struct)
    _query = _urlencode(keep)
    _idq = _urlencode(_ident)
    _base = f"{parsed.scheme.lower()}://{host}:{port}{_path}"
    _tail = "&".join(p for p in (_query, _idq) if p)
    return f"{_base}?{_tail}" if _tail else _base


def _hosts_for_url(url: str) -> Set[str]:
    host = urlparse(url).hostname
    return {host} if host else set()
def is_host_allowed(host: str, session: Optional[PreviewSession] = None) -> bool:
    """Check if host is allowed for upstream proxying.

    Tier 1: session-scoped whitelist (hosts discovered in playlists).
    Tier 2: fallback suffix allowlist (for cold fetches / no-session use).
    """
    if not host:
        return False
    if session is not None and host in session.allowed_hosts:
        return True
    return any(
        host == suffix or host.endswith(f".{suffix}")
        for suffix in _ALLOWED_HOST_SUFFIXES
    )
def _host_allowed(host: str, session: PreviewSession) -> bool:
    """Internal wrapper; prefer the public is_host_allowed for external callers."""
    return is_host_allowed(host, session)
def _request_headers(
    session: PreviewSession,
    range_header: Optional[str] = None,
    host: str = "",
) -> dict:
    headers = dict(session.http_headers)
    if host and (host == "ttvnw.net" or host.endswith(".ttvnw.net")):
        # Twitch edge CDNs (playlist/video-edge *.ttvnw.net) return
        # 403 empty body for ANY request carrying an Origin header (observed
        # 2026-07). Browser media fetches are same-origin and omit Origin —
        # strip it to match. Referer is tolerated.
        headers = {k: v for k, v in headers.items() if k.lower() != "origin"}
    headers.setdefault("User-Agent", _DEFAULT_UA)
    if range_header:
        headers["Range"] = range_header
    return headers
_AUTH_ERROR_CODES = frozenset({403, 404, 410})
KNOWN_STALE_HTTP = frozenset({404, 410})
class UpstreamPreviewUnavailable(RuntimeError):
    """Upstream responded with a permanent 404/410 — proxy as 503 Retry-After."""
class StalePreviewUrls(RuntimeError):
    """YouTube googlevideo URLs expired — client must reload the preview manifest."""
class PreviewMuxPending(RuntimeError):
    """YouTube DASH mux in progress — poll /status then retry stream.mp4."""
def _clear_preview_url_caches(session: PreviewSession) -> None:
    session.rewritten_playlists.clear()
    # custom_master playlist lines reference resource_map IDs — never wipe alone.
    if not session.custom_master:
        session.resource_map.clear()
def _remap_youtube_url_after_refresh(
    old_url: str,
    old_entry: str,
    old_variants: List[Tuple[int, str]],
    session: PreviewSession,
    *,
    old_audio_url: str = "",
) -> Optional[str]:
    if old_url == old_entry:
        return session.entry_url
    if old_audio_url and old_url == old_audio_url and session.preview_audio_url:
        return session.preview_audio_url
    for height, upstream in old_variants:
        if upstream == old_url:
            for h2, u2 in session.variant_entries:
                if h2 == height:
                    return u2
            return session.entry_url or None
    return None
def _youtube_refresh_and_remap(
    session: PreviewSession,
    failed_url: str,
    prefer_height: int = 720,
) -> Optional[str]:
    if session.platform != "YouTube":
        return None
    old_entry = session.entry_url
    old_variants = list(session.variant_entries)
    old_audio = session.preview_audio_url or ""
    if getattr(session, "dash_window_hls", False):
        _refresh_youtube_window_hls_urls(session, prefer_height=prefer_height)
    else:
        _refresh_youtube_preview_urls(session, prefer_height=prefer_height)
    return _remap_youtube_url_after_refresh(
        failed_url,
        old_entry,
        old_variants,
        session,
        old_audio_url=old_audio,
    )
def _total_from_content_range(header: str) -> Optional[int]:
    if not header:
        return None
    m = re.search(r"/(\d+)\s*$", header.strip())
    return int(m.group(1)) if m else None
def _clamp_range_header(range_header: str, total: int) -> Optional[str]:
    m = re.match(r"bytes=(\d+)-(\d*)", (range_header or "").strip())
    if not m or total <= 0:
        return None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else total - 1
    if start >= total:
        start = max(0, total - min(256 * 1024, total))
    end = min(end, total - 1)
    if end < start:
        return None
    return f"bytes={start}-{end}"


# Twitch usher master URL shape — same pattern the live-rotation endpoint
# matches (routers/preview.py) to pull the channel login out of a master URL.
_TWITCH_USHER_CHANNEL_RE = re.compile(r"/api/channel/hls/([A-Za-z0-9_]+)\.m3u8")


_UPSTREAM_CFFI_SESSION = None
_UPSTREAM_CFFI_LOCK = threading.Lock()


def _upstream_cffi_session():
    """One pooled curl_cffi Session for upstream fetches (connection reuse).

    A module-level `curl_cffi.requests.get(...)` builds a NEW Session per call,
    which means a new TCP connection and a new TLS handshake on every playlist
    and segment fetch. Measured 2026-10-26 on a Twitch media playlist: ttfb
    79-171 ms while body+rewrite was 0-16 ms - i.e. the entire cost was
    connection setup, not transfer or parsing. Set
    VODRIP_UPSTREAM_KEEPALIVE=1 to opt in. It is OFF by default because the A/B
    (2026-10-26, 5+5 reps, Twitch VOD 2605813660) was a NULL result: baseline
    ttfb 171/79/157/94 ms (median 157) vs pooled 203/78/94/78 (median 94), with
    the fast reps at 78-94 ms in BOTH arms - i.e. the spread is upstream/CDN
    jitter, not per-fetch handshake cost. An unproven change does not ship on.
    """
    global _UPSTREAM_CFFI_SESSION
    if _UPSTREAM_CFFI_SESSION is None:
        with _UPSTREAM_CFFI_LOCK:
            if _UPSTREAM_CFFI_SESSION is None:
                from curl_cffi import requests as cffi_requests

                _UPSTREAM_CFFI_SESSION = cffi_requests.Session()
    return _UPSTREAM_CFFI_SESSION


def _upstream_keepalive_enabled() -> bool:
    return os.environ.get("VODRIP_UPSTREAM_KEEPALIVE", "0").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _open_upstream_stream(
    session: PreviewSession,
    url: str,
    range_header: Optional[str] = None,
    *,
    _retried: bool = False,
):
    """Open a streaming HTTP GET to *url*; caller must close the response."""
    host = urlparse(url).hostname or ""
    if not _host_allowed(host, session):
        # Name the session and the URL, not just the host: an empty host here
        # means a RELATIVE url was handed to the upstream fetch (the player then
        # gets a stock 500 for a state the code should never enter), and
        # "not allowed for preview: " with nothing after the colon cost a full
        # session of diagnosis. hls.py raises the same message for the same
        # reason — keep the two in step.
        raise PermissionError(
            "URL host not allowed for preview: "
            f"{host or '<empty>'} (session={session.session_id} kind={session.kind} "
            f"master={str(session.master_url)[:80]!r} url={str(url)[:80]!r})"
        )
    if not _validate_proxy_url(url):
        raise PermissionError(f"URL resolves to private/internal address: {url[:80]}")
    headers = _request_headers(session, range_header, host=host)
    try:
        from curl_cffi import requests as cffi_requests

        # QUIC/HTTP3 for googlevideo CDN (faster segment fetch, 0-RTT resumption)
        http_version = None
        if "googlevideo.com" in url:
            http_version = "v3"  # HTTP/3

        if _upstream_keepalive_enabled():
            _get = _upstream_cffi_session().get
        else:
            _get = cffi_requests.get
        resp = _get(
            url,
            headers=headers,
            impersonate="chrome",
            stream=True,
            timeout=(_UPSTREAM_CONNECT_TIMEOUT_SEC, 3600),
            http_version=http_version,
        )
    except ImportError:
        import requests

        resp = requests.get(
            url,
            headers=headers,
            stream=True,
            timeout=_UPSTREAM_CONNECT_TIMEOUT_SEC,
        )
    if resp.status_code in _AUTH_ERROR_CODES:
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if not _retried and session.platform == "YouTube":
            new_url = _youtube_refresh_and_remap(session, url)
            if new_url:
                return _open_upstream_stream(
                    session,
                    new_url,
                    range_header,
                    _retried=True,
                )
        if not _retried and (session.platform or "").lower() == "twitch" and (
            url == session.master_url or url == session.entry_url
        ):
            # Twitch live token expiry on the MASTER fetch: re-probe the usher
            # with a fresh GQL token and swap the session's upstream URL in
            # place (same swap the ad-rotation endpoint does) so a long stream
            # past token expiry reloads seamlessly instead of 403'ing into the
            # hls.js fatal-error UI. Media-playlist/segment 403s are NOT
            # retried here — they signal a per-resource issue, not an expired
            # master token.
            from services.live_capture import probe_twitch_live_master

            match = _TWITCH_USHER_CHANNEL_RE.search(session.master_url or "")
            if match:
                probed = probe_twitch_live_master(match.group(1), skip_cache=True)
                if probed:
                    session.master_url = probed["url"]
                    session.entry_url = probed["url"]
                    session.allowed_hosts.update(_hosts_for_url(probed["url"]))
                    session.twitch_player_type = probed["player_type"]
                    return _open_upstream_stream(
                        session,
                        probed["url"],
                        range_header,
                        _retried=True,
                    )
        raise UpstreamPreviewUnavailable(f"upstream HTTP {resp.status_code} for {url[:80]}") \
            if resp.status_code in KNOWN_STALE_HTTP else \
            StalePreviewUrls(f"upstream HTTP {resp.status_code} for {url[:80]}")
    if resp.status_code == 416 and range_header and not _retried:
        total = _total_from_content_range(resp.headers.get("Content-Range", ""))
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if total is None:
            try:
                probe = _open_upstream_stream(session, url, "bytes=0-0", _retried=True)
                total = _total_from_content_range(
                    probe.headers.get("Content-Range", "")
                )
                try:
                    probe.close()
                except OSError:
                    logger.debug("session: swallowed in a best-effort path", exc_info=True)
            except Exception:
                total = None
        clamped = _clamp_range_header(range_header, total) if total else None
        if clamped:
            return _open_upstream_stream(session, url, clamped, _retried=True)
    if resp.status_code >= 400:
        resp.raise_for_status()
    session.touch()
    return resp
def _upstream_response_meta(
    resp,
    url: str,
    range_header: Optional[str] = None,
) -> Tuple[str, dict, int]:
    ctype = _guess_content_type(url, resp.headers.get("Content-Type", ""))
    out_headers: dict = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    for key in ("Content-Range", "Content-Length", "Accept-Ranges"):
        val = resp.headers.get(key)
        if val:
            out_headers[key] = val
    if _is_rangeable_cdn_media(url) and "Accept-Ranges" not in out_headers:
        out_headers["Accept-Ranges"] = "bytes"
    status = resp.status_code
    if range_header and status == 200 and out_headers.get("Accept-Ranges"):
        status = 206
    return ctype, out_headers, status
def preview_session_kind(session_id: str) -> Optional[str]:
    session = get_session(session_id)
    return session.kind if session else None
def _refresh_youtube_preview_urls(
    session: PreviewSession, prefer_height: int = 720
) -> None:
    """Re-resolve googlevideo URLs — they expire; stale URLs cause preview 403/500."""
    if session.platform != "YouTube":
        return
    was_window = getattr(session, "dash_window_hls", False)
    was_progressive = session.kind == "progressive"
    _invalidate_youtube_resolve_caches(session.vod_url, prefer_height)
    raw_entry, headers, _platform, variant_formats, kind, yt_info = resolve_stream_info(
        session.vod_url,
        prefer_height=prefer_height,
        force_fresh=True,
    )
    # a progressive session that is being refreshed (e.g. far seek in
    # explore popup) must stay progressive so byte-range seek stays instant.
    # DASH-only resolves now return window-HLS; force a muxed progressive fallback
    # instead of making the user wait for a fresh seg0 mux on every seek.
    if was_progressive and kind == "hls":
        muxed = _youtube_muxed_progressive_for_long_explore(
            session.vod_url,
            prefer_height,
            yt_info=yt_info,
        )
        if muxed:
            prog_url, prog_formats, prog_info = muxed
            # PROVE IT BEFORE SWITCHING. This fallback exists to rescue a dead
            # mux, and the URL it would switch to is the SAME unsigned itag-18
            # one the resolve may have just refused (googlevideo answers 403
            # without a solved `n`). Measured 2026-10-31: sessions were switched
            # to a progressive URL that then refused bytes, so the click went
            # from "slow but playing" to NO MEDIA. A refused tier keeps the
            # window path, whose ffmpeg retries are what actually survives.
            from services.youtube_innertube import anon_answer_serves_bytes

            if prog_url and not anon_answer_serves_bytes(
                {"formats": [{"url": prog_url, "acodec": "mp4a", "vcodec": "avc1"}]}
            ):
                logger.info(
                    "window hls fallback declined: the progressive URL was REFUSED "
                    "session=%s",
                    session.session_id[:8],
                )
                muxed = None
        if muxed:
            prog_url, prog_formats, prog_info = muxed
            _apply_muxed_progressive_session(
                session,
                prog_url,
                prog_formats,
                prog_info,
                prefer_height,
            )
            return
        # never make a progressive session switch to window-HLS on a
        # far seek. If YouTube returns only DASH formats, keep the existing
        # progressive URL and fresh cookies rather than forcing a multi-second
        # seg0 remux. The URL is usually still valid for the duration of a
        # preview session; if it expired, the player surfaces a network error
        # and the user can reopen the preview.
        session.http_headers = _merge_youtube_session_cookies(headers, session.vod_url)
        session.touch()
        _clear_preview_url_caches(session)
        return
    proxy_master_url: Optional[str] = None
    if kind == "progressive":
        proxy_master_url = f"/api/preview/hls/{session.session_id}/master.m3u8"
    session.kind = kind
    session.entry_url = raw_entry
    session.master_url = proxy_master_url or raw_entry
    session.http_headers = _merge_youtube_session_cookies(headers, session.vod_url)
    session.allowed_hosts = _hosts_for_url(raw_entry)
    session.variant_entries = [
        (int(fmt.get("height") or 0), fmt.get("url") or "")
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0 and fmt.get("url")
    ]
    session.variant_muxed = {
        int(fmt.get("height") or 0): fmt.get("acodec") not in ("none", None)
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0
    }
    if yt_info:
        audio_fmt = yt_info.get("_preview_audio_format")
        if audio_fmt and audio_fmt.get("url"):
            session.preview_audio_url = audio_fmt["url"]
            session.allowed_hosts.update(_hosts_for_url(audio_fmt["url"]))
    elif _platform == "YouTube":
        try:
            extra = _extract_youtube_preview_info(session.vod_url)
            audio_fmt = extra.get("_preview_audio_format")
            if audio_fmt and audio_fmt.get("url"):
                session.preview_audio_url = audio_fmt["url"]
                session.allowed_hosts.update(_hosts_for_url(audio_fmt["url"]))
        except Exception:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    session.custom_master = None
    _clear_youtube_mux_cache(session)
    if was_window:
        _clear_youtube_window_hls_cache(session)
    else:
        session.dash_window_hls = False
        _clear_youtube_window_hls_cache(session)
    if kind == "hls":
        _apply_youtube_custom_master(session, variant_formats, yt_info)
    elif was_window:
        session.dash_window_hls = False
    for _height, upstream in session.variant_entries:
        session.allowed_hosts.update(_hosts_for_url(upstream))
    session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    if kind == "hls" and not session.custom_master:
        session.entry_url = _resolve_preview_entry(session, raw_entry, prefer_height)
        session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    elif session.custom_master and session.variant_entries:
        session.entry_url = (
            _pick_variant_by_height(
                session.variant_entries,
                prefer_height,
            )
            or session.variant_entries[0][1]
        )
        session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    _stash_youtube_preview_formats(
        session,
        variant_formats,
        yt_info,
        prefer_height,
        session.entry_url,
    )
    _clear_preview_url_caches(session)
    session.touch()
def _pick_format_for_url(
    formats: List[dict], url: str, prefer_height: int
) -> Optional[dict]:
    for fmt in formats:
        if fmt.get("url") == url:
            return fmt
    for fmt in formats:
        if int(fmt.get("height") or 0) == prefer_height:
            return fmt
    for fmt in formats:
        if int(fmt.get("height") or 0) > 0:
            return fmt
    return None
def _stash_youtube_preview_formats(
    session: PreviewSession,
    variant_formats: List[dict],
    yt_info: Optional[dict],
    prefer_height: int,
    entry_url: str,
) -> None:
    """Keep format metadata for byte-range mux when googlevideo URLs omit clen/dur."""
    if yt_info:
        audio = yt_info.get("_preview_audio_format")
        session.preview_audio_fmt = audio if isinstance(audio, dict) else None
        session.explore_yt_info = yt_info
    session.preview_video_fmt = _pick_format_for_url(
        variant_formats,
        entry_url,
        prefer_height,
    )
def _refresh_youtube_window_hls_urls(
    session: PreviewSession, prefer_height: int = 720
) -> None:
    """Refresh googlevideo URLs for the window HLS mux — swap URL set, keep window cache.

    A seek does NOT change the format ladder: the googlevideo URLs for a VOD are
    the same whichever 20 s window we mux, and _RESOLVED_STREAM_CACHE already
    treats a resolve as good for _RESOLVED_STREAM_TTL_SEC in every other path.
    This function used to invalidate that cache and force a fresh resolve on
    EVERY seek, paying a measured 2.2-2.8 s for a result it already had - the
    mid-preview seek the owner asked to make fast.

    Expiry is still covered, by the path that exists for it: when the URLs
    really are dead the mux fails, and the fallback at the end of
    _ensure_youtube_window_hls_mux invalidates and re-resolves with
    force_fresh=True before switching to a progressive session. Force-refresh
    belongs there, not on every seek.

    A forced re-resolve on the retry path was TRIED on 2026-10-31 and REVERTED:
    the mux's googlevideo 403 is not a stale signature (a freshly extracted URL
    for the same VOD 403s identically on this box — the client needs a GVS PO
    token), so the extra extract cycles only added 1 s each to the click before
    the same fallback (measured: the URL card went 4 612 -> 5 445 ms).
    """
    if session.platform != "YouTube":
        return
    _raw, headers, _platform, variant_formats, _kind, yt_info = resolve_stream_info(
        session.vod_url,
        prefer_height=prefer_height,
        force_fresh=False,
    )
    session.http_headers = _merge_youtube_session_cookies(headers, session.vod_url)
    session.variant_entries = [
        (int(fmt.get("height") or 0), fmt.get("url") or "")
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0 and fmt.get("url")
    ]
    session.variant_muxed = {
        int(fmt.get("height") or 0): fmt.get("acodec") not in ("none", None)
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0
    }
    if yt_info:
        audio_fmt = yt_info.get("_preview_audio_format")
        if audio_fmt and audio_fmt.get("url"):
            session.preview_audio_url = audio_fmt["url"]
            session.allowed_hosts.update(_hosts_for_url(audio_fmt["url"]))
    if session.variant_entries:
        picked = _pick_variant_by_height(session.variant_entries, prefer_height)
        if picked:
            session.entry_url = picked
            session.allowed_hosts.update(_hosts_for_url(picked))
    _stash_youtube_preview_formats(
        session,
        variant_formats,
        yt_info,
        prefer_height,
        session.entry_url,
    )
    session.touch()
def refresh_youtube_preview_session(
    session_id: str,
    prefer_height: int = 720,
) -> PreviewSession:
    """Refresh expired YouTube stream URLs for an active preview session."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.platform != "YouTube":
        return session
    if getattr(session, "dash_window_hls", False):
        # window-HLS must refresh upstream googlevideo URLs without
        # touching the local window cache or session kind — the kind-flipping
        # path below would wipe the adopted seg0 and strand the player in an
        # empty-playlist retry loop.
        _refresh_youtube_window_hls_urls(session, prefer_height=prefer_height)
        return session
    _refresh_youtube_preview_urls(session, prefer_height=prefer_height)
    return session
_PREVIEW_MUX_LOCKS: Dict[str, threading.Lock] = {}
_WINDOW_HLS_RUNNING: Set[str] = set()
_WINDOW_HLS_LOCK = threading.Lock()
def _pick_mux_height(session: PreviewSession, *, fast: bool = True) -> int:
    from services.ytdlp_hls import _PREVIEW_MUX_FAST_HEIGHT

    prefer = session_active_height(session) or 720
    if not fast:
        return prefer
    cap = _PREVIEW_MUX_FAST_HEIGHT
    heights = sorted({h for h, _ in session.variant_entries if h > 0})
    if not heights:
        return min(prefer, cap) or cap
    # Fast mux should respect the requested preview height. If the user asked
    # for 360p, don't silently upgrade to 480p just because it's under the cap.
    target = min(prefer, cap)
    at_or_below = [h for h in heights if h <= target]
    if at_or_below:
        return at_or_below[-1]
    at_or_below_cap = [h for h in heights if h <= cap]
    if at_or_below_cap:
        return at_or_below_cap[-1]
    return heights[0]
def _variant_url_for_height(session: PreviewSession, height: int) -> Optional[str]:
    for h, url in session.variant_entries:
        if h == height and url:
            return url
    return None
def _mux_output_path(session: PreviewSession, height: int) -> Path:
    return session.cache_dir / f"mux_{height}.mp4"
def _youtube_mux_file_if_ready(session: PreviewSession) -> Optional[Path]:
    for height in sorted(
        {h for h, _ in session.variant_entries if h > 0}, reverse=True
    ):
        path = _mux_output_path(session, height)
        if path.is_file() and path.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
            return path
    path = _mux_output_path(session, _pick_mux_height(session, fast=True))
    if path.is_file() and path.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        return path
    return None
def _session_not_playable(session: PreviewSession) -> bool:
    """True while an instant-create session has no upstream state to serve.

    `resolving` = the resolve is still running (empty variants are normal).
    `resolve_error` = the resolve already failed and will never fill them.
    Both must read as "not playable": without this every non-YouTube shell
    (Twitch/Kick short-circuit to ready) would hand the player an empty
    playlist, and a FAILED shell would look playable forever.
    """
    return bool(
        getattr(session, "resolving", False)
        or getattr(session, "resolve_error", "")
    )


def preview_playlist_ready(session: PreviewSession) -> bool:
    """True when the player can attach (full VOD playlist or direct URL exists)."""
    if _session_not_playable(session):
        return False
    if getattr(session, "dash_window_hls", False):
        return _window_hls_seg0_matches_bounds(session)
    if session.platform == "YouTube" and _youtube_entry_needs_mux(session):
        if session.mux_status == "ready" or _youtube_mux_file_if_ready(session):
            return True
        return False
    return True
def preview_segment_buffer_ready(session: PreviewSession) -> bool:
    """True when the first playback segment is on disk (window HLS seg0 ready)."""
    if _session_not_playable(session):
        return False
    if getattr(session, "dash_window_hls", False):
        return _window_hls_seg0_matches_bounds(session)
    return preview_playlist_ready(session)
def preview_mux_ready(session: PreviewSession) -> bool:
    """True when mux is complete enough for playback.

    For window HLS, ready when ``window.m3u8`` is complete (contains
    ``#EXT-X-ENDLIST``) OR every contiguous segment the playlist declares is
    on disk.
    """
    if _session_not_playable(session):
        return False
    if getattr(session, "dash_window_hls", False):
        if _window_hls_playlist_complete(session):
            return True
        # fallback: every segment indexed by EXTINF must exist on disk
        playlist = _window_hls_playlist_path(session)
        if not playlist.is_file():
            return False
        try:
            text = playlist.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        declared = sum(
            1 for line in text.splitlines() if line.strip().startswith("#EXTINF:")
        )
        if declared <= 0:
            return _window_hls_seg0_ready(session)
        return _window_hls_all_segments_done(
            session, expected=declared
        ) or _window_hls_seg0_ready(session)
    if session.platform != "YouTube" or not _youtube_entry_needs_mux(session):
        return True
    if session.mux_status == "ready" or _youtube_mux_file_if_ready(session):
        return True
    return False
def preview_session_mux_status(session_id: str) -> Dict[str, object]:
    # get_session() touches the session (extends the TTL) — snapshot the idle
    # age first so expires_in reports the real pre-poll countdown instead of
    # reading as the full constant on every poll. A peek miss (session not in
    # the manager — e.g. patched get_session in tests) falls back to the
    # post-touch value.
    pre = peek_session(session_id)
    # Snapshot the VALUE now — pre IS the session object, and the get_session
    # touch below mutates last_access in place; reading the attribute after
    # the touch would silently report the renewed (full) TTL.
    pre_idle = max(0.0, time.time() - pre.last_access) if pre is not None else None
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if getattr(session, "dash_window_hls", False) and not preview_mux_ready(session):
        schedule_youtube_window_hls_mux(session_id)
    ready = preview_mux_ready(session)
    if ready and session.mux_status == "pending":
        session.mux_status = "ready"
    # PER-REP DECLARATION (manager ruling 6): an arm pinned to a YouTube row
    # measures the GATE, not the product. No other HTTP surface answers "is the
    # gate armed right now", so the status payload carries it, next to the
    # platform of the session it belongs to.
    try:
        from services.yt_gate import youtube_gate_active as _youtube_gate_active

        _gate_armed = bool(_youtube_gate_active())
    except Exception:
        _gate_armed = False
    status = {
        "mux_ready": ready,
        "playlist_ready": preview_playlist_ready(session),
        "segment_buffer_ready": preview_segment_buffer_ready(session),
        "mux_status": session.mux_status,
        "mux_error": session.mux_error or "",
        "window_hls_mux_start": float(getattr(session, "window_hls_mux_start", 0) or 0),
        "window_hls_mux_end": float(getattr(session, "window_hls_mux_end", 0) or 0),
        # Instant-create truth: while the upstream resolve is still running the
        # session is registered but holds no variants yet. The client polls on
        # these two instead of guessing from an empty playlist.
        "resolving": bool(getattr(session, "resolving", False)),
        "resolve_error": str(getattr(session, "resolve_error", "") or ""),
        "platform": str(getattr(session, "platform", "") or ""),
        # Not a constant: see PreviewSessionStatusResponse.kind — a session can
        # flip from window-HLS to progressive between two reads.
        "kind": str(getattr(session, "kind", "") or ""),
        "yt_gate_armed": _gate_armed,
    }
    # User-facing lifecycle truth: sessions die silently at SESSION_TTL_SEC
    # of no access (or LRU eviction) — the poll previously gave the client no
    # way to see the end coming. expires_in is seconds until that wipe; 0 =
    # already eligible, the next cleanup sweep removes it without notice.
    # pre_idle is elapsed-seconds at peek time (pre IS the session object;
    # the get_session touch already renewed last_access). Fallback: a peek
    # miss means the caller's get_session is not the registry's — derive
    # elapsed from the (touched) session.
    idle = pre_idle if (pre_idle is not None and pre is session) else max(0.0, time.time() - session.last_access)
    status["expires_in"] = max(0, int(SESSION_TTL_SEC - idle))
    if session.is_live:
        # Live-only truth signal: the create POST returns before the upstream
        # master/media resolve finishes, so a dead master (403/404/HTML page)
        # previously surfaced only as a silent player spin — the status poll
        # kept reporting all-green. Expose the recorded prewarm failure.
        status["live_upstream_error"] = session.live_upstream_error or ""
    return status
def _run_youtube_mux_job(session_id: str) -> None:
    _run_ffmpeg_in_session_ctx(session_id, lambda: _run_youtube_mux_job_body(session_id))


def _run_youtube_mux_job_body(session_id: str) -> None:
    session = get_session(session_id)
    if not session or not _youtube_entry_needs_mux(session):
        return
    try:
        _ensure_youtube_preview_mux(session, fast=True)
        session.mux_status = "ready"
        session.mux_error = None
    except Exception as exc:
        session.mux_status = "error"
        session.mux_error = str(exc)[:240]
        logger.warning(
            "background youtube mux failed session=%s: %s", session_id[:8], exc
        )
def schedule_youtube_preview_mux(session_id: str) -> None:
    """Start DASH mux off the HTTP critical path (preview SLA)."""
    session = get_session(session_id)
    if not session or not _youtube_entry_needs_mux(session):
        return
    if _youtube_mux_file_if_ready(session):
        session.mux_status = "ready"
        return
    if session.mux_status == "pending":
        return
    session.mux_status = "pending"
    session.mux_error = None
    threading.Thread(
        target=_run_youtube_mux_job,
        args=(session_id,),
        daemon=True,
        name=f"yt-mux-{session_id[:8]}",
    ).start()
def _clear_youtube_mux_cache(session: PreviewSession) -> None:
    try:
        for path in session.cache_dir.glob("mux_*.mp4"):
            path.unlink(missing_ok=True)
    except OSError:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
def _full_mux_cache_path(
    video_id: str, height: int, crop_start: float, crop_end: float
) -> Path:
    """Where a mux for this video/height/window lands.

    A WHOLE-VOD mux is `{vid}_{height}_full.mp4` and is served to any trim
    window by byte-range seeks. A CROP-WINDOW job writes to its own key,
    `{vid}_{height}_c<start_ms>-<end_ms>.mp4` — the two used to share the
    `_full` name, so a 60 s clip previewed at 3600 s and a later whole-VOD
    preview at the same height found each other: the reader adopted the clip
    as the full timeline, `playback_url` became `/stream.mp4`, and the player
    was served 60 s of media starting an hour into the source while the
    session advertised the VOD's real duration (review 2026-11-01, P2).
    """
    start = max(0.0, float(crop_start or 0.0))
    end = max(0.0, float(crop_end or 0.0))
    if start <= 0.0 and end <= 0.0:
        cache_key = f"{video_id}_{height}_full"
    else:
        cache_key = f"{video_id}_{height}_c{int(start * 1000)}-{int(end * 1000)}"
    return _full_mux_cache_dir() / f"{cache_key}.mp4"
def _try_use_full_mux_cache(session: PreviewSession) -> Optional[Path]:
    """Return cached full mux path if it exists and is within TTL."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return None
    height = session_active_height(session) or 720
    # The WHOLE-VOD file only: a crop-window mux has its own key now, and
    # adopting one as the session's media would hand the player a clip where it
    # expects the full timeline (review 2026-11-01, P2).
    cached = _full_mux_cache_path(vid, height, 0.0, 0.0)
    if cached.is_file() and cached.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        age = time.time() - cached.stat().st_mtime
        if age < FULL_MUX_CACHE_TTL_SEC:
            return cached
        try:
            cached.unlink()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return None
def _enforce_full_mux_cache_budget(max_mb: int = 2000) -> None:
    """LRU eviction for full-mux persistent cache — removes oldest files when budget exceeded."""
    cache_dir = _full_mux_cache_dir()
    if not cache_dir.is_dir():
        return
    files = list(cache_dir.glob("*.mp4"))
    if not files:
        return
    total = sum(f.stat().st_size for f in files if f.is_file())
    max_bytes = max_mb * 1024 * 1024
    if total <= max_bytes:
        return
    files.sort(key=lambda f: f.stat().st_mtime)
    for f in files:
        if total <= max_bytes:
            break
        try:
            sz = f.stat().st_size
            f.unlink()
            total -= sz
            logger.debug(
                "full-mux cache evicted %s (%d MB), total now %d MB",
                f.name,
                sz // (1024 * 1024),
                total // (1024 * 1024),
            )
        except OSError:
            continue
def _schedule_background_full_mux(session_id: str) -> None:
    """Kick off background job to mux full VOD at current quality to cache."""
    session = get_session(session_id)
    if not session or session.platform != "YouTube":
        return
    # CDN HLS already serves a muxed stream at the chosen tier — no mux needed.
    # Window-HLS, on the other hand, serves tiny chunks and benefits from a
    # background full-file mux so subsequent opens are instant from cache.
    if session.kind == "hls" and not getattr(session, "dash_window_hls", False):
        return
    if session.custom_master:
        return
    if not _youtube_entry_needs_mux(session):
        return
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return
    height = session_active_height(session) or 720
    # Same whole-VOD key the reader uses: "is the FULL file already there".
    cached = _full_mux_cache_path(vid, height, 0.0, 0.0)
    if cached.is_file() and cached.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        return
    threading.Thread(
        target=_run_background_full_mux,
        args=(session_id,),
        daemon=True,
        name=f"yt-full-mux-{session_id[:8]}",
    ).start()
@dataclass
class MuxJob:
    """One mux job: the video+audio pair, its window, and where it lands.

    The decorator is load-bearing and was MISSING: without it the annotated
    fields are inert and ``MuxJob(...)`` raises "takes no arguments", so the
    full-mux warm died on its first call every time (measured in the dev log,
    2026-10-31: ``TypeError: MuxJob() takes no arguments`` in warm.py:913) and
    no YouTube VOD ever got its background full mux - the reason a second
    preview of the same VOD still paid the head fetch.
    """
    video_url: str
    audio_url: Optional[str]
    output_path: Path
    start_sec: float
    end_sec: float
    headers: Dict[str, str]
    prefer_height: int
    vod_url: str
    job_kind: str  # "clip" | "full" — for logging + telemetry only
    vod_duration: float = 0.0

    def run(self) -> bool:
        from services.ytdlp_hls import _download_muxed_dash_clip

        try:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            _download_muxed_dash_clip(
                self.video_url,
                self.audio_url or "",
                str(self.output_path),
                start_sec=self.start_sec,
                end_sec=self.end_sec,
                headers=self.headers,
                allow_remote_retry=True,
            )
            ok = (
                self.output_path.is_file()
                and self.output_path.stat().st_size >= MIN_VALID_OUTPUT_BYTES
            )
            if ok:
                logger.info(
                    "mux job done kind=%s height=%s bytes=%d start=%.1f end=%.1f",
                    self.job_kind,
                    self.prefer_height,
                    self.output_path.stat().st_size,
                    self.start_sec,
                    self.end_sec,
                )
            return ok
        except Exception as exc:
            logger.debug("mux job failed kind=%s: %s", self.job_kind, exc)
            return False
def _mux_job_from_session(session: PreviewSession) -> Optional[MuxJob]:
    """Build a clip-window MuxJob from an active preview session."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return None
    height = _pick_mux_height(session, fast=True)
    out = _full_mux_cache_path(vid, height, session.crop_start, session.crop_end)
    video_url = _variant_url_for_height(session, height) or session.entry_url
    return MuxJob(
        video_url=video_url,
        audio_url=session.preview_audio_url,
        output_path=out,
        start_sec=max(0.0, float(session.crop_start)),
        end_sec=max(float(session.crop_start) + 0.5, float(session.crop_end)),
        headers=_merge_youtube_session_cookies(session.http_headers, session.vod_url),
        prefer_height=height,
        vod_url=session.vod_url,
        job_kind="clip",
    )
def _run_background_full_mux(session_id: str) -> None:
    """Background: mux the session's crop window to MP4 and persist to cache."""
    _run_ffmpeg_in_session_ctx(session_id, lambda: _run_background_full_mux_body(session_id))


def _run_background_full_mux_body(session_id: str) -> None:
    """Background: mux the session's crop window to MP4 and persist to cache."""
    session = get_session(session_id)
    if not session:
        return
    job = _mux_job_from_session(session)
    if job is None:
        return
    if (
        job.output_path.is_file()
        and job.output_path.stat().st_size >= MIN_VALID_OUTPUT_BYTES
    ):
        return
    job.run()
def _youtube_entry_needs_mux(session: PreviewSession) -> bool:
    if session.platform != "YouTube":
        return False
    # Window-HLS already serves playable chunks via its own mux. We still want
    # to kick off a background full-file mux at the user's chosen quality so
    # re-opens of the same VOD are instant from cache (window-HLS cold-start
    # is ~1-3s; cached full mux is <100ms).
    # A progressive ENTRY is already a muxed tier (audio inside the MP4): there is
    # nothing for ffmpeg to join. Without this the check fell through to
    # `variant_muxed.get(prefer_height)` with prefer_height=720 while the entry was
    # the 360p tier, decided "needs mux", set mux_status="pending" and every
    # /stream.mp4 answered 503 PreviewMuxPending — measured 2026-10-31 on the URL
    # card: session_ready 1.4 s then NO MEDIA (one 503, no retry).
    # `kind == "progressive"` IS the claim that the entry is a single MP4 with
    # its audio inside — that is what the resolver means by it. Consulting the
    # `variant_muxed` map instead let a ladder entry that omits `acodec`
    # ({"height": 360, "url": ...}) read "not muxed" and every /stream.mp4
    # answered 503 PreviewMuxPending forever, because a progressive session
    # schedules no mux to clear that status (measured 2026-10-31: two sessions,
    # h=360, map={360: False}, 503 at 0.5 s each). A stream that must be
    # muxed is not progressive; it is DASH, and the resolver says so.
    if session.kind == "progressive":
        return False
    if getattr(session, "dash_window_hls", False):
        return bool(session.preview_audio_url) and bool(session.variant_entries)
    # Synthetic / CDN HLS — hls.js proxies googlevideo; no full-file ffmpeg mux.
    if session.kind == "hls" or session.custom_master:
        return False
    if session.preview_audio_url:
        height = session_active_height(session)
        if height and session.variant_muxed.get(height):
            return False
        return True
    # Video-only DASH googlevideo URLs are not playable in <video> — must mux or pick muxed tier.
    height = session_active_height(session)
    if height and not session.variant_muxed.get(height):
        return True
    return False
def _finalize_youtube_session(session: PreviewSession, crop_start: float) -> PreviewSession:
    """post-register work that both the inline and snapshot-reuse
    create_session paths share. Runs the mux cache check, schedules the
    background full mux / window-HLS mux, prewarms the first segment,
    and emits the diagnostic log line."""
    session_id = session.session_id
    from services.preview.hls import proxy_playlist

    # crop_end=0 means "no trim" (the client did not / could not name an end).
    # It MUST become the VOD's real length before any window bound is computed:
    # _window_hls_mux_bounds() floors an empty range at `crop_lo + 0.5`, so a
    # session left at 0 got a HALF-SECOND window, an empty media playlist and a
    # player stuck at readyState 0 with no error (measured 2026-10-21 through
    # the real browser: window 0.0-2.0, media playlist 98 B, zero segments).
    if float(session.crop_end or 0) <= float(session.crop_start or 0):
        dur = float(getattr(session, "vod_duration", 0) or 0)
        session.crop_end = dur if dur > 0 else 7200.0

    # A warm full-VOD mux beats any upstream: the proxy serves the local MP4
    # with native Range support, so the click costs a file read instead of a
    # googlevideo round trip. It used to be reachable only through the
    # needs-mux branch, which the progressive early return now skips — the
    # measurement that decided that branch (the 503-forever map bug) had
    # nothing to do with the cache (review 2026-11-01, P3).
    cached_full = _try_use_full_mux_cache(session)
    if cached_full:
        # Cached full-VOD mux is available. Mark the session as
        # progressive and remember the cached file path — the
        # proxy checks `cached_progressive_path` and serves the
        # local MP4 directly with HTTP Range support. Original
        # state (variant_entries, audio_url, etc.) is left
        # intact for diagnostics.
        session.kind = "progressive"
        session.dash_window_hls = False
        session.cached_progressive_path = str(cached_full)
        session.mux_status = "ready"
    elif _youtube_entry_needs_mux(session):
        schedule_youtube_preview_mux(session_id)

    if session.kind == "progressive":
        from services.youtube_diag import log_preview_session

        heights = [h for h, _u in session.variant_entries]
        log_preview_session(
            session_id,
            session.platform,
            session.kind,
            heights,
            custom_master=bool(session.custom_master),
            entry_url=session.entry_url,
        )
        return session

    if (
        session.platform == "YouTube"
        and session.entry_url
        and not session.custom_master
    ):
            for attempt in range(2):
                try:
                    proxy_playlist(session_id, session.entry_url)
                    break
                except Exception as exc:
                    if attempt == 0:
                        time.sleep(0.2)
                    else:
                        from services.youtube_diag import log as yt_log

                        yt_log.warning(
                            "preview playlist warm failed session=%s: %s",
                            session_id[:8],
                            exc,
                        )

    if getattr(session, "dash_window_hls", False):
        _init_window_hls_mux_bounds(session)
        schedule_youtube_window_hls_mux(session_id)

    _enforce_full_mux_cache_budget()
    _schedule_background_full_mux(session_id)
    threading.Thread(
        target=_warm_and_prewarm_session,
        args=(session_id, crop_start),
        daemon=True,
        name=f"kd-prewarm-{session_id[:8]}",
    ).start()
    from services.youtube_diag import log_preview_session

    heights = [h for h, _u in session.variant_entries]
    log_preview_session(
        session_id,
        session.platform,
        session.kind,
        heights,
        custom_master=bool(session.custom_master),
        entry_url=session.entry_url,
    )
    return session
def _best_muxed_variant_url(session: PreviewSession) -> Optional[str]:
    candidates = [
        (h, u) for h, u in session.variant_entries if session.variant_muxed.get(h) and u
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]
def _ensure_youtube_preview_mux(session: PreviewSession, *, fast: bool = True) -> Path:
    """Mux DASH video+audio for the trim window into a local MP4 (preview only)."""
    from services.ytdlp_hls import _download_muxed_dash_clip

    height = _pick_mux_height(session, fast=fast)
    out = _mux_output_path(session, height)
    if out.is_file() and out.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        return out
    lock = _PREVIEW_MUX_LOCKS.setdefault(session.session_id, threading.Lock())
    with lock:
        if out.is_file() and out.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
            return out
        start = max(0.0, float(session.crop_start))
        end = max(start + 0.5, float(session.crop_end))
        video_url = _variant_url_for_height(session, height) or session.entry_url
        _download_muxed_dash_clip(
            video_url,
            session.preview_audio_url or "",
            str(out),
            start_sec=start,
            end_sec=end,
            headers=_merge_youtube_session_cookies(
                session.http_headers, session.vod_url
            ),
            allow_remote_retry=True,
        )
        yt_log = logging.getLogger("VOD.RIP.youtube")
        if yt_log.isEnabledFor(logging.DEBUG):
            yt_log.debug(
                "preview mux session=%s height=%s dur=%.1fs fast_height=%s",
                session.session_id[:8],
                height,
                end - start,
                fast,
            )
    if not out.is_file() or out.stat().st_size < MIN_VALID_OUTPUT_BYTES:
        raise RuntimeError("YouTube preview mux produced no output")
    return out
def _local_file_content_type(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".ts":
        return "video/mp2t"
    if suf == ".mp4":
        return "video/mp4"
    return _guess_content_type(str(path))
def _open_local_file_proxy(
    path: Path,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    size = path.stat().st_size
    start = 0
    end = size - 1
    status = 200
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if m:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            else:
                end = min(start + 8 * _UPSTREAM_CHUNK_BYTES, size - 1)
            status = 206
    if start >= size:
        start = 0
        end = min(size - 1, start)
    length = max(0, end - start + 1)
    hdrs = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-cache",
    }
    if status == 206:
        hdrs["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _generate():
        with open(path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(_UPSTREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return _generate, _local_file_content_type(path), hdrs, status, lambda: None
def _open_memory_bytes_proxy(
    data: bytes,
    content_type: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Range-aware proxy for in-memory cached segments (206 + Accept-Ranges)."""
    size = len(data)
    start = 0
    end = size - 1
    status = 200
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if m:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            else:
                end = min(start + 8 * _UPSTREAM_CHUNK_BYTES, size - 1)
            status = 206
    if start >= size:
        start = 0
        end = min(size - 1, start)
    length = max(0, end - start + 1)
    hdrs = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "public, max-age=3600",
    }
    if status == 206:
        hdrs["Content-Range"] = f"bytes {start}-{end}/{size}"
    slice_data = data[start : start + length]

    def _once() -> object:
        yield slice_data

    return _once, content_type, hdrs, status, lambda: None

def _range_satisfiable(data: bytes, range_header: Optional[str]) -> bool:
    """True when *range_header* (bytes=START-END) can be served from *data*.

    The prefetch cache holds only the first ~8s of a VOD (a few MB). A seek
    past the cached window must NOT be served truncated bytes — fall through
    to the upstream proxy. Open-ended or absent ranges are always servable.
    """
    if not range_header:
        return True
    m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
    if not m:
        return False
    start = int(m.group(1))
    return start < len(data)

def _bytes_response_for_range(
    data: bytes,
    range_header: Optional[str],
) -> Tuple[bytes, dict, int]:
    """Slice buffered bytes for Range requests (206 + Content-Range)."""
    size = len(data)
    if not range_header:
        return (
            data,
            {
                "Accept-Ranges": "bytes",
                "Content-Length": str(size),
                "Cache-Control": "public, max-age=3600",
            },
            200,
        )
    m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
    if not m:
        return data, {"Accept-Ranges": "bytes", "Content-Length": str(size)}, 200
    start = int(m.group(1))
    end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
    if start >= size:
        start = max(0, size - min(256 * 1024, size))
        end = size - 1
    if end < start:
        end = start
    body = data[start : end + 1]
    return (
        body,
        {
            "Accept-Ranges": "bytes",
            "Content-Length": str(len(body)),
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Cache-Control": "public, max-age=3600",
        },
        206,
    )
def open_progressive_proxy(
    session_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Return (chunk_generator, content_type, response_headers, status, cleanup)."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.kind != "progressive":
        raise ValueError("Preview session is not progressive")
    # Warmed head cache: serve ftyp+moov+opening media from disk (moov on
    # multi-hour VODs is 8+ MB — the dominant canplay cost after a warm).
    if session.platform == "YouTube":
        spliced = _try_prog_head_proxy(session, range_header)
        if spliced is not None:
            return spliced
    # cached full-VOD mux shortcut. The session was originally HLS
    # (window-HLS) but a full mux finished in the background; flipping kind
    # to progressive + setting cached_progressive_path is the bridge. Serve
    # the local MP4 directly so the browser can do native byte-range seeks.
    cached_path = getattr(session, "cached_progressive_path", None)
    if cached_path:
        p = Path(cached_path)
        if p.is_file() and p.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
            return _open_local_file_proxy(p, range_header)
    if _youtube_entry_needs_mux(session):
        from services.youtube_diag import log as yt_log

        ready = _youtube_mux_file_if_ready(session)
        if ready:
            return _open_local_file_proxy(ready, range_header)
        if session.mux_status == "pending":
            # A 503 with no reason in the log cost an hour on 2026-10-31: the
            # client retried into a status nobody was clearing. Name the state.
            logger.info(
                "preview stream 503: mux pending session=%s h=%s map=%s audio=%s",
                session_id[:8],
                session_active_height(session),
                session.variant_muxed,
                bool(session.preview_audio_url),
            )
            raise PreviewMuxPending("YouTube preview mux in progress")
        try:
            mux_path = _ensure_youtube_preview_mux(session, fast=True)
            yt_log.info(
                "preview muxed dash session=%s height=%s bytes=%d",
                session_id[:8],
                session_active_height(session),
                mux_path.stat().st_size,
            )
            return _open_local_file_proxy(mux_path, range_header)
        except Exception as exc:
            fallback = _best_muxed_variant_url(session)
            if fallback:
                yt_log.warning(
                    "preview dash mux failed session=%s (%s) — falling back to muxed tier",
                    session_id[:8],
                    exc,
                )
                session.entry_url = fallback
                session.allowed_hosts.update(_hosts_for_url(fallback))
            elif _recover_youtube_progressive_session(session):
                if session.kind == "hls":
                    raise StalePreviewUrls(
                        "YouTube preview switched to HLS — reload preview",
                    )
                if not _youtube_entry_needs_mux(session):
                    pass  # fall through to direct upstream proxy
                else:
                    try:
                        mux_path = _ensure_youtube_preview_mux(session)
                        yt_log.info(
                            "preview muxed dash (recovered) session=%s height=%s bytes=%d",
                            session_id[:8],
                            session_active_height(session),
                            mux_path.stat().st_size,
                        )
                        return _open_local_file_proxy(mux_path, range_header)
                    except Exception:
                        raise exc
            else:
                raise
    upstream = session.entry_url
    prefer_h = 0
    if session.variant_entries and session.entry_url:
        for height, url in session.variant_entries:
            if url == session.entry_url and height > 0:
                prefer_h = height
                break
    try:
        resp = _open_upstream_stream(session, upstream, range_header)
    except Exception as first_exc:
        if session.platform != "YouTube":
            raise
        logger.debug(
            "progressive proxy refresh after error session=%s: %s",
            session_id[:8],
            first_exc,
        )
        _refresh_youtube_preview_urls(session, prefer_height=prefer_h or 720)
        upstream = session.entry_url
        resp = _open_upstream_stream(session, upstream, range_header)
    if resp.status_code in (403, 404, 410) and session.platform == "YouTube":
        resp.close()
        _refresh_youtube_preview_urls(session, prefer_height=prefer_h or 720)
        upstream = session.entry_url
        resp = _open_upstream_stream(session, upstream, range_header)
    ctype, hdrs, status = _upstream_response_meta(resp, upstream, range_header)

    def _close_upstream() -> None:
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)

    def _generate():
        from services.preview.hls import (
            _UPSTREAM_SEGMENT_DEADLINE_SEC,
            _iter_upstream_bounded,
        )

        try:
            # Wall-clock watchdog — same stall bound as segment fetches.
            for chunk in _iter_upstream_bounded(
                resp, _UPSTREAM_SEGMENT_DEADLINE_SEC, upstream[:80]
            ):
                if chunk:
                    yield chunk
        finally:
            _close_upstream()

    return _generate, ctype, hdrs, status, _close_upstream
def _note_proxied_segment(
    session: "PreviewSession",
    session_id: str,
    path: str,
    *,
    started: float,
    ttfb: Optional[float] = None,
    total_bytes: Optional[int] = None,
    extra: str = "",
) -> None:
    """One PREVIEW_TIMING line per segment the BROWSER asked for.

    Why this exists (measured 2026-11-05, gate rep): the player's segment requests come
    through `open_segment_proxy`, and that function logged NOTHING - every one of the
    61 `event=segment_serve` lines in a gate run came from `hls._note_seg`, a different
    caller. So a server-side stall on the path the player actually uses was invisible:
    a 20 s hold arm froze twice while the log showed playlists refreshing normally.

    `path=` is one of the same buckets the hls path prints (prefetch / memory / upstream),
    plus `via=session_proxy` so a rep can tell the two proxies apart. ttfb/body split is
    only carried by the streamed branch - the memory branches have no body wait.
    """
    try:
        from services.preview_timing import log_preview_timing

        now = time.monotonic()
        parts = [f"path={path} via=session_proxy"]
        if ttfb is not None:
            parts.append(f"ttfb_ms={int((ttfb - started) * 1000)}")
            parts.append(f"body_ms={int((now - ttfb) * 1000)}")
        if total_bytes is not None:
            parts.append(f"bytes={total_bytes}")
        if extra:
            parts.append(extra)
        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="segment_serve",
            server_ms=(now - started) * 1000.0,
            session_id=session_id or "",
            detail=" ".join(parts),
        )
    except Exception:  # noqa: BLE001 - timing must never fail a request that succeeded
        logger.debug("session: swallowed in a best-effort path", exc_info=True)


def open_segment_proxy(
    session_id: str,
    upstream_url: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Stream a segment/init/key through the preview proxy (Range-aware)."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    _seg_t0 = time.monotonic()

    # Instant-preview prefetch: the first ~8s segments of the 5 newest VODs
    # per (channel, platform) are stored byte-identical to upstream in the
    # cross-session prefetch cache. Serve them here (the segment-proxy path is
    # the one the browser actually hits for rangeable CDN media). Only when the
    # requested byte range is satisfiable from the cached bytes; a seek past the
    # cached window falls through to the normal upstream proxy so a mid-VOD seek
    # never serves truncated/wrong bytes.
    from services.prefetch_cache import lookup_prefetched_segment

    prefetched = lookup_prefetched_segment(session, upstream_url)
    if prefetched is not None and _range_satisfiable(prefetched, range_header):
        # Same one-line-per-session evidence as the playlist/segment proxy paths
        # (helper lives in hls.py; local import keeps the existing module order).
        try:
            from services.preview.hls import _log_prefetch_hit

            _log_prefetch_hit(session, "stream-segment")
        except Exception:  # noqa: BLE001 - logging must never break playback
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        _note_proxied_segment(
            session, session_id, "prefetch", started=_seg_t0, total_bytes=len(prefetched)
        )
        return _open_memory_bytes_proxy(
            prefetched,
            _guess_content_type(upstream_url),
            range_header,
        )

    cached = _read_cache(session, upstream_url)
    if cached is not None:
        _note_proxied_segment(
            session, session_id, "memory", started=_seg_t0, total_bytes=len(cached)
        )
        return _open_memory_bytes_proxy(
            cached,
            _guess_content_type(upstream_url),
            range_header,
        )

    resp = _open_upstream_stream(session, upstream_url, range_header)
    ctype, hdrs, status = _upstream_response_meta(resp, upstream_url, range_header)

    def _close_upstream() -> None:
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)

    def _generate() -> object:
        from services.preview.hls import (
            _UPSTREAM_SEGMENT_DEADLINE_SEC,
            _iter_upstream_bounded,
        )

        buf = bytearray()
        ttfb: Optional[float] = None
        sent = 0
        completed = False
        try:
            # Wall-clock watchdog: 0 B/s upstream (stalled usher/CDN) aborts
            # after 15s instead of pinning a PREVIEW_EXECUTOR worker for the
            # whole 3600s libcurl low-speed window (see hls._iter_upstream_bounded).
            for chunk in _iter_upstream_bounded(
                resp, _UPSTREAM_SEGMENT_DEADLINE_SEC, upstream_url[:80]
            ):
                if not chunk:
                    continue
                if ttfb is None:
                    ttfb = time.monotonic()
                sent += len(chunk)
                if range_header is None and len(buf) + len(chunk) <= MAX_SEGMENT_BYTES:
                    buf.extend(chunk)
                yield chunk
            completed = True
        finally:
            _close_upstream()
            # One line per streamed segment, written even when the client hung up
            # early: `body_ms` far above `ttfb_ms` is a stalled upstream, and a
            # generator that never ran (ttfb is None) is a client that gave up
            # before the first byte - both were invisible before this line.
            _note_proxied_segment(
                session,
                session_id,
                "upstream",
                started=_seg_t0,
                ttfb=ttfb,
                total_bytes=sent,
                extra=f"status={status}"
                + ("" if ttfb is not None else " no_first_byte=1")
                # A body that stopped early (upstream deadline, reset, client
                # hangup) used to log exactly like a complete one: `status=200
                # bytes=102400` for a 1 MB segment. The line exists to catch a
                # stalled body, so the truncated case must name itself.
                + ("" if completed else " aborted=1"),
            )
            if range_header is None and buf and not _is_playlist_url(upstream_url):
                _write_cache(session, upstream_url, bytes(buf))

    return _generate, ctype, hdrs, status, _close_upstream
def _merge_youtube_session_cookies(headers: dict, vod_url: str) -> dict:
    """googlevideo needs the same Cookie/visitor session as InnerTube used to sign URLs."""
    out = dict(headers)
    if out.get("Cookie"):
        return out
    try:
        from services.youtube_innertube import extract_video_id
        from services.youtube_session import youtube_session_from_settings

        vid = extract_video_id(vod_url)
        sess = youtube_session_from_settings(video_id=vid)
        if sess.cookie_header:
            out["Cookie"] = sess.cookie_header
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return out
def _youtube_preview_is_anonymous() -> bool:
    """True when this preview's YouTube resolve runs with NO user auth.

    Mirrors youtube_session_from_values / apply_ytdlp_cookie_opts: user auth
    = manual cookies file, browser cookies (settings or cached auto-auth
    export), POT/tokens file, or bridge cookies. Anonymous = the
    bootstrap-only jar. conservative direction — if in doubt we
    call it anonymous, so an authenticated session can only be *under*
    -allowed (360p), never over-allowed past policy.
    """
    from services.ytdlp_hls import _youtube_manual_auth_configured

    if _youtube_manual_auth_configured():
        return False
    try:
        from services.youtube_auth import find_fresh_cookie_cache

        path = find_fresh_cookie_cache()
        if path and not Path(path).name.startswith("yt_anon_"):
            return False
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return True


def _youtube_info_is_dash_only_progressive(info: dict) -> bool:
    """True when preview would route video-only DASH through mux (fragile path)."""
    from services.youtube_innertube import _dedupe_youtube_formats

    merged = _dedupe_youtube_formats(info.get("formats") or [])
    if _deduped_hls_variants({"formats": merged}):
        return False
    video_heights = [f for f in merged if int(f.get("height") or 0) > 0]
    if len(video_heights) < 2 or not _formats_are_dash_https(video_heights):
        return False
    if _deduped_progressive_variants({"formats": merged}):
        return False
    return True
def _reextract_youtube_for_preview(full_url: str) -> dict:
    """Bust cache and re-extract — merged InnerTube (HLS-first) then full yt-dlp."""
    from services.ytdlp_hls import (
        cached_extract_info,
        invalidate_youtube_extract_cache,
        youtube_preview_ytdl_opts,
    )
    from services.youtube_innertube import innertube_extract_info

    invalidate_youtube_extract_cache(full_url)
    try:
        from deps import settings_mgr

        cookies = settings_mgr.get().youtube_cookies_file or None
    except Exception:
        cookies = None
    opts = youtube_preview_ytdl_opts(full_url, cookies_file=cookies)
    session = opts.get("_youtube_session")
    from services.youtube_innertube import (
        _collect_merged_innertube_info,
        extract_video_id,
    )

    vid = extract_video_id(full_url)

    # RACE the two InnerTube paths; do not order them.
    #
    # Measured 2026-10-12 on cold clicks (this box, live server):
    #   innertube_extract_info          828 ms when it hits, ~5,500 ms when it
    #                                   misses (this call site does NOT pass
    #                                   preview_fast, so it has no 2 s cap)
    #   _collect_merged_innertube_info  7,100-10,250 ms, 7-8 formats
    #
    # Both sequential orders were measured and both lose:
    #   merged first  -> 6,285-7,101 ms on every click, even the ones the fast
    #                    path can answer in 828 ms;
    #   fast first    -> 23,844-24,531 ms whenever the fast path misses, because
    #                    the 5.5 s miss is paid BEFORE the 12 s walk starts.
    # Running both at once and returning whichever produces a playable stream
    # first is never worse than either order and is the best of both.
    #
    # as_completed yields in completion order, so the first PLAYABLE result
    # wins; a DASH-only result is skipped rather than returned.
    #
    # The race is bounded by the legs' own internal budgets, not by a deadline
    # here: _collect_merged_innertube_info enforces a wall-clock deadline and
    # innertube_extract_info has its own, so the loop cannot wait forever.
    # shutdown(wait=False, cancel_futures=True) ABANDONS the losing leg — it
    # does not cancel work already in flight, and an exception it raises later
    # is swallowed by the future. That is deliberate (the codebase uses the
    # same shape in ytdlp_hls), but it is not cancellation, and this comment
    # should not be read as claiming it is.
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _playable(candidate: Optional[dict]) -> bool:
        return bool(candidate) and not _youtube_info_is_dash_only_progressive(candidate)

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        legs = [
            pool.submit(
                innertube_extract_info,
                full_url,
                session=session,
                allow_session_refresh=True,
                source="user",
            )
        ]
        if vid:
            # source='user': this is the on-demand preview the user is
            # watching. It draws from the USER reserve, which background work
            # structurally cannot spend, and is never paced or made to wait on
            # a budget.
            legs.append(
                pool.submit(_collect_merged_innertube_info, vid, session, 12.0, "user")
            )
        for leg in as_completed(legs):
            try:
                # Formal bound only: `as_completed` yields futures that are
                # already done, so this cannot wait meaningfully today - but an
                # unbounded `.result()` is a wedge BY FORM, and this path has no
                # reason to be the one exception in the preview code.
                candidate = leg.result(timeout=1.0)
            except Exception as exc:  # one leg failing must not kill the race
                logger.debug("preview innertube race leg failed: %s", exc)
                continue
            if _playable(candidate):
                return candidate
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    working = dict(opts)
    working.pop("_preview_fast", None)
    working["socket_timeout"] = 15
    return cached_extract_info(full_url, working)
def _recover_youtube_progressive_session(session: PreviewSession) -> bool:
    """Re-resolve after DASH mux failure — may switch to HLS or muxed tiers."""
    if session.platform != "YouTube":
        return False
    old_kind = session.kind
    old_needs_mux = _youtube_entry_needs_mux(session)
    try:
        from services.ytdlp_hls import invalidate_youtube_extract_cache

        invalidate_youtube_extract_cache(session.vod_url)
        _reextract_youtube_for_preview(session.vod_url)
    except Exception as exc:
        logger.debug("youtube progressive recover re-extract failed: %s", exc)
    _refresh_youtube_preview_urls(session)
    session.http_headers = _merge_youtube_session_cookies(
        session.http_headers,
        session.vod_url,
    )
    return (
        session.kind != old_kind
        or _best_muxed_variant_url(session) is not None
        or (old_needs_mux and not _youtube_entry_needs_mux(session))
    )
def _youtube_has_cookies() -> bool:
    """True when the cookie store holds a youtube session.

    Read from the store rather than a settings flag: the flag says the bridge
    is enabled, not that a session exists. ``platforms: {}`` with
    ``installed: true`` is the documented trap; this asks the question that
    actually decides whether the auth ladder is worth waiting for.
    """
    try:
        from services import cookie_store

        return bool(cookie_store.counts().get("youtube"))
    except Exception:  # noqa: BLE001 - a broken store means "no cookies"
        return False


def _youtube_ladder_size(info: dict) -> int:
    """Distinct video heights in an extract result (0 when there are none)."""
    heights = {int(f.get("height") or 0) for f in (info.get("formats") or [])}
    heights.discard(0)
    return len(heights)


# A DASH-only answer cannot be played without the local window-HLS mux, and the
# mux is the whole remaining gap against the owner's 3 s: measured 2026-11-01,
# `wait_mux 1831 -> mux_ready 8242 ms`, i.e. the ffmpeg remux costs more than the
# budget on its own. The SAME video has an HLS master one player request away
# (measured: VISIONOS 1 389 ms / IOS 2 733 ms answer hlsManifestUrl for a video
# whose muxed progressive URL 403s), so when the resolve lands on a DASH-only
# answer the honest move is to wait a moment for that playlist instead of
# paying 8 s to manufacture one locally.
#
# The wait is bounded: an HLS answer that has not arrived in this window is not
# worth the click, and falling back to the mux is what happens today anyway.
_ANON_HLS_LATE_WAIT_SEC = 1.2

# EARLY ACCEPT. The anonymous InnerTube probe and the yt-dlp chain are the same
# question asked of two different doors, and they used to run one after the
# other: a 2.0 s solo window for the probe, then the chain from scratch.
# Measured on this box 2026-11-01 (cold, never-previewed video): probe alone
# 2 688 ms and USABLE, chain 5 125-9 172 ms, and the same click against the live
# API took 6 921 / 10 906 ms to resolve - with a 32 953 / 39 563 ms sample when
# YouTube decided to grind. The client blocks on the resolve before it attaches
# the player (src/App.tsx:2219), so all of it is the click.
#
# So the chain starts at `_ANON_PROBE_HEAD_START_SEC` ALONGSIDE the probe, and
# this is how long the click is willing to wait for whichever answer can play
# first. Past it, the chain is taken as before - the budget never fails a
# resolve, it only stops one from being spent on the slower door.
_ANON_PROBE_EARLY_ACCEPT_SEC = 2.8
# The chain gets its own workers: it is the long leg (seconds), and sharing the
# anonymous probe's pool would let two cold clicks queue the probe behind it.
_PREVIEW_CHAIN_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="preview-chain"
)


def _anon_answer_is_playable(info: Optional[dict]) -> bool:
    """True when the anonymous answer is not DASH-only and its URL SERVES.

    The one-byte range read is the same evidence gate §117 gave the
    progressive-first path (measured 47 ms): it decides "googlevideo answers
    403 for this URL" with a proof instead of a guess, and a network blip
    counts as serving so doubt never turns into "this preview cannot work".
    """
    if not info or _youtube_info_is_dash_only_progressive(info):
        return False
    url = ""
    for fmt in info.get("formats") or []:
        if fmt.get("url") and int(fmt.get("height") or 0) > 0:
            url = fmt["url"]
            break
    if not url:
        return False
    try:
        from services.youtube_innertube import anon_answer_serves_bytes

        return bool(
            anon_answer_serves_bytes(
                {"formats": [{"url": url, "acodec": "mp4a", "vcodec": "avc1"}]}
            )
        )
    except Exception:  # noqa: BLE001 - unproven counts as serving
        return True


def _first_playable_answer(
    chain_fut,
    anon_fut,
    deadline: float,
    vid: Optional[str],
    anon_declined: Optional[dict] = None,
):
    """Return whichever of the two answers can play first, chain last.

    Returns the chain's dict, or the anonymous dict when it lands and serves
    inside ``deadline``. Raises only the chain's own exception - which is what
    the caller's failure handling (negative cache, warm kickoff) expects.

    ``anon_declined`` is an anonymous answer the ladder rule already set aside
    (cookies imported, a single rung): it may NOT win early - that would spend
    the chain's ladder for nothing - but it is what the budget falls back to.
    """
    while True:
        if chain_fut.done():
            return chain_fut.result()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if anon_declined is None and anon_fut is not None and anon_fut.done():
            try:
                late = anon_fut.result()
            except Exception:  # noqa: BLE001 - a failed probe is just a miss
                late = None
            if late is not None and _anon_answer_is_playable(late):
                logger.info(
                    "preview resolve: anonymous answer accepted while the chain "
                    "was still running vid=%s",
                    (vid or "")[:40],
                )
                return late
        time.sleep(min(0.025, remaining))
    # The budget is spent and the chain has not answered: an anonymous answer
    # that PLAYS now beats a ladder that may never land. The ladder is one
    # POST /quality away, and a preview's job is the first frame.
    if anon_declined is not None and _anon_answer_is_playable(anon_declined):
        return anon_declined
    if anon_fut is not None:
        try:
            late = anon_fut.result(timeout=0)
        except Exception:  # noqa: BLE001
            late = None
        if late is not None and _anon_answer_is_playable(late):
            logger.info(
                "preview resolve: chain outran the budget, anonymous answer "
                "taken vid=%s", (vid or "")[:40],
            )
            return late
    return chain_fut.result()


def _prefer_anon_hls_over_the_mux(
    info: dict,
    anon_fut,
    vid,
    full_url: str,
) -> dict:
    """Swap a DASH-only resolve for the HLS answer when one is obtainable.

    Returns ``info`` unchanged for every answer that is not DASH-only, and for
    an HLS answer that arrives inside ``_ANON_HLS_LATE_WAIT_SEC``. Never raises:
    this runs on the click's own thread, and a failed upgrade must cost nothing
    but the wait it already spent.
    """
    if not info or not _youtube_info_is_dash_only_progressive(info):
        return info
    try:
        from services.youtube_innertube import (
            _info_carries_hls_master,
            innertube_extract_anon_preview,
        )

        anon = None
        if anon_fut is not None:
            try:
                anon = anon_fut.result(timeout=_ANON_HLS_LATE_WAIT_SEC)
            except Exception:
                anon = None
        # No probe in flight (the bulk warm path skips the head start, and a
        # warm snapshot is exactly what makes the NEXT click instant): ask for
        # one here, so the snapshot carries a playlist instead of a mux.
        if anon is None:
            anon = innertube_extract_anon_preview(full_url, read_timeout=4.0)
        if anon and _info_carries_hls_master(anon):
            logger.info(
                "youtube resolve: DASH-only answer replaced by the HLS master for %s",
                (vid or full_url)[:40],
            )
            return anon
    except Exception as exc:  # noqa: BLE001 - the upgrade is best-effort
        logger.debug("anon HLS upgrade skipped for %s: %s", vid, exc)
    return info


def _extract_youtube_preview_info(
    full_url: str, *, warm_light: bool = False, priority: str = "interactive"
) -> dict:
    """Cached YouTube resolve — InnerTube multi-client, then yt-dlp fallback.

    ``warm_light=True`` (bulk warm) runs the InnerTube fast pass only — the
    yt-dlp lock and retry chain are reserved for real user clicks.

    prefer_height <= 360 first tries the anonymous InnerTube ladder
    (_ANON_360P_ORDER: ANDROID, then legacy ANDROID_VR — no cookies/POT/visitor_data).
    The muxed progressive 360p
    URL it returns is publicly fetchable and survives YouTube bot-gate better
    than the auth-required WEB client. Falls through to the full auth chain
    only if anonymous fails.
    """
    # Anonymous-first for 360p preview — avoids the 30s IP rate-limit on the
    # auth path. The fallback below still uses cookies/POT if the user has them.
    try:
        from services.youtube_innertube import (
            extract_video_id,
            innertube_extract_anon_preview,
        )
        vid = extract_video_id(full_url)
    except Exception:
        vid = None
    anon_fut = None
    # Read the gate ONCE, at the top: it decides how long the anonymous probe may
    # hold this click (below) and whether the auth chain can possibly succeed
    # (after the anon block). Guarded YouTube previews are a GUARANTEED loss, and
    # the owner's requirement is verbatim "para de fazer timeout. fail fast ou
    # sucesso" - so the click must not sit in a spinner waiting out a freeze.
    from services.yt_gate import youtube_gate_active

    _gate_armed = youtube_gate_active()
    _resolve_started = time.monotonic()
    anon_declined: Optional[dict] = None
    if vid and not warm_light:
        # Staggered hedge: the anonymous probe gets a short solo window (its
        # healthy path lands in <1s — common case starts no chain and burns no
        # cookie quota). If it hasn't won by then, the full chain starts
        # alongside; a late anon win is still honored if the chain fails.
        # HLS-for-VOD first, muxed 360p second (both token-free). The 360p
        # ladder alone answers DASH-only videos with a URL YouTube 403s, which
        # is what put them on the window-HLS ffmpeg mux (24 969 ms to seg0,
        # measured 2026-11-01). The HLS answer is a playlist attach instead.
        anon_fut = _ANON_PROBE_EXECUTOR.submit(
            innertube_extract_anon_preview, full_url, read_timeout=3.0
        )
        try:
            # With the gate armed this probe is the LAST chance a preview has, so
            # it still runs - but it may not spend the click's whole budget
            # proving a guaranteed loss. A healthy anonymous answer lands in
            # ~150 ms; 0.8 s is ~5x that. Measured 2026-10-26: the armed-path
            # failure was open_ms 4,356 / click->fail 4,695 ms, almost all of it
            # this head start.
            _anon_wait = min(_ANON_PROBE_HEAD_START_SEC, 0.8) if _gate_armed else _ANON_PROBE_HEAD_START_SEC
            anon_info = anon_fut.result(timeout=_anon_wait)
        except FuturesTimeoutError:
            anon_info = None
            logger.debug("anonymous 360p slow for %s — hedging with full chain", vid)
        except Exception:
            anon_fut = None
            anon_info = None
        if anon_info and not _youtube_info_is_dash_only_progressive(anon_info):
            # The anonymous ladder answers ONE muxed 360 rung. That is the
            # whole point for a user with no cookies (it is ~150ms and survives
            # the bot-gate), but for a user WITH cookies it throws the ladder
            # away: the preview then has no 480 head tier and no 1080 engaged
            # tier to mux, because its only variant is a progressive 360.
            # Measured 2026-10-20: with cookies imported
            # (youtube_authenticated: true) a preview still came back
            # extract_source=innertube_anonymous_360p, kind=progressive,
            # variant_heights=[360]. So accept a single-rung anonymous answer
            # only when there are no cookies to lose.
            if _youtube_has_cookies() and _youtube_ladder_size(anon_info) < 2:
                # Declined for the ladder, but KEPT: if the chain has not
                # answered inside `_ANON_PROBE_EARLY_ACCEPT_SEC`, an answer that
                # plays beats a ladder that has not arrived (measured 2026-11-01:
                # this same chain ground for 32 953 / 39 563 ms on a cold click
                # while the anonymous answer had been ready for seconds).
                logger.debug(
                    "anonymous 360p gave a single rung for %s - cookies are "
                    "present, waiting for the auth chain's full ladder",
                    vid,
                )
                anon_declined = anon_info
            else:
                return anon_info
        if anon_fut is None:
            # Anonymous path failed — fall through to the full chain. It races
            # InnerTube with po_token/visitor_data + yt-dlp and succeeds on videos
            # where the bare anonymous ladder is bot-gated (LOGIN_REQUIRED); a hard fail-fast
            # here 500'd every click on those videos even though the full chain
            # resolves them in ~3s.
            logger.debug("anonymous 360p miss for %s - falling through to full chain", vid)
    # A YouTube bot-gate (innertube LOGIN_REQUIRED) is the upstream TELLING us the
    # auth chain is frozen - that is what armed the freeze. Measured 2026-10-26 on
    # the live app: a click under an armed gate spent 31,976 / 38,075 / 23,370 ms
    # inside this function before raising "YouTube preview unavailable for this
    # video". py-spy during that window put the stack in
    # _youtube_extract_preview_with_retries -> _try_innertube_info ->
    # innertube_extract_info -> _race_profiles -> _governor_pace with the main
    # thread IDLE, so the time was not session.py compute and no amount of local
    # tuning moves it. Reading the gate verdict is cheaper and more honest than
    # waiting the freeze out: it answers in ~1 ms.
    #
    # Placement matters and is deliberate: this sits AFTER the anonymous 360p
    # head start, because that ladder is documented to survive the bot-gate
    # (see "~150ms and survives the bot-gate" above) and a working anon answer
    # has already returned by here. Only the AUTH CHAIN - the part the gate
    # actually describes - is skipped, which is why this does not reintroduce
    # the "hard fail-fast 500'd every click" regression noted below.
    from services.yt_gate import youtube_gate_active

    if _gate_armed:
        logger.info(
            "preview resolve skipped: YouTube gate armed (LOGIN_REQUIRED) vid=%s",
            (vid or full_url)[:40],
        )
        raise RuntimeError("YouTube preview unavailable for this video")
    from deps import settings_mgr
    from services.ytdlp_hls import cached_extract_info, youtube_preview_ytdl_opts

    cookies = settings_mgr.get().youtube_cookies_file or None
    opts = youtube_preview_ytdl_opts(full_url, cookies_file=cookies)
    if warm_light:
        opts["_warm_light"] = True
    # Race the chain against the anonymous probe when both are in flight; the
    # first answer that can PLAY wins (`_first_playable_answer`). The bulk warm
    # keeps the plain synchronous call: it has no user waiting and must not
    # start a chain the fast pass was designed to skip.
    _chain_fut = None
    if anon_fut is not None and not warm_light:
        _chain_fut = _PREVIEW_CHAIN_EXECUTOR.submit(
            cached_extract_info, full_url, dict(opts), priority=priority
        )
    try:
        if _chain_fut is not None:
            info = _first_playable_answer(
                _chain_fut,
                anon_fut,
                _resolve_started + _ANON_PROBE_EARLY_ACCEPT_SEC,
                vid,
                anon_declined,
            )
            if anon_declined is not None and info is anon_declined:
                logger.info(
                    "preview resolve: anonymous single-rung answer taken inside "
                    "the %.1fs budget vid=%s (the full ladder stays one "
                    "POST /quality away)",
                    _ANON_PROBE_EARLY_ACCEPT_SEC,
                    (vid or "")[:40],
                )
        else:
            info = cached_extract_info(full_url, opts, priority=priority)
    except Exception:
        if anon_fut is not None:
            try:
                # Chain failed fast (e.g. yt-dlp lock held by a warm storm) —
                # give the in-flight anon probe a bounded moment to land.
                late = anon_fut.result(timeout=2.0)
            except Exception:
                late = None
            if late and not _youtube_info_is_dash_only_progressive(late):
                logger.info("anonymous 360p late win for %s after chain failure", vid)
                return late
        # Turn THIS failure into the next click's instant start. Measured
        # 2026-10-20 on the live app: a background warm resolved the exact video
        # a click had just failed on (extract ok ... formats=6
        # heights=[144,240,360,480,720,1080]) seconds later, but the click had
        # no snapshot for it, so the follow-up click paid the whole chain again
        # - 27 s to the same 503 - and the log line was
        # "preview snapshot MISS vid=... h=480 pending_warm=False". Asking for
        # the warm here means the SECOND click hits the snapshot instead of the
        # bot wall, which is the only way a walled video ever becomes usable.
        try:
            from services.preview.warm import kickoff_youtube_warm

            kickoff_youtube_warm(full_url, cookies_file=cookies, prefer_height=360)
        except Exception:  # noqa: BLE001 - a warm must never mask the real error
            logger.debug("post-failure warm kickoff skipped for %s", vid, exc_info=True)
        raise
    return _prefer_anon_hls_over_the_mux(info, anon_fut, vid, full_url)
def _deduped_hls_variants(info: dict) -> List[dict]:
    formats = info.get("formats") or []
    hls = [
        f
        for f in formats
        if f.get("protocol") in ("m3u8", "m3u8_native", "m3u8_ffmpeg") and f.get("url")
    ]
    hls.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
    seen_heights: set[int] = set()
    out: List[dict] = []
    for fmt in hls:
        height = int(fmt.get("height") or 0)
        if height and height in seen_heights:
            continue
        if height:
            seen_heights.add(height)
        out.append(fmt)
    return out
def _is_muxed_format(fmt: dict) -> bool:
    """True when format carries both audio and video (not DASH video-only or SABR)."""
    url = (fmt.get("url") or "").strip()
    if url:
        from services.youtube_innertube import _is_sabr_stream_url

        if _is_sabr_stream_url(url):
            return False
    fid = (fmt.get("format_id") or "").lower()
    if fid == "hls-master":
        return True
    if fid == "abr-muxed":
        return False  # SABR — never progressive preview
    ac = fmt.get("acodec")
    vc = fmt.get("vcodec")
    if ac in ("none", None) or vc in ("none", None):
        return False
    return True
def _looks_like_direct_mp4_file(fmt: dict) -> bool:
    """True for plain https/http MP4/MOV files even when codec metadata is missing.

    Twitch clip formats from yt-dlp come through without vcodec/acodec, but the
    URLs are direct progressive MP4s. This keeps them in the progressive pool
    while staying conservative enough to avoid treating YouTube DASH video-only
    MP4s as muxed previews.
    """
    proto = (fmt.get("protocol") or "").lower()
    ext = (fmt.get("ext") or "").lower()
    if proto and proto not in ("https", "http"):
        return False
    if ext not in ("mp4", "m4v", "mov"):
        return False
    url = (fmt.get("url") or "").lower()
    if ".m3u8" in url or "/manifest" in url or ".mpd" in url:
        return False
    # Only trust codec-less MP4s for Twitch clip CDNs.
    if "twitch.tv" not in url and "cloudfront.net" not in url:
        return False
    return True
def _deduped_progressive_variants(info: dict) -> List[dict]:
    """Pick distinct heights from yt-dlp's progressive (direct MP4) formats.

    Twitch clips return a flat list of MP4 URLs in ``protocol=https`` (or
    no protocol) with heights like 360/480/720/1080 and separate ``portrait-*``
    variants. We keep one entry per height (the highest-bitrate representative).
    """
    formats = info.get("formats") or []
    progressive: list[dict] = []
    for f in formats:
        url = f.get("url") or ""
        if not url:
            continue
        proto = (f.get("protocol") or "").lower()
        ext = (f.get("ext") or "").lower()
        # Accept anything that is plainly a direct file (not HLS/DASH).
        if proto in (
            "m3u8",
            "m3u8_native",
            "m3u8_ffmpeg",
            "http_dash_segments",
            "dash",
            "http_dash",
        ):
            continue
        if proto and proto not in ("https", "http"):
            # Unknown streaming protocol — skip to stay safe.
            if "dash" in proto or "m3u" in proto:
                continue
        # A PLAYLIST IS NOT A FILE (§114). The auth extract's HLS formats carry
        # no `protocol` at all, so the checks above let them through and a
        # session was built with kind=progressive whose playback_url served
        # `application/vnd.apple.mpegurl` (2 896 bytes) into a <video>: two 1 KB
        # reads, then a permanent stall - measured on the owner's instance
        # 2026-10-31, card arm 10 988 ms with no media. The body, not the label,
        # is what the player gets, so the URL shape decides.
        if _is_playlist_url(url):
            continue
        if ext and ext not in ("mp4", "m4v", "mov", "webm"):
            continue
        # Twitch clips also ship vertical ``portrait-*`` renditions — prefer landscape.
        fid = (f.get("format_id") or "").lower()
        if fid.startswith("portrait"):
            continue
        if not _is_muxed_format(f) and not _looks_like_direct_mp4_file(f):
            continue
        progressive.append(f)

    progressive.sort(
        key=lambda f: (
            int(f.get("height") or 0),
            float(f.get("tbr") or 0) or float(f.get("vbr") or 0) or 0.0,
        ),
        reverse=True,
    )
    seen_heights: set[int] = set()
    seen_urls: set[str] = set()
    out: List[dict] = []
    for fmt in progressive:
        height = int(fmt.get("height") or 0)
        url = fmt.get("url") or ""
        if height in seen_heights:
            continue
        if url in seen_urls:
            continue
        seen_heights.add(height)
        seen_urls.add(url)
        out.append(fmt)
    return out
def _youtube_muxed_progressive_for_long_explore(
    vod_url: str,
    prefer_height: int,
    *,
    yt_info: Optional[dict] = None,
) -> Optional[Tuple[str, List[dict], dict]]:
    """Fresh muxed URL for long-VOD explore — accepts sole low tier (360p) for byte-range seek."""
    from services.youtube_innertube import _dedupe_youtube_formats

    def _pick_from_info(info: dict) -> Optional[Tuple[str, List[dict], dict]]:
        _resolve_youtube_preview_audio(info)
        merged = _dedupe_youtube_formats(info.get("formats") or [])
        muxed = _deduped_progressive_variants({"formats": merged})
        if not muxed:
            return None
        prog_urls = [(int(v.get("height") or 0), v.get("url") or "") for v in muxed]
        prog_url = _pick_variant_by_height(prog_urls, prefer_height) or (
            muxed[0].get("url") or ""
        )
        if not prog_url:
            return None
        out_info = dict(info)
        picked = next((f for f in muxed if f.get("url") == prog_url), muxed[0])
        if picked.get("http_headers"):
            out_info["http_headers"] = {
                **(out_info.get("http_headers") or {}),
                **picked["http_headers"],
            }
        return prog_url, muxed, out_info

    if yt_info:
        picked = _pick_from_info(yt_info)
        if picked:
            return picked
    try:
        info = _reextract_youtube_for_preview(vod_url)
    except Exception as exc:
        logger.debug("long explore muxed re-extract: %s", exc)
        return None
    return _pick_from_info(info)
def _warm_upstream_connection(session: PreviewSession) -> None:
    """Open and discard a 1 KB range against the session's entry URL.

    Measured 2026-10-31 on a real progressive preview (card, this box): the
    FIRST range request cost 3 058 ms and the next 64 KB cost 99 ms. The cost is
    the connection (DNS + QUIC/TLS + first-byte), not the payload, and it lands
    squarely inside the click's 3 s budget. Running it in the background the
    moment the session knows its URL moves it off the critical path - the
    player's own first read then finds the path already established.
    """
    url = getattr(session, "entry_url", "") or ""
    if not url.startswith("http"):
        return
    # Live sessions carry the PAGE url in entry_url (twitch.tv/<channel>), so a
    # warm there would fetch HTML and buy nothing. Only media endpoints count.
    lowered = url.lower()
    if not any(
        marker in lowered
        for marker in ("googlevideo.com", ".m3u8", "/hls/", "usher", ".mp4")
    ):
        return
    try:
        resp = _open_upstream_stream(session, url, "bytes=0-1023")
        try:
            resp.read(1024)
        finally:
            resp.close()
    except Exception as exc:  # noqa: BLE001 - a warm must never fail a preview
        logger.debug("upstream connection warm failed session=%s: %s",
                     session.session_id[:8], exc)


def _kick_upstream_connection_warm(session: PreviewSession) -> None:
    """Fire `_warm_upstream_connection` off the request thread, once per session."""
    if getattr(session, "_upstream_warmed", False):
        return
    session._upstream_warmed = True

    def _run() -> None:
        _warm_upstream_connection(session)

    try:
        from deps import WARM_EXECUTOR

        WARM_EXECUTOR.submit(_run)
    except Exception:  # noqa: BLE001 - degrade to a plain thread, never to a stall
        threading.Thread(target=_run, name="preview-upstream-warm", daemon=True).start()


def _apply_muxed_progressive_session(
    session: PreviewSession,
    prog_url: str,
    prog_formats: List[dict],
    prog_info: dict,
    prefer_height: int,
) -> None:
    """Switch session from window-HLS/DASH to native progressive playback."""
    session.kind = "progressive"
    session.dash_window_hls = False
    session.custom_master = None
    session.master_url = f"/api/preview/hls/{session.session_id}/master.m3u8"
    session.entry_url = prog_url
    session.variant_entries = [
        (int(fmt.get("height") or 0), fmt.get("url") or "")
        for fmt in prog_formats
        if int(fmt.get("height") or 0) > 0 and fmt.get("url")
    ]
    session.variant_muxed = {
        int(fmt.get("height") or 0): True
        for fmt in prog_formats
        if int(fmt.get("height") or 0) > 0
    }
    session.preview_audio_url = _resolve_youtube_preview_audio(prog_info)
    if prog_info.get("http_headers"):
        session.http_headers = _merge_youtube_session_cookies(
            prog_info.get("http_headers") or session.http_headers,
            session.vod_url,
        )
    for _height, upstream in session.variant_entries:
        session.allowed_hosts.update(_hosts_for_url(upstream))
    session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    _clear_youtube_window_hls_cache(session)
    _clear_youtube_mux_cache(session)
    _stash_youtube_preview_formats(
        session,
        prog_formats,
        prog_info,
        prefer_height,
        session.entry_url,
    )
    _clear_preview_url_caches(session)
    session.mux_status = "ready"
    session.mux_error = None
    _kick_upstream_connection_warm(session)
def _url_looks_like_master(url: str) -> bool:
    lower = url.lower()
    return "master" in lower or "multivariant" in lower
def _pick_variant_by_height(
    entries: List[Tuple[int, str]], prefer_height: int
) -> Optional[str]:
    if not entries:
        return None
    by_height = sorted(entries, key=lambda t: t[0])
    for height, url in by_height:
        if height == prefer_height:
            return url
    at_or_below = [
        entry for entry in by_height if entry[0] and entry[0] <= prefer_height
    ]
    if at_or_below:
        return at_or_below[-1][1]
    return by_height[0][1]
def _build_synthetic_master_playlist(
    session: PreviewSession, variants: List[dict]
) -> str:
    audio_fmt = None
    if session.platform == "YouTube":
        try:
            info = _extract_youtube_preview_info(session.vod_url, None)
            audio_fmt = info.get("_preview_audio_format")
        except Exception:
            audio_fmt = None
        if audio_fmt or any(
            f.get("acodec") in ("none", None)
            for f in variants
            if int(f.get("height") or 0) > 0
        ):
            return _build_youtube_synthetic_hls_master(session, variants, audio_fmt)
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    # EXTRACT ORDER — do NOT sort or reorder.
    #
    # Measured 2026-10-14, A/B over 10 browser reps with one harness:
    #   highest-first (extract order) -> median 2.74 s, 4/10 <= 3 s
    #   lowest-first  (reordered)     -> median 8.23 s, 1/10 <= 3 s
    # hls.js 1.6.2 sorts levels by bitrate internally and starts on the lowest
    # one regardless of listing order, so reordering does not move the start
    # level; it moved the WARM's target instead and cost 3x. That experiment was
    # reverted, and `tests/test_master_lowest_first.py` pins the revert.
    #
    # 2026-10-28 (§54) tried the same idea from the other side — order the
    # preferred rung first so the warm's `entry_url` matches the opening level.
    # It was reverted unmeasured, for the reason above plus one more: the warm
    # must follow the player (`_prewarm_open_rung_url` = lowest level), not the
    # other way round. An order change that makes the player open a rung it
    # would not otherwise choose is a product decision, not a warm fix.
    for fmt in variants:
        height = int(fmt.get("height") or 0)
        if not height:
            continue
        width = int(fmt.get("width") or 0)
        if not width:
            width = int(height * 16 / 9)
        bandwidth = (
            int((fmt.get("tbr") or 0) * 1000)
            or int((fmt.get("vbr") or 0) * 1000)
            or 1_000_000
        )
        upstream = fmt.get("url") or ""
        session.allowed_hosts.update(_hosts_for_url(upstream))
        lines.append(
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={width}x{height}"
        )
        lines.append(_proxy_url(session, upstream))
    return "\n".join(lines) + "\n"
def _build_youtube_synthetic_hls_master(
    session: PreviewSession,
    variants: List[dict],
    audio_fmt: Optional[dict] = None,
) -> str:
    """HLS master from direct googlevideo URLs + optional separate audio (IOS DASH)."""
    group = "yt-audio"
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    video_variants = [
        f for f in variants if int(f.get("height") or 0) > 0 and f.get("url")
    ]
    needs_audio = audio_fmt and any(
        f.get("acodec") in ("none", None) for f in video_variants
    )
    if needs_audio and audio_fmt:
        audio_url = audio_fmt.get("url") or ""
        if audio_url:
            session.allowed_hosts.update(_hosts_for_url(audio_url))
            lines.append(
                f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{group}",NAME="main",'
                f'DEFAULT=YES,AUTOSELECT=YES,URI="{_proxy_url(session, audio_url)}"'
            )
    for fmt in video_variants:
        height = int(fmt.get("height") or 0)
        width = int(fmt.get("width") or 0) or int(height * 16 / 9)
        bandwidth = int((fmt.get("tbr") or 0) * 1000) or 1_000_000
        upstream = fmt.get("url") or ""
        session.allowed_hosts.update(_hosts_for_url(upstream))
        muxed = fmt.get("acodec") not in ("none", None)
        codecs = "avc1.4d401e,mp4a.40.2" if muxed else "avc1.4d401e"
        audio_attr = "" if muxed or not needs_audio else f',AUDIO="{group}"'
        lines.append(
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={width}x{height},"
            f'CODECS="{codecs}"{audio_attr}'
        )
        lines.append(_proxy_url(session, upstream))
    return "\n".join(lines) + "\n"
def _session_crop_span_sec(session: PreviewSession) -> float:
    return max(0.0, float(session.crop_end) - float(session.crop_start))
def session_trim_timeline(session: PreviewSession) -> bool:
    """Clip-relative 0-based timeline — only short trim window-HLS, not full-VOD explore."""
    return bool(
        getattr(session, "dash_window_hls", False)
        and _session_crop_span_sec(session) <= WINDOW_HLS_SHORT_VOD_MAX_SEC
    )
def _youtube_is_dash_separate_audio(
    formats: List[dict],
    yt_info: Optional[dict],
) -> bool:
    """True when YouTube only offers separate video+audio googlevideo HTTPS (no muxed tier)."""
    if not yt_info:
        return False
    _resolve_youtube_preview_audio(yt_info)
    audio_fmt = yt_info.get("_preview_audio_format")
    if not audio_fmt or not audio_fmt.get("url"):
        return False
    video_fmts = [f for f in formats if int(f.get("height") or 0) > 0]
    if not video_fmts or not _formats_are_dash_https(video_fmts):
        return False
    return any(f.get("acodec") in ("none", None) for f in video_fmts)
def _youtube_needs_dash_window_hls(
    formats: List[dict],
    yt_info: Optional[dict],
    *,
    crop_span_sec: float = WINDOW_HLS_SHORT_VOD_MAX_SEC,
) -> bool:
    """DASH-only — local ffmpeg HLS mux (short trim or long explore when synthetic MP4 fails).

    crop_span gate removed for long VOD — synthetic DASH master is not hls.js-playable.
    Window HLS initial chunk is 8s; frontend must not block session open on seg0 poll.
    """
    if not _youtube_is_dash_separate_audio(formats, yt_info):
        return False
    return True
def _apply_live_preview_master(
    session: PreviewSession,
    video_url: str,
    audio_url: Optional[str],
    height: int,
) -> None:
    """Point a live preview at a SMALL rendition (+ its audio) instead of the DVR manifest.

    A live preview's first frame is a DECODE event, not a byte event. Measured
    on this box 2026-10-30 against @gaules/live: the DVR manifest served
    1080p60 and the popup burned 5 247-9 150 ms between the first appended
    fragment and the first painted frame, while the 360p rendition's fragment
    is 376 KB / 244 ms and decodes trivially. YouTube signs one m3u8 per
    quality and they are video-only, so the audio comes beside it as an
    ``#EXT-X-MEDIA`` group — the same shape this module already builds for
    YouTube VOD DASH previews.
    """
    group = "live-audio"
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    if audio_url:
        session.allowed_hosts.update(_hosts_for_url(audio_url))
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{group}",NAME="main",'
            f'DEFAULT=YES,AUTOSELECT=YES,URI="{_proxy_url(session, audio_url)}"'
        )
    session.allowed_hosts.update(_hosts_for_url(video_url))
    h = int(height or 0)
    w = int(round(h * 16 / 9)) if h else 0
    res = f",RESOLUTION={w}x{h}" if h else ""
    audio_attr = f',AUDIO="{group}"' if audio_url else ""
    codecs = "avc1.4d401e,mp4a.40.2" if audio_url else "avc1.4d401e"
    lines.append(
        f'#EXT-X-STREAM-INF:BANDWIDTH=1200000{res},CODECS="{codecs}"{audio_attr}'
    )
    lines.append(_proxy_url(session, video_url))
    session.custom_master = "\n".join(lines) + "\n"
    session.variant_entries = [(h, video_url)]
    session.variant_muxed = {h: not audio_url}
    session.preview_audio_url = audio_url or None
    session.entry_url = video_url
    logger.info(
        "live preview master id=%s height=%s audio=%s",
        session.session_id[:8],
        h or "?",
        "yes" if audio_url else "no",
    )


def _apply_youtube_custom_master(
    session: PreviewSession,
    variant_formats: List[dict],
    yt_info: Optional[dict],
) -> None:
    if _youtube_needs_dash_window_hls(
        variant_formats,
        yt_info,
        crop_span_sec=_session_crop_span_sec(session),
    ):
        session.dash_window_hls = True
        session.resource_map = {
            k: v
            for k, v in session.resource_map.items()
            if not k.startswith(WINDOW_HLS_MARKER)
        }
        session.custom_master = _build_youtube_window_hls_master(session)
        return
    session.dash_window_hls = False
    # synthetic master points hls.js at raw googlevideo MP4 — not playable.
    if len(session.variant_entries) >= 2 and not _youtube_is_dash_separate_audio(
        variant_formats,
        yt_info,
    ):
        session.custom_master = _build_synthetic_master_playlist(
            session, variant_formats
        )
    else:
        session.custom_master = None
def _build_youtube_window_hls_master(session: PreviewSession) -> str:
    """Two-variant master: the small (instant) tier first, the engaged tier second.

    HLS.js picks index 0 on attach - that is the whole point of listing the
    small tier first (measured 2026-10-14: loading 1080p first cost 5.04s to
    loadedmetadata because the first segment *is* the whole 2s chunk at that
    bitrate). The engaged tier is listed second and is only selected when the
    player asks for it (see LivePlayerPopup: fullscreen / enlarged).
    """
    low = _pick_mux_height(session, fast=True) or 720
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        _window_hls_variant_line(session.session_id, low, WINDOW_HLS_PLAYLIST_RESOURCE),
    ]
    hd = _window_hls_hd_height(session)
    if hd > low:
        lines.append(
            _window_hls_variant_line(
                session.session_id, hd, WINDOW_HLS_HD_PLAYLIST_RESOURCE
            )
        )
    return "\n".join(lines) + "\n"


# Measured on real YouTube VODs (2026-10-20): 480p ~1.47 Mbps, 1080p ~6.4 Mbps.
# BANDWIDTH is what hls.js uses to rank levels; a too-low value makes ABR think
# the HD tier is nearly free and pick it on a small panel.
_VARIANT_BANDWIDTH = {360: 745_000, 480: 1_465_000, 720: 3_419_000, 1080: 6_396_000}


def _window_hls_variant_line(session_id: str, height: int, resource_id: str) -> str:
    width = int(height * 16 / 9)
    bandwidth = _VARIANT_BANDWIDTH.get(height, max(height * 3000, 500_000))
    return (
        f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={width}x{height}\n"
        f"/api/preview/hls/{session_id}/resource?id={resource_id}"
    )


def _window_hls_dir(session: PreviewSession) -> Path:
    return session.cache_dir / "window_hls"


def _window_hls_hd_dir(session: PreviewSession) -> Path:
    """Engaged (high) tier - same window bounds, different height."""
    return session.cache_dir / "window_hls_hd"


def _window_hls_hd_height(session: PreviewSession) -> int:
    """Highest available height at or below the engaged ceiling (0 = none)."""
    heights = sorted({h for h, url in session.variant_entries if h > 0 and url})
    if not heights:
        return 0
    at_or_below = [h for h in heights if h <= WINDOW_HLS_HD_TARGET_HEIGHT]
    return at_or_below[-1] if at_or_below else heights[-1]


def _window_hls_hd_ready(session: PreviewSession) -> bool:
    """True once the engaged tier has segments on disk to serve."""
    out_dir = _window_hls_hd_dir(session)
    if not out_dir.is_dir():
        return False
    if USE_FMP4 and any(out_dir.glob("seg_[0-9][0-9][0-9].m4s")):
        return True
    return any(out_dir.glob("seg_[0-9][0-9][0-9].ts"))


def _window_hls_hd_segments(session: PreviewSession) -> List[Path]:
    out_dir = _window_hls_hd_dir(session)
    if not out_dir.is_dir():
        return []
    if USE_FMP4:
        m4s = sorted(out_dir.glob("seg_[0-9][0-9][0-9].m4s"))
        if m4s:
            return m4s
    return sorted(out_dir.glob("seg_[0-9][0-9][0-9].ts"))
def _window_hls_playlist_path(session: PreviewSession) -> Path:
    """Path to the locally muxed window HLS playlist (window.m3u8)."""
    return _window_hls_dir(session) / "window.m3u8"
def _window_hls_segment_path(session: PreviewSession, index: int) -> Path:
    """Path to a single muxed segment index (seg_NNN.ts or seg_NNN.m4s when fMP4)."""
    out_dir = _window_hls_dir(session)
    if USE_FMP4 and (out_dir / f"seg_{index:03d}.m4s").is_file():
        return out_dir / f"seg_{index:03d}.m4s"
    return out_dir / f"seg_{index:03d}.ts"
def _window_hls_existing_segments(session: PreviewSession) -> List[Path]:
    """Return sorted seg_NNN.ts (or .m4s when fMP4) files on disk (empty until mux starts)."""
    out_dir = _window_hls_dir(session)
    if not out_dir.is_dir():
        return []
    if USE_FMP4:
        m4s = sorted(out_dir.glob("seg_[0-9][0-9][0-9].m4s"))
        if m4s:
            return m4s
    return sorted(out_dir.glob("seg_[0-9][0-9][0-9].ts"))
def _window_hls_seg0_ready(session: PreviewSession) -> bool:
    """True when at least one muxed segment is on disk — first-playback ready."""
    seg0 = _window_hls_segment_path(session, 0)
    if seg0.is_file() and seg0.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        return True
    return False
def _window_hls_mux_start_marker(session: PreviewSession) -> Path:
    return _window_hls_dir(session) / ".mux_start"
def _window_hls_seg0_matches_bounds(session: PreviewSession) -> bool:
    """Seg0 on disk belongs to the session's current window_hls_mux_start (not a stale seek)."""
    if not _window_hls_seg0_ready(session):
        return False
    marker = _window_hls_mux_start_marker(session)
    if not marker.is_file():
        return float(getattr(session, "window_hls_mux_start", 0.0) or 0) < 0.01
    try:
        stamped = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return abs(stamped - float(getattr(session, "window_hls_mux_start", 0.0) or 0)) < 0.01
def _stamp_window_hls_mux_start(session: PreviewSession, start_sec: float) -> None:
    try:
        _window_hls_mux_start_marker(session).write_text(
            f"{float(start_sec):.3f}",
            encoding="utf-8",
        )
    except OSError:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
def _window_hls_playlist_complete(session: PreviewSession) -> bool:
    """True when window.m3u8 contains the EXT-X-ENDLIST tag (mux finished)."""
    playlist = _window_hls_playlist_path(session)
    if not playlist.is_file():
        return False
    try:
        text = playlist.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "#EXT-X-ENDLIST" in text
def _window_hls_all_segments_done(
    session: PreviewSession,
    expected: Optional[int] = None,
) -> bool:
    """True when the muxed window has produced every contiguous segment up to *expected*.

    If *expected* is None we accept "all on-disk segments are non-empty" as done
    (handles the case where crop_end clamps the segment count below the playlist's
    declared target duration).
    """
    segs = _window_hls_existing_segments(session)
    if not segs:
        return False
    if expected is not None:
        if len(segs) < expected:
            return False
        # ensure final gap from playlist to disk is full and contiguous
        try:
            last_index = int(segs[-1].stem.split("_", 1)[1])
        except (IndexError, ValueError):
            return False
        if last_index + 1 < expected:
            return False
    return all(seg.stat().st_size >= MIN_VALID_OUTPUT_BYTES for seg in segs)
def _clear_youtube_window_hls_cache(session: PreviewSession) -> None:
    try:
        for out_dir in (_window_hls_dir(session), _window_hls_hd_dir(session)):
            if not out_dir.is_dir():
                continue
            for child in out_dir.iterdir():
                try:
                    if child.is_file():
                        child.unlink()
                    elif child.is_dir():
                        import shutil

                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    continue
    except OSError:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
def _enforce_window_hls_cache_budget(
    session: PreviewSession,
) -> None:
    """Evict LRU window-HLS segments when total cache exceeds budget (default 500 MB)."""
    out_dir = _window_hls_dir(session)
    if not out_dir.is_dir():
        return
    # The glob must match the extension the WRITER emits. USE_FMP4 is on by
    # default and _window_hls_segment_path emits .m4s, so a .ts-only glob
    # matched nothing, the early return below fired on its second line, and
    # this 500 MB budget never evicted a single byte on a default box -
    # unbounded growth behind a guard that could not fail. Both extensions
    # are matched because USE_FMP4 is an env knob a box can flip mid-life.
    segs = [
        p
        for p in out_dir.glob("seg_[0-9][0-9][0-9].*")
        if p.suffix in (".ts", ".m4s") and p.is_file()
    ]
    if not segs:
        return
    total = sum(s.stat().st_size for s in segs if s.is_file())
    max_bytes = WINDOW_HLS_CACHE_MB * 1024 * 1024
    if total <= max_bytes:
        return
    segs.sort(key=lambda s: s.stat().st_mtime)
    for s in segs:
        if total <= max_bytes:
            break
        try:
            sz = s.stat().st_size
            s.unlink()
            total -= sz
            logger.debug(
                "window-HLS evicted %s (%d bytes), cache now %d MB",
                s.name,
                sz,
                total // (1024 * 1024),
            )
        except OSError:
            continue
def _window_hls_seek_chunk_sec(session: PreviewSession) -> float:
    """Seek remux window — wider on long VODs to cut remux frequency."""
    dur = float(session.vod_duration or 0)
    if dur >= WINDOW_HLS_LONG_VOD_MIN_SEC:
        return WINDOW_HLS_MUX_CHUNK_LONG_SEC
    return WINDOW_HLS_MUX_CHUNK_SEC
def _window_hls_mux_bounds(
    session: PreviewSession,
    *,
    around_sec: Optional[float] = None,
) -> Tuple[float, float]:
    """Return [start, end) seconds to mux — capped chunk inside crop trim."""
    crop_lo = max(0.0, float(session.crop_start))
    crop_hi = max(crop_lo + 0.5, float(session.crop_end))
    chunk = (
        _window_hls_seek_chunk_sec(session)
        if around_sec is not None
        else WINDOW_HLS_INITIAL_CHUNK_SEC
    )
    if around_sec is not None:
        pos = max(crop_lo, min(float(around_sec), crop_hi - 0.1))
        # put the target near the start of the chunk (one segment in)
        # instead of in the middle. This makes the first buffered segment start
        # close to the seek target, so the explicit currentTime seek lands on a
        # keyframe and the user does not see pre-target content while the decoder
        # catches up. The rest of the chunk still provides enough runway for
        # playback.
        start = max(crop_lo, pos - WINDOW_HLS_SEGMENT_SEC)
        end = min(crop_hi, start + chunk)
        if end - start < min(chunk, crop_hi - crop_lo):
            start = max(crop_lo, end - chunk)
        return start, end
    span = crop_hi - crop_lo
    if span <= WINDOW_HLS_SHORT_VOD_MAX_SEC:
        return crop_lo, crop_hi
    end = min(crop_hi, crop_lo + chunk)
    return crop_lo, end
def _init_window_hls_mux_bounds(session: PreviewSession) -> None:
    start, end = _window_hls_mux_bounds(session)
    session.window_hls_mux_start = start
    session.window_hls_mux_end = end
def _position_in_window_hls_mux(session: PreviewSession, position_sec: float) -> bool:
    if getattr(session, "window_hls_mux_end", 0.0) <= getattr(session, "window_hls_mux_start", 0.0):
        return False
    span = getattr(session, "window_hls_mux_end", 0.0) - getattr(session, "window_hls_mux_start", 0.0)
    # keep a one-segment safety margin, but never eat the whole short
    # initial chunk (e.g. 3 s) — cap margin at 25 % of the current window.
    margin = min(WINDOW_HLS_SEGMENT_SEC, max(0.5, span * 0.25))
    return (
        getattr(session, "window_hls_mux_start", 0.0) - margin
        <= float(position_sec)
        < getattr(session, "window_hls_mux_end", 0.0) - margin
    )
def _window_hls_bytes_cached(session: PreviewSession, position_sec: float) -> int:
    """Bytes already on disk for a given position — used for seek detection.

    Returns the total bytes cached around *position_sec* within the active mux window.
    A non-zero return means the browser can range-seek without a new remux.
    """
    if not _window_hls_seg0_ready(session):
        return 0
    if not _position_in_window_hls_mux(session, position_sec):
        return 0
    total = 0
    for seg in _window_hls_existing_segments(session):
        try:
            total += seg.stat().st_size
        except OSError:
            continue
    return total
def youtube_window_hls_seek_remux(session_id: str, position_sec: float) -> bool:
    """Remux a fresh chunk around *position_sec* when outside the active window."""
    session = get_session(session_id)
    if not session or not getattr(session, "dash_window_hls", False):
        return False
    if _position_in_window_hls_mux(
        session, position_sec
    ) and _window_hls_seg0_matches_bounds(session):
        cached = _window_hls_bytes_cached(session, position_sec)
        if cached > 0:
            return False  # bytes already on disk — native range seek is instant
    start, end = _window_hls_mux_bounds(session, around_sec=position_sec)
    session.window_hls_mux_start = start
    session.window_hls_mux_end = end
    session.mux_status = "pending"
    session.mux_error = None
    height = _pick_mux_height(session, fast=True)
    _refresh_youtube_window_hls_urls(session, prefer_height=height)
    _clear_youtube_window_hls_cache(session)
    with _WINDOW_HLS_LOCK:
        _WINDOW_HLS_RUNNING.discard(session_id)
    schedule_youtube_window_hls_mux(session_id)
    return True
def _try_fallback_from_window_hls(
    session: PreviewSession, prefer_height: int = 720
) -> bool:
    """On window-HLS mux failure, switch to muxed HLS when InnerTube offers it."""
    if not getattr(session, "dash_window_hls", False) or session.platform != "YouTube":
        return False
    if _session_crop_span_sec(session) > WINDOW_HLS_SHORT_VOD_MAX_SEC:
        muxed = _youtube_muxed_progressive_for_long_explore(
            session.vod_url,
            prefer_height,
            yt_info=getattr(session, "explore_yt_info", None),
        )
        if muxed:
            prog_url, prog_formats, prog_info = muxed
            _apply_muxed_progressive_session(
                session,
                prog_url,
                prog_formats,
                prog_info,
                prefer_height,
            )
            logger.info(
                "window hls fallback to progressive session=%s",
                session.session_id[:8],
            )
            return True
    _invalidate_youtube_resolve_caches(session.vod_url, prefer_height)
    try:
        raw_entry, headers, _platform, variant_formats, kind, yt_info = (
            resolve_stream_info(
                session.vod_url,
                prefer_height=prefer_height,
                force_fresh=True,
            )
        )
    except Exception as exc:
        logger.debug(
            "window hls fallback resolve failed session=%s: %s",
            session.session_id[:8],
            exc,
        )
        return False
    if _youtube_needs_dash_window_hls(
        variant_formats,
        yt_info,
        crop_span_sec=_session_crop_span_sec(session),
    ):
        return False
    session.kind = kind
    session.entry_url = raw_entry
    session.http_headers = _merge_youtube_session_cookies(headers, session.vod_url)
    session.allowed_hosts = _hosts_for_url(raw_entry)
    session.variant_entries = [
        (int(fmt.get("height") or 0), fmt.get("url") or "")
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0 and fmt.get("url")
    ]
    session.variant_muxed = {
        int(fmt.get("height") or 0): fmt.get("acodec") not in ("none", None)
        for fmt in variant_formats
        if int(fmt.get("height") or 0) > 0
    }
    if kind == "progressive":
        # MEASURED 2026-10-31: the ladder's own synthesised format
        # ({"height": 360, "url": ...}) carries no `acodec`, so the map read
        # "not muxed" for a tier that IS a single muxed MP4 - and every
        # /stream.mp4 answered 503 PreviewMuxPending forever, because a
        # progressive session schedules no mux to clear the status. `kind`
        # "progressive" means the entry is an MP4 with its audio inside, so the
        # map is True by construction, not by a field the answer may omit.
        session.variant_muxed = {
            h: True for h in session.variant_muxed
        } or {max(1, int(prefer_height or 360)): True}
    session.preview_audio_url = _resolve_youtube_preview_audio(yt_info)
    session.dash_window_hls = False
    session.custom_master = None
    _clear_youtube_window_hls_cache(session)
    _clear_youtube_mux_cache(session)
    proxy_master_url: Optional[str] = None
    if kind == "progressive":
        proxy_master_url = f"/api/preview/hls/{session.session_id}/master.m3u8"
    session.master_url = proxy_master_url or raw_entry
    if kind == "hls":
        _apply_youtube_custom_master(session, variant_formats, yt_info)
        for _height, upstream in session.variant_entries:
            session.allowed_hosts.update(_hosts_for_url(upstream))
    if kind == "progressive":
        session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    elif session.custom_master and session.variant_entries:
        session.entry_url = (
            _pick_variant_by_height(
                session.variant_entries,
                prefer_height,
            )
            or session.variant_entries[0][1]
        )
        session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    elif kind == "hls" and not session.custom_master:
        session.entry_url = _resolve_preview_entry(session, raw_entry, prefer_height)
        session.allowed_hosts.update(_hosts_for_url(session.entry_url))
    _stash_youtube_preview_formats(
        session,
        variant_formats,
        yt_info,
        prefer_height,
        session.entry_url,
    )
    _clear_preview_url_caches(session)
    session.mux_status = "ready"
    session.mux_error = None
    logger.info(
        "window hls fallback to %s session=%s",
        kind,
        session.session_id[:8],
    )
    return True
def _ensure_youtube_window_hls_mux(session: PreviewSession) -> bool:
    """Background job — mux a capped chunk of the crop window to local HLS.

    Full ``crop_end`` stays on the session for trim UI; only
    ``window_hls_mux_start/end`` (capped chunk) are fetched/muxed per pass.
    Seek remux recenters the chunk via :func:`youtube_window_hls_seek_remux`.
    """
    from services.ytdlp_hls import (
        GooglevideoTruncatedBody,
        StaleGooglevideoUrl,
        _mux_dash_window_to_hls,
    )

    if not getattr(session, "dash_window_hls", False):
        return False
    out_dir = _window_hls_dir(session)
    if _window_hls_seg0_matches_bounds(session):
        _register_youtube_window_hls_resources(session)
        return True
    if _try_adopt_preflight_mux(session):
        _stamp_window_hls_mux_start(session, float(getattr(session, "window_hls_mux_start", 0.0) or 0))
        _register_youtube_window_hls_resources(session)
        return True
    out_dir.mkdir(parents=True, exist_ok=True)
    if getattr(session, "window_hls_mux_end", 0.0) <= getattr(session, "window_hls_mux_start", 0.0):
        _init_window_hls_mux_bounds(session)
    start = max(0.0, float(getattr(session, "window_hls_mux_start", 0.0)))
    end = max(start + 0.5, float(getattr(session, "window_hls_mux_end", 0.0)))
    height = _pick_mux_height(session, fast=True)
    _refresh_youtube_window_hls_urls(session, prefer_height=height)
    video_url = _variant_url_for_height(session, height) or session.entry_url
    audio_url = session.preview_audio_url or ""
    if not audio_url:
        raise RuntimeError("YouTube window HLS missing audio URL")
    if not video_url:
        raise RuntimeError("YouTube window HLS missing video URL")
    if not _hosts_for_url(video_url) & session.allowed_hosts:
        session.allowed_hosts.update(_hosts_for_url(video_url))
    if not _hosts_for_url(audio_url) & session.allowed_hosts:
        session.allowed_hosts.update(_hosts_for_url(audio_url))
    mux_hdrs = _merge_youtube_session_cookies(session.http_headers, session.vod_url)
    # Stale-URL recovery: a 403 from googlevideo means the signed URL expired —
    # retry ONLY with freshly re-extracted URLs, never the same URL twice. Two
    # re-extract cycles max; the progressive fallback below stays last resort.
    failed_urls: set = set()
    # PROVE THE URL BEFORE FFMPEG SPENDS AN ATTEMPT ON IT.
    #
    # The first mux attempt on a refused googlevideo URL is doomed (403 without a
    # solved `n`, 2026-10-31), and the price of learning that inside ffmpeg is a
    # full attempt PLUS the refresh cycle that follows it. Measured 2026-11-01 on
    # a DASH-only YouTube VOD: the session stayed `kind=hls` with nothing ready
    # for 3 109-11 609 ms before the fallback promoted it to the muxed
    # progressive that plays, and every one of those milliseconds is a card the
    # user stares at. One ranged GET settles it in 60-150 ms (cached per URL for
    # ten minutes, so the retry is free), and a refused tier goes straight to the
    # fallback instead of paying ffmpeg to discover it.
    try:
        from services.youtube_innertube import anon_answer_serves_bytes

        _url_serves = anon_answer_serves_bytes(
            {"formats": [{"url": video_url}], "http_headers": mux_hdrs}
        )
    except Exception:
        # Inconclusive is NOT a refusal: the mux keeps its attempt.
        _url_serves = True
    if not _url_serves:
        logger.info(
            "window hls url REFUSED before the first mux attempt session=%s - "
            "falling back instead of paying ffmpeg for the 403",
            session.session_id[:8],
        )
        if _try_fallback_from_window_hls(session, prefer_height=height):
            return True
    last_exc: Optional[Exception] = None
    for attempt in range(3):  # initial mux + up to 2 fresh-URL re-extract cycles
        if video_url in failed_urls or audio_url in failed_urls:
            # The re-extract handed back a URL we already know is expired —
            # re-extract again instead of burning the attempt on a dead URL.
            if attempt >= 2:
                break
            _refresh_youtube_window_hls_urls(session, prefer_height=height)
            refreshed_video = _variant_url_for_height(session, height) or session.entry_url
            refreshed_audio = session.preview_audio_url or audio_url
            # THE REFRESH HAS TO HAND BACK A DIFFERENT URL OR IT IS NOT A RETRY.
            # _refresh_youtube_window_hls_urls reads the resolve cache (a seek
            # must not pay a re-resolve), so after a 403 whose cause is NOT
            # staleness - a missing GVS PO token, measured 2026-10-31 - it
            # returns the identical URL and the next attempt pays a full mux
            # (two 403 round trips plus ffmpeg setup) to fail the same way.
            # Measured on the URL card: attempts 0/1/2 took the click from
            # mux_ready 1 495 -> 4 596 ms and the fallback that actually plays
            # then had to run after them. Same URL means the retry is spent, so
            # go straight to the fallback.
            if refreshed_video == video_url and refreshed_audio == audio_url:
                logger.info(
                    "window hls retry would reuse the same URL session=%s - "
                    "falling back instead of spending the attempts",
                    session.session_id[:8],
                )
                break
            video_url = refreshed_video
            audio_url = refreshed_audio
            mux_hdrs = _merge_youtube_session_cookies(
                session.http_headers,
                session.vod_url,
            )
            continue
        try:
            _mux_dash_window_to_hls(
                video_url,
                audio_url,
                str(out_dir),
                start_sec=start,
                end_sec=end,
                headers=mux_hdrs,
                video_fmt=getattr(session, "preview_video_fmt", None),
                audio_fmt=getattr(session, "preview_audio_fmt", None),
                vod_duration=float(session.vod_duration or 0),
                mux_timeout_sec=WINDOW_HLS_MUX_TIMEOUT_SEC,
            )
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "window hls mux attempt %d session=%s: %s",
                attempt,
                session.session_id[:8],
                exc,
                exc_info=True,
            )
            _clear_youtube_window_hls_cache(session)
            out_dir.mkdir(parents=True, exist_ok=True)
            failed_urls.update(u for u in (video_url, audio_url) if u)
            # MEASURED 2026-10-12 (user log 11:58:53 and two of my own runs):
            # a truncated BODY is a TRANSPORT failure, not a stale URL. Three
            # attempts re-extracted fresh URLs every time and each one truncated
            # identically on manifest.googlevideo.com ("truncated Range
            # 0-1048576: got 1915 expected 1048577"), while the SAME URLs served
            # 206 + 5.3 MB through the fallback seconds later. Re-extracting
            # cannot fix a transport, so stop after the first truncated attempt
            # and let the fallback - which is measured to work - take over.
            # TYPE, not message text: GooglevideoTruncatedBody subclasses
            # StaleGooglevideoUrl (ytdlp_hls.py:64), so the post-loop guard below
            # already classifies it - but saying so with a type makes the intent
            # explicit instead of a class-hierarchy accident, which is what a
            # code review of this hunk asked for.
            if isinstance(exc, GooglevideoTruncatedBody):
                logger.warning(
                    "window hls mux truncated body session=%s: the URL is not stale, "
                    "re-extracting cannot help — falling back now instead of "
                    "spending two more attempts on it",
                    session.session_id[:8],
                )
                break
            if attempt < 2:
                _refresh_youtube_window_hls_urls(session, prefer_height=height)
                retry_video = (
                    _variant_url_for_height(session, height) or session.entry_url
                )
                retry_audio = session.preview_audio_url or audio_url
                # See the same guard in the failed_urls branch above: the
                # refresh reads the resolve cache, so a 403 that is not
                # staleness (no GVS PO token, measured 2026-10-31) comes back
                # as the SAME URL. Spending an attempt on it costs a full mux
                # of two 403 round trips plus ffmpeg setup; the fallback that
                # actually plays is what the user is waiting for.
                if retry_video == video_url and retry_audio == audio_url:
                    logger.info(
                        "window hls retry would reuse the same URL session=%s - "
                        "falling back instead of spending the attempts",
                        session.session_id[:8],
                    )
                    break
                video_url = retry_video
                audio_url = retry_audio
                mux_hdrs = _merge_youtube_session_cookies(
                    session.http_headers,
                    session.vod_url,
                )
                continue
            break
    if last_exc is not None:
        _err = str(last_exc).lower()
        if (
            isinstance(last_exc, StaleGooglevideoUrl)
            or "403" in _err
            or "moov" in _err
            or "invalid data" in _err
        ):
            # moov/invalid-data = a corrupt local window file got muxed anyway;
            # one clean retry with freshly re-extracted URLs already ran above.
            if _try_fallback_from_window_hls(session, prefer_height=height):
                return True
        raise last_exc
    _stamp_window_hls_mux_start(session, start)
    _register_youtube_window_hls_resources(session)
    # The engaged tier is muxed in the background from HERE: the small tier is
    # already playable, so the user is watching while the 1080 window is built
    # against the same bounds. That is what makes the level switch instant.
    schedule_youtube_window_hls_hd_mux(session.session_id)
    return _window_hls_seg0_matches_bounds(session)
def schedule_youtube_window_hls_mux(session_id: str) -> None:
    """Idempotent — start (or join) the background window HLS mux thread."""
    with _WINDOW_HLS_LOCK:
        if session_id in _WINDOW_HLS_RUNNING:
            return
        _WINDOW_HLS_RUNNING.add(session_id)

    def _job() -> None:
        try:
            session = get_session(session_id)
            if not session or not getattr(session, "dash_window_hls", False):
                return
            if _window_hls_seg0_matches_bounds(session):
                session.mux_status = "ready"
                return
            session.mux_status = "pending"
            session.mux_error = None
            try:
                ok = _ensure_youtube_window_hls_mux(session)
                session.mux_status = "ready" if ok else "pending"
                if not ok and not session.mux_error:
                    session.mux_error = "window HLS mux produced no seg0"
                if ok and _window_hls_seg0_matches_bounds(session):
                    now = time.monotonic()
                    if getattr(session, "timing_seg0_mono", 0.0) <= 0:
                        session.timing_seg0_mono = now  # dynamic attr
                        from services.preview_timing import (
                            log_server_seg0_ready,
                            log_server_seek_seg0,
                        )

                        created = getattr(session, "timing_created_mono", 0.0) or now
                        if (
                            getattr(session, "timing_last_seek_mono", 0.0) > 0
                            and getattr(session, "timing_last_seek_mono", 0.0) >= created
                        ):
                            log_server_seek_seg0(
                                session,
                                since_seek_ms=(now - getattr(session, "timing_last_seek_mono", 0.0))
                                * 1000.0,
                                position_sec=getattr(session, "timing_last_seek_pos", 0.0),
                            )
                        else:
                            log_server_seg0_ready(
                                session,
                                since_create_ms=(now - created) * 1000.0,
                            )
            except Exception as exc:
                logger.warning(
                    "window hls mux exception session=%s: %s",
                    session_id[:8],
                    exc,
                    exc_info=True,
                )
                if _try_fallback_from_window_hls(
                    session,
                    prefer_height=session.prefer_height or 720,
                ):
                    return
                session.mux_status = "error"
                session.mux_error = str(exc)[:240]
                logger.warning(
                    "window hls mux failed session=%s: %s",
                    session_id[:8],
                    exc,
                )
        finally:
            with _WINDOW_HLS_LOCK:
                _WINDOW_HLS_RUNNING.discard(session_id)

    threading.Thread(
        target=lambda: _run_ffmpeg_in_session_ctx(session_id, _job),
        daemon=True,
        name=f"yt-window-hls-{session_id[:8]}",
    ).start()
def _is_youtube_window_hls_resource(upstream: str) -> bool:
    """True when *upstream* is a window HLS marker URL (resource_map entry)."""
    return bool(upstream) and upstream.startswith(WINDOW_HLS_MARKER)


def _ensure_youtube_window_hls_hd_mux(session: PreviewSession) -> bool:
    """Mux the engaged tier for the SAME window bounds as the small tier.

    Same `window_hls_mux_start/end` is the whole trick: identical bounds give
    identical segment boundaries, so hls.js can switch level mid-playback
    without a discontinuity. Single attempt - this runs in the background while
    the user is already watching the small tier, so a failure here must never
    surface as a playback error.
    """
    from services.ytdlp_hls import _mux_dash_window_to_hls

    if not getattr(session, "dash_window_hls", False):
        return False
    height = _window_hls_hd_height(session)
    low = _pick_mux_height(session, fast=True) or 720
    if height <= low:
        return False  # the ladder has no tier above the small one
    if _window_hls_hd_ready(session):
        _register_youtube_window_hls_hd_resources(session)
        return True
    start = max(0.0, float(getattr(session, "window_hls_mux_start", 0.0)))
    end = max(start + 0.5, float(getattr(session, "window_hls_mux_end", 0.0)))
    if end <= start:
        return False
    out_dir = _window_hls_hd_dir(session)
    out_dir.mkdir(parents=True, exist_ok=True)
    _refresh_youtube_window_hls_urls(session, prefer_height=height)
    video_url = _variant_url_for_height(session, height)
    audio_url = session.preview_audio_url or ""
    if not video_url or not audio_url:
        return False
    session.allowed_hosts.update(_hosts_for_url(video_url))
    session.allowed_hosts.update(_hosts_for_url(audio_url))
    _mux_dash_window_to_hls(
        video_url,
        audio_url,
        str(out_dir),
        start_sec=start,
        end_sec=end,
        headers=_merge_youtube_session_cookies(session.http_headers, session.vod_url),
        video_fmt=getattr(session, "preview_video_fmt", None),
        audio_fmt=getattr(session, "preview_audio_fmt", None),
        vod_duration=float(session.vod_duration or 0),
        mux_timeout_sec=WINDOW_HLS_MUX_TIMEOUT_SEC,
    )
    _register_youtube_window_hls_hd_resources(session)
    ready = _window_hls_hd_ready(session)
    if ready:
        logger.info(
            "window hls: engaged tier ready session=%s h=%d",
            session.session_id[:8],
            height,
        )
    return ready


_WINDOW_HLS_HD_RUNNING: set = set()


def schedule_youtube_window_hls_hd_mux(session_id: str) -> None:
    """Idempotent - start (or join) the engaged-tier mux thread."""
    with _WINDOW_HLS_LOCK:
        if session_id in _WINDOW_HLS_HD_RUNNING:
            return
        _WINDOW_HLS_HD_RUNNING.add(session_id)

    def _job() -> None:
        try:
            session = get_session(session_id)
            if not session:
                return
            _ensure_youtube_window_hls_hd_mux(session)
        except Exception:  # noqa: BLE001 - the small tier must keep playing
            logger.debug(
                "engaged tier mux failed session=%s", session_id[:8], exc_info=True
            )
        finally:
            with _WINDOW_HLS_LOCK:
                _WINDOW_HLS_HD_RUNNING.discard(session_id)

    threading.Thread(
        target=_job,
        daemon=True,
        name=f"yt-window-hls-hd-{session_id[:8]}",
    ).start()


def _register_youtube_window_hls_resources(session: PreviewSession) -> None:
    """Register the window-playlist and window-seg-NNN resource IDs in session.resource_map.

    Called after the mux job finishes; safe to call repeatedly (overwrites are
    idempotent). Re-registration after a mux reset lets old segment URLs fall
    off the resource_map so stale client fetches 404.
    """
    # drop any previous window-HLS entries — prevents stale segments from
    # resolving after a mux refresh / height change.
    session.resource_map = {
        k: v
        for k, v in session.resource_map.items()
        if not k.startswith(WINDOW_HLS_MARKER)
        and k != WINDOW_HLS_PLAYLIST_RESOURCE
        and not k.startswith(WINDOW_HLS_SEGMENT_RESOURCE_PREFIX)
    }
    session.resource_map[WINDOW_HLS_PLAYLIST_RESOURCE] = f"{WINDOW_HLS_MARKER}playlist"
    if USE_FMP4:
        # fMP4 init segment — served via ?id=window-init AND the literal
        # "init.mp4" URI the rebuilt media playlist's EXT-X-MAP references.
        session.resource_map[WINDOW_HLS_INIT_RESOURCE] = f"{WINDOW_HLS_MARKER}init.mp4"
        session.resource_map["init.mp4"] = f"{WINDOW_HLS_MARKER}init.mp4"
    for seg in _window_hls_existing_segments(session):
        try:
            idx = int(seg.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        rid = f"{WINDOW_HLS_SEGMENT_RESOURCE_PREFIX}{idx:03d}"
        ext = ".m4s" if USE_FMP4 else ".ts"
        session.resource_map[rid] = f"{WINDOW_HLS_MARKER}seg_{idx:03d}{ext}"
def _register_youtube_window_hls_hd_resources(session: PreviewSession) -> None:
    """Register the engaged-tier playlist / init / segment resource ids.

    Mirrors `_register_youtube_window_hls_resources` for the second tier. Kept
    separate on purpose: re-registering the small tier must not be able to
    invalidate an HD that is already muxed (and vice versa).
    """
    session.resource_map = {
        k: v
        for k, v in session.resource_map.items()
        if not k.startswith(WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX)
        and k not in (WINDOW_HLS_HD_PLAYLIST_RESOURCE, "window-hd-init")
    }
    session.resource_map[WINDOW_HLS_HD_PLAYLIST_RESOURCE] = f"{WINDOW_HLS_MARKER}hd/playlist"
    if USE_FMP4:
        session.resource_map["window-hd-init"] = f"{WINDOW_HLS_MARKER}hd/init.mp4"
    for seg in _window_hls_hd_segments(session):
        try:
            idx = int(seg.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        ext = ".m4s" if USE_FMP4 else ".ts"
        rid = f"{WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX}{idx:03d}"
        session.resource_map[rid] = f"{WINDOW_HLS_MARKER}hd/seg_{idx:03d}{ext}"


def _build_youtube_window_hls_media_playlist(
    session: PreviewSession, hd: bool = False
) -> bytes:
    """Build the window HLS media playlist on-the-fly from disk-state.

    Scans ``seg_*.ts`` (or ``seg_*.m4s`` when fMP4) files in the window_hls dir,
    registers each segment resource ID on the session, and emits an HLS playlist
    whose segment URLs point to
    ``/api/preview/hls/{sid}/resource?id=window-seg-NNN``.

    When ``USE_FMP4`` is enabled, the playlist is emitted as an HLS v7
    fMP4 playlist: an ``#EXT-X-MAP`` init reference plus whole-segment
    ``#EXTINF`` entries pointing at ``seg_NNN.m4s`` files. No LL-HLS
    ``#EXT-X-PART`` / ``#EXT-X-PRELOAD-HINT`` / ``SERVER-CONTROL`` tags are
    emitted — the muxer produces whole segments, not partials (removed in
    a6728b6: those tags advertised files and endpoints that don't exist).
    """
    base = f"/api/preview/hls/{session.session_id}/resource?id="
    segs = _window_hls_hd_segments(session) if hd else _window_hls_existing_segments(session)
    rid_prefix = (
        WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX if hd else WINDOW_HLS_SEGMENT_RESOURCE_PREFIX
    )
    init_rid = "window-hd-init" if hd else WINDOW_HLS_INIT_RESOURCE
    target_duration = max(int(WINDOW_HLS_SEGMENT_SEC) + 1, 5)
    if not segs:
        # mux not started — return a minimal valid playlist pointing at
        # the playlist resource itself so HLS.js polls without 404s.
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:9" if USE_FMP4 else "#EXT-X-VERSION:6",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]
        return "\n".join(lines).encode("utf-8") + b"\n"
    duration = max(1, int(WINDOW_HLS_SEGMENT_SEC))
    if USE_FMP4:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            # The small tier keeps the literal "init.mp4" id it has always
            # advertised (registered as an alias); the HD tier needs its own,
            # or it would be handed the 480 init segment.
            f"#EXT-X-MAP:URI=\"{base}window-hd-init\"" if hd else f"#EXT-X-MAP:URI=\"{base}init.mp4\"",
        ]
    else:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]
    for seg in segs:
        try:
            idx = int(seg.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        rid = f"{rid_prefix}{idx:03d}"
        if USE_FMP4:
            session.resource_map[rid] = f"{WINDOW_HLS_MARKER}seg_{idx:03d}.m4s"
        else:
            session.resource_map[rid] = f"{WINDOW_HLS_MARKER}seg_{idx:03d}.ts"
        lines.append(f"#EXTINF:{duration:.3f},")
        lines.append(f"{base}{rid}")
    if _window_hls_playlist_complete(session):
        lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")
def open_youtube_window_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve either the window-playlist or a window-seg-NNN resource."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not getattr(session, "dash_window_hls", False):
        raise ValueError("Not a window HLS preview session")
    if resource_id in (WINDOW_HLS_PLAYLIST_RESOURCE, WINDOW_HLS_HD_PLAYLIST_RESOURCE):
        hd = resource_id == WINDOW_HLS_HD_PLAYLIST_RESOURCE
        if hd:
            schedule_youtube_window_hls_hd_mux(session_id)
            if _window_hls_hd_ready(session):
                _register_youtube_window_hls_hd_resources(session)
                body = _build_youtube_window_hls_media_playlist(session, hd=True)
            else:
                # The engaged tier is not muxed yet. Hand back the SMALL
                # tier's playlist instead of an empty one: hls.js must keep
                # playing through the level change, and a playlist with no
                # segments is a hard error, not a graceful degrade.
                schedule_youtube_window_hls_mux(session_id)
                _register_youtube_window_hls_resources(session)
                body = _build_youtube_window_hls_media_playlist(session, hd=False)
        else:
            # make sure mux is running even if client beats the warm thread to it
            schedule_youtube_window_hls_mux(session_id)
            _register_youtube_window_hls_resources(session)
            body = _build_youtube_window_hls_media_playlist(session)
        generator, ctype, hdrs, status, cleanup = _open_memory_bytes_proxy(
            body,
            "application/vnd.apple.mpegurl",
            range_header,
        )
        return generator, ctype, hdrs, status, cleanup
    # The engaged tier's own init segment. It must be a distinct id: the small
    # tier's init.mp4 is a different byte stream (different resolution).
    if resource_id == "window-hd-init":
        hd_init = _window_hls_hd_dir(session) / "init.mp4"
        if not hd_init.is_file():
            schedule_youtube_window_hls_hd_mux(session_id)
            raise PreviewMuxPending("window HLS hd init.mp4 not ready")
        hd_gen, _hdc, hdh, hds, hdclean = _open_local_file_proxy(hd_init, range_header)
        return hd_gen, "video/mp4", hdh, hds, hdclean
    # fMP4 init segment (init.mp4) — served either via the window-init resource
    # id or the literal "init.mp4" URI referenced by the playlist's EXT-X-MAP.
    if resource_id == WINDOW_HLS_INIT_RESOURCE or resource_id == "init.mp4":
        init_path = _window_hls_dir(session) / "init.mp4"
        if not init_path.is_file():
            schedule_youtube_window_hls_mux(session_id)
            raise PreviewMuxPending("window HLS init.mp4 not ready")
        session.resource_map[WINDOW_HLS_INIT_RESOURCE] = f"{WINDOW_HLS_MARKER}init.mp4"
        init_gen, _init_ctype, init_hdrs, init_status, init_cleanup = _open_local_file_proxy(
            init_path, range_header
        )
        # fMP4 init segment — advertise as mp4 (iso.segment also acceptable).
        return init_gen, "video/mp4", init_hdrs, init_status, init_cleanup
    # --- engaged tier segment ------------------------------------------------
    # Same index, same [start, start+SEG] interval as the small tier: that
    # alignment is what makes the mid-playback switch gapless.
    if (resource_id or "").startswith(WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX):
        hm = re.match(
            rf"^{re.escape(WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX)}(\d+)$",
            resource_id,
        )
        if not hm:
            raise ValueError("Invalid HD window HLS segment resource id")
        hidx = int(hm.group(1))
        hd_path = _window_hls_hd_dir(session) / (
            f"seg_{hidx:03d}.m4s" if USE_FMP4 else f"seg_{hidx:03d}.ts"
        )
        if USE_FMP4 and not hd_path.is_file():
            fallback = _window_hls_hd_dir(session) / f"seg_{hidx:03d}.ts"
            if fallback.is_file():
                hd_path = fallback
        if not hd_path.is_file():
            schedule_youtube_window_hls_hd_mux(session_id)
            raise PreviewMuxPending(f"window HD segment seg_{hidx:03d} not ready")
        return _open_local_file_proxy(hd_path, range_header)
    # segment resource
    m = re.match(
        rf"^{re.escape(WINDOW_HLS_SEGMENT_RESOURCE_PREFIX)}(\d+)$", resource_id or ""
    )
    if not m:
        raise ValueError("Invalid window HLS segment resource id")
    idx = int(m.group(1))
    path = _window_hls_segment_path(session, idx)
    if not path.is_file():
        schedule_youtube_window_hls_mux(session_id)
        raise PreviewMuxPending(
            f"window HLS segment seg_{idx:03d}{'.m4s' if USE_FMP4 else '.ts'} not ready"
        )
    return _open_local_file_proxy(path, range_header)
def open_replay_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve a VOD-typed snapshot of the live session's archive media playlist.

    The archive playlist of an in-progress VOD has no #EXT-X-ENDLIST, so
    hls.js would run it in LIVE mode (duration=Infinity, live-sync yank). Each
    request re-fetches the archive media playlist upstream, rewrites segment
    URIs through the session proxy, and appends #EXT-X-ENDLIST — hls.js treats
    the snapshot as a finished VOD and can seek anywhere in it. The frontend
    re-snapshots on demand with a cache-busted URL while parked in REPLAY.
    """
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if resource_id != REPLAY_PLAYLIST_RESOURCE:
        raise ValueError("Invalid replay resource id")
    if not session.archive_entry_url:
        raise ValueError("No archive for this preview session")
    from services.preview.hls import _http_get_bytes

    try:
        data, _, _, _ = _http_get_bytes(session, session.archive_entry_url)
    except StalePreviewUrls:
        # Long-parked REPLAY: the archive media playlist's usher token expired
        # (409 upstream). Re-resolve the DVR archive ONCE and retry the
        # snapshot fetch transparently — the frontend gets a normal 200 and
        # playback continues instead of an endless 409 retry loop.
        session.archive_url = None
        session.archive_entry_url = None
        session.resource_map.pop(REPLAY_PLAYLIST_RESOURCE, None)
        if not _manager._ensure_live_archive(session):
            raise
        data, _, _, _ = _http_get_bytes(session, session.archive_entry_url)
    text = data.decode("utf-8", errors="replace")
    total = _playlist_total_duration(text)
    if total > 0:
        session.archive_duration = total
    rewritten = _rewrite_playlist(text, session, session.archive_entry_url)
    if "#EXT-X-ENDLIST" not in rewritten:
        rewritten = rewritten.rstrip() + "\n#EXT-X-ENDLIST\n"
    body = rewritten.encode("utf-8")
    return _open_memory_bytes_proxy(body, "application/vnd.apple.mpegurl", range_header)


def _legacy_proxy_window_hls_playlist(session_id: str) -> Tuple[bytes, str, dict, int]:
    """Dispatch window.m3u8 requests to the new resource-based path."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not getattr(session, "dash_window_hls", False):
        raise ValueError("Not a window HLS preview session")
    schedule_youtube_window_hls_mux(session_id)
    _register_youtube_window_hls_resources(session)
    body = _build_youtube_window_hls_media_playlist(session)
    return (
        body,
        "application/vnd.apple.mpegurl",
        {"Cache-Control": "no-cache"},
        200,
    )
def open_window_hls_segment_proxy(
    session_id: str,
    segment_name: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """legacy alias — prefer ``open_youtube_window_hls_proxy`` via /resource."""
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not getattr(session, "dash_window_hls", False):
        raise ValueError("Not a window HLS preview session")
    m = re.match(r"^seg[_]?(\d{3,4})\.ts$", segment_name or "")
    if not m:
        raise ValueError("Invalid window HLS segment name")
    idx = int(m.group(1))
    path = _window_hls_segment_path(session, idx)
    if not path.is_file():
        raise PreviewMuxPending(f"window HLS segment {segment_name} not ready")
    return _open_local_file_proxy(path, range_header)

_kick_window_hls_mux = schedule_youtube_window_hls_mux
proxy_window_hls_playlist = None  # set by shim below for backward compatibility
proxy_window_hls_playlist = _legacy_proxy_window_hls_playlist

def _is_playlist_url(url: str) -> bool:
    # endswith only � YouTube videoplayback segments embed index.m3u8 in path
    path = urlparse(url).path.lower().rstrip("/")
    return path.endswith(".m3u8")


def _guess_content_type(url: str, header_ct: str = "") -> str:
    if header_ct and header_ct not in (
        "application/octet-stream",
        "binary/octet-stream",
    ):
        return header_ct
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    if path.endswith((".ts", ".mpeg")):
        return "video/mp2t"
    if path.endswith(".m4s"):
        return "video/iso.segment"
    if path.endswith(".mp4"):
        return "video/mp4"
    return "application/octet-stream"


def _is_rangeable_cdn_media(url: str) -> True:
    """True for CDN URLs that should be streamed (never buffer whole file).

    Includes googlevideo (YouTube), Twitch (ttvnw/edge), and Kick CDN.
    All non-playlist segments benefit from streaming: the browser starts
    decoding before the full segment arrives, reducing TTFB and buffer
    pressure on live streams."""
    lower = url.lower()
    host = urlparse(url).hostname or ""
    if "googlevideo.com" in host or "videoplayback" in lower:
        return True
    # Twitch CDN segments (ttvnw.net, twitchcdn.net, jtvnw.net)
    if any(d in host for d in ("ttvnw.net", "twitchcdn.net", "jtvnw.net")):
        return True
    # Kick CDN segments (live-video.net, kick.com CDN)
    if "live-video.net" in host or "kick.com" in host:
        return True
    return False


def _formats_are_dash_https(formats: List[dict]) -> bool:
    """True when formats are direct googlevideo HTTPS URLs (not HLS playlists)."""
    if not formats:
        return False
    for fmt in formats:
        proto = str(fmt.get("protocol") or "").lower()
        url = (fmt.get("url") or "").lower()
        if "m3u8" in proto or url.endswith(".m3u8") or "/master.m3u8" in url:
            return False
    return True
from concurrent.futures import ThreadPoolExecutor as _TPE
from concurrent.futures import TimeoutError as FuturesTimeoutError
def _youtube_signed_muxed_tiers(
    full_url: str, *, allow_extract: bool = True
) -> List[Tuple[int, str]]:
    """(height, url) of yt-dlp's MUXED progressive formats - signed, so they serve.

    The InnerTube lane builds its own URLs (no PO token, no ``n=``) and YouTube
    refuses some of them; yt-dlp's own answer carries a signed ``c=WEB&n=...``
    URL that answered 206 for a video whose hand-built URL answered 403
    (measured 2026-10-31). Only the WARM path calls this - it is background work.
    """
    from services.ytdlp_hls import (
        cached_extract_info,
        peek_cached_extract_info,
        wait_cached_extract_info,
        youtube_preview_ytdl_opts,
    )

    try:
        from deps import settings_mgr

        cookies = settings_mgr.get().youtube_cookies_file or None
    except Exception:
        cookies = None
    opts = youtube_preview_ytdl_opts(full_url, cookies_file=cookies)
    info = peek_cached_extract_info(full_url, opts)
    if info is None and not allow_extract:
        # Someone else (the race, the paste warm) is usually mid-extract for
        # this exact URL: join it rather than fall back to the remux. Starting
        # one here would be a second extract, which a click must never pay.
        info = wait_cached_extract_info(full_url, opts)
    if info is None:
        if not allow_extract:
            return []
        try:
            info = cached_extract_info(full_url, opts)
        except Exception as exc:
            logger.info("signed muxed re-extract failed: %s", exc)
            return []
    tiers: List[Tuple[int, str]] = []
    for fmt in (info or {}).get("formats") or []:
        url = fmt.get("url") or ""
        if not url:
            continue
        if fmt.get("vcodec") in (None, "none") or fmt.get("acodec") in (None, "none"):
            continue
        # MUXED means ONE PLAYABLE FILE. yt-dlp's answer also carries the
        # HLS variants (`protocol: m3u8_native`, `.../playlist/index.m3u8`),
        # which are manifests, not media: handing one to the progressive lane
        # made the browser fetch a playlist as if it were an MP4, and their
        # segments answer 403 on this box anyway (measured 2026-10-31:
        # playlist 200, seg0 403 with the extract's own headers). The tier that
        # DOES serve is the `videoplayback` one (206, 2.5 MB/s, same run), so
        # only direct media URLs are eligible.
        if "m3u8" in (fmt.get("protocol") or "").lower() or "/playlist/index.m3u8" in url:
            continue
        if "manifest.googlevideo.com" in url:
            continue
        tiers.append((int(fmt.get("height") or 0), url))
    return tiers


_TWITCH_VOD_INFLIGHT: Dict[str, threading.Event] = {}
_TWITCH_VOD_INFLIGHT_LOCK = threading.Lock()


def _twitch_vod_playback_sync_once(
    url: str, *, origin: str, cache_key: Optional[str], prefer_height: int
):
    """The serial GQL -> Usher chain, resolved ONCE per URL at a time.

    Measured 2026-10-31 (Twitch VOD 2913537299, this box): the URL card's
    paste-warm and the user's click both resolved the same VOD, and the click
    logged ``gql_ms=3203`` while the warm's answer landed 2.6 s in and sat in
    the cache BEHIND it. A second waiter now joins the first instead of paying a
    second round trip; when the leader's answer is not cached (a failure) the
    waiter simply resolves itself, so a dead VOD cannot wedge the click.
    """
    from services.twitch_gql_service import get_vod_playback_sync

    key = (cache_key or url).strip()
    with _TWITCH_VOD_INFLIGHT_LOCK:
        inflight = _TWITCH_VOD_INFLIGHT.get(key)
        leader = inflight is None
        if leader:
            inflight = threading.Event()
            _TWITCH_VOD_INFLIGHT[key] = inflight
    if not leader:
        inflight.wait(timeout=8.0)
        if cache_key:
            cached = _get_resolved_stream_cached(cache_key)
            if cached is not None:
                logger.info("twitch resolve joined an in-flight warm vid-key=%s", key)
                return cached[0], cached[1], cached[3]
        return get_vod_playback_sync(url, origin=origin)
    try:
        return get_vod_playback_sync(url, origin=origin)
    finally:
        with _TWITCH_VOD_INFLIGHT_LOCK:
            _TWITCH_VOD_INFLIGHT.pop(key, None)
        inflight.set()


def resolve_stream_info(
    url: str,
    prefer_height: int = 720,
    *,
    force_fresh: bool = False,
    warm_light: bool = False,
    origin: str = "auto",
    priority: str = "interactive",
) -> Tuple[str, dict, str, List[dict], str, Optional[dict]]:
    """Return (master_url, headers, platform, variant_formats, kind, yt_info).

    ``yt_info`` is set for YouTube (avoids a second extract in create_session).

    ``priority`` is the yt-dlp admission class for the legs this resolve may
    run: ``"interactive"`` (a person is waiting on this call — the click) or
    ``"background"`` (a bulk warm). It defaults to interactive so a caller that
    says nothing is treated as the click; the warm entry points in
    ``preview/warm.py`` pass ``"background"`` explicitly. MEASURED 2026-11-01:
    with the class hardcoded, two warms arriving first were granted ahead of a
    click that was already queued (grant order warm-1 -> warm-2 -> click).

    ``kind`` is ``"hls"`` for normal HLS streams (Kick clip/VOD, Twitch VOD) and
    ``"progressive"`` for direct progressive MP4 sources (Twitch clips). For
    progressive sources ``master_url`` is a single playable MP4 URL (already
    routed through the preview proxy) and ``variant_formats`` is the list of
    MP4 alternatives (used to build the synthetic master if needed).
    """
    platform = detect_platform(url)
    headers: dict = {}

    if platform == "Kick":
        from services.kick_api_service import resolve_kick_stream_api

        # origin='user': the preview session is an on-demand resolve the
        # user is waiting on (see the sibling rail branch above).
        info = resolve_kick_stream_api(url, origin="user")
        if not info.m3u8_url:
            raise RuntimeError("Kick stream has no HLS URL")
        page = info.url or url
        headers = {
            "referer": page if page.startswith("http") else "https://kick.com/",
            "origin": "https://kick.com",
        }
        return info.m3u8_url, headers, platform, [], "hls", None

    full_url = build_url(url, platform)
    if platform == "YouTube":
        from services.youtube_innertube import canonical_youtube_watch_url

        full_url = canonical_youtube_watch_url(full_url) or full_url

    # Twitch clips — fast signed GQL path with yt-dlp fallback.
    # GQL's sourceURLs need a sig/token query string; VideoAccessToken_Clip
    # returns both, so we can avoid the slow yt-dlp extract in the hot path.
    if platform == "Twitch" and is_clip_url(url):
        variants: List[dict] = []
        headers: dict = dict(_DEFAULT_TWITCH_HEADERS)

        from services.twitch_gql_service import (
            _extract_clip_slug,
            get_clip_signed_variants_sync,
        )

        slug = _extract_clip_slug(url)
        cache_key = f"twclip:{slug}:{prefer_height}" if slug else None
        if cache_key and not force_fresh:
            cached = _get_resolved_stream_cached(cache_key)
            if cached is not None:
                return cached

        try:
            variants = get_clip_signed_variants_sync(url)
        except Exception as exc:
            logger.debug("Twitch clip signed GQL resolve failed: %s", exc)

        # yt-dlp fallback — slower, may provide working URLs if GQL/auth fails.
        if not variants:
            try:
                opts = _build_ydl_opts(full_url, os.devnull)
                opts["_priority"] = priority
                clip_info = _extract_hls_info(full_url, opts)
                variants = _deduped_progressive_variants(clip_info)
                first_with_headers = next(
                    (v for v in variants if v.get("http_headers")), None
                )
                if first_with_headers:
                    headers = first_with_headers.get("http_headers") or {}
                else:
                    headers = clip_info.get("http_headers") or headers
            except Exception as exc:
                logger.debug("Twitch clip yt-dlp fallback failed: %s", exc)

        if not variants:
            raise RuntimeError("Twitch clip has no progressive formats")
        chosen_url = _pick_variant_by_height(
            [(int(v.get("height") or 0), v.get("url") or "") for v in variants],
            prefer_height=prefer_height,
        )
        if not chosen_url:
            raise RuntimeError("Twitch clip has no progressive URL")
        result = (chosen_url, headers, platform, variants, "progressive", None)
        if cache_key and not force_fresh:
            _put_resolved_stream_cache(cache_key, result)
        return result

    if platform == "YouTube":
        from services.youtube_innertube import _dedupe_youtube_formats, extract_video_id
        from services.youtube_diag import log_preview_resolve

        cache_key: Optional[str] = None
        vid = extract_video_id(full_url)
        if vid:
            cache_key = f"{vid}:{prefer_height}:v2"
            if force_fresh:
                _invalidate_youtube_resolve_caches(full_url, prefer_height)
            else:
                cached = _get_resolved_stream_cached(cache_key)
                if cached is not None:
                    return cached

        info = (
            _reextract_youtube_for_preview(full_url)
            if force_fresh
            else _extract_youtube_preview_info(
                full_url, warm_light=warm_light, priority=priority
            )
        )
        _resolve_youtube_preview_audio(info)
        if _youtube_info_is_dash_only_progressive(info):
            try:
                alt = _reextract_youtube_for_preview(full_url)
                if alt and not _youtube_info_is_dash_only_progressive(alt):
                    info = alt
            except Exception as exc:
                logger.debug("youtube dash-only re-extract: %s", exc)
        headers = _merge_youtube_session_cookies(
            info.get("http_headers")
            or {
                "Referer": "https://www.youtube.com/",
                "Origin": "https://www.youtube.com",
            },
            full_url,
        )
        merged = _dedupe_youtube_formats(info.get("formats") or [])
        hls_variants = _deduped_hls_variants({"formats": merged})
        with_height = [f for f in hls_variants if int(f.get("height") or 0) > 0]

        def _yt_resolve(
            kind: str,
            entry: str,
            variants: List[dict],
            *,
            custom_master: bool = False,
        ) -> Tuple[str, dict, str, List[dict], str, dict]:
            heights = [
                int(f.get("height") or 0)
                for f in variants
                if int(f.get("height") or 0) > 0
            ]
            log_preview_resolve(
                platform,
                kind,
                heights,
                custom_master=custom_master,
                entry_url=entry,
            )
            result = (entry, headers, platform, variants, kind, info)
            if cache_key and not force_fresh:
                _put_resolved_stream_cache(cache_key, result)
            return result

        # MP4 (muxed progressive) → muxed HLS → DASH window HLS (ffmpeg last resort).
        muxed_hls = [f for f in hls_variants if _is_muxed_format(f)]
        muxed_with_height = [f for f in muxed_hls if int(f.get("height") or 0) > 0]
        muxed_progressive = _deduped_progressive_variants({"formats": merged})
        # use any available muxed progressive tier for instant preview.
        # For DASH-only VODs the lone 360p muxed tier is fast but leaves the quality
        # menu with only one option; fall through to window-HLS so all adaptive
        # video heights are exposed. Higher tiers are still reachable later via
        # POST /quality on genuinely muxed sources.
        logger.info(
            "youtube resolve pick: muxed_prog=%d dash_sep=%s source=%s formats=%d",
            len(muxed_progressive),
            _youtube_is_dash_separate_audio(merged, info),
            (info or {}).get("extract_source"),
            len(merged),
        )
        # PROMPT-FIRST. Measured 2026-10-31 by real Chromium clicks on
        # the URL card, same box, same video (dQw4w9WgXcQ):
        #   window-HLS path      -> session_ready 1.17 s, mux_ready 3.80 s,
        #                           first_playable 5.73 s (card arm 4.9-5.8 s)
        #   muxed 360p muxed     -> playable 1.4-1.5 s (§86 waterfall, `vod` arm 0.4 s)
        # The only thing the window mux buys is the multi-tier quality menu, and it
        # costs ~2.6 s of the user's first click. A preview's job is the first frame;
        # the ladder is reachable afterwards via POST /quality. This flips the old
        # DASH-separate-audio fall-through, which asked every YouTube VOD click to
        # pay a remux before showing anything.
        # IT WAS OFF BY DEFAULT FOR ONE DAY (2026-10-31): two runs of the same
        # card ended in NO MEDIA with it on, because the progressive URL the
        # chain returns carries no PO token and googlevideo answers 403 for some
        # videos, while the window-HLS path survives it because ffmpeg retries.
        # A 4 s preview that plays beats a 2 s preview that sometimes does not.
        #
        # THE GATE IS NOW EVIDENCE, NOT A FLAG. The opt-in existed because
        # "the progressive URL the chain returns carries no PO token and
        # googlevideo answers 403 for some videos". That is exactly what a
        # one-byte range request decides, so the decision moved to the proof:
        # a progressive tier is taken when it SERVES, and the window-HLS path
        # keeps the click when it does not. Unproven (timeout/DNS) counts as
        # serving - the player is the last judge, and refusing on doubt would
        # have turned a network blip into "this preview cannot work".
        prog_urls = [
            (int(v.get("height") or 0), v.get("url") or "")
            for v in muxed_progressive
        ]
        prog_url = (
            _pick_variant_by_height(prog_urls, prefer_height=prefer_height)
            if prog_urls
            else ""
        ) or (muxed_progressive[0].get("url") if muxed_progressive else "") or ""
        prog_serves = False
        if prog_url:
            from services.youtube_innertube import anon_answer_serves_bytes

            prog_serves = anon_answer_serves_bytes(
                {"formats": [{"url": prog_url, "acodec": "mp4a", "vcodec": "avc1"}]}
            )
            if not prog_serves:
                logger.info(
                    "progressive-first declined: the muxed URL was REFUSED - "
                    "window-HLS keeps the click"
                )
                # The race usually lands a yt-dlp answer moments after
                # InnerTube wins, and a cache HIT costs nothing - so the click
                # always looks, and only spends an extract when it is the WARM
                # (background work). yt-dlp's URLs are SIGNED where the
                # hand-built ones are not, and a flat MP4 skips the remux that
                # costs 2.7 s of the click under load (measured 2026-10-31).
                signed = _youtube_signed_muxed_tiers(url, allow_extract=warm_light)
                if signed:
                    signed_url = _pick_variant_by_height(
                        signed, prefer_height=prefer_height
                    ) or signed[0][1]
                    if signed_url and anon_answer_serves_bytes(
                        {
                            "formats": [
                                {
                                    "url": signed_url,
                                    "acodec": "mp4a",
                                    "vcodec": "avc1",
                                }
                            ]
                        }
                    ):
                        prog_serves, prog_url = True, signed_url
                        muxed_progressive = [
                            {"height": h, "url": u, "ext": "mp4", "acodec": "mp4a"}
                            for h, u in signed
                        ]
                        logger.info(
                            "progressive-first: SIGNED muxed tier serves (%d tiers)",
                            len(muxed_progressive),
                        )
        if prog_serves and prog_url:
            picked = next(
                (f for f in muxed_progressive if f.get("url") == prog_url),
                None,
            )
            if picked and picked.get("http_headers"):
                headers = {**headers, **picked["http_headers"]}
            return _yt_resolve("progressive", prog_url, muxed_progressive)

        # ---- UPGRADE TO THE AUTH ANSWER WHEN THE FAST ONE CANNOT PLAY -------
        #
        # MEASURED (2026-10-31, this box, dQw4w9WgXcQ): the fast anonymous
        # answer returns `formats=8 muxed=1 hls=0` and EVERY download URL it
        # mints is refused - the muxed 403s (progressive declined above, with
        # the reason logged) and the video-only DASH URLs of the warm snapshot
        # 403'd too, which sent the click down
        #   mux attempt 0 -> StaleGooglevideoUrl -> "retry would reuse the same
        #   URL" -> fallback to progressive -> REFUSED
        # and the arm measured 14.8 s. The SAME video through the auth tower
        # (cookies + PO token + visitor data) answers `formats=17 muxed=17
        # hls=17`: an HLS ladder whose segments are Playwright-proven
        # (`segment_serve 200 video/mp2t`, 247 032 B) and that needs NO remux.
        #
        # So when the fast answer has no HLS at all and its progressive tier was
        # refused, the honest next step is ONE auth extract, not a mux against
        # URLs we already know are dead. `_reextract_youtube_for_preview` is the
        # same full-extract lane the race already uses (~2.4 s here).
        if not hls_variants and not prog_serves:
            # Reuse the full extract the audio fallback already paid for (review
            # finding 2): `_reextract_youtube_for_preview` would re-extract the
            # same video AND invalidate the cache the first answer came from.
            auth_info = None
            if vid and not force_fresh:
                with _AUDIO_SERVE_LOCK:
                    cached_full = _FULL_INFO_CACHE.get(vid)
                if cached_full and time.time() - cached_full[0] < _AUDIO_SERVE_TTL_SEC:
                    auth_info = cached_full[1]
                    logger.info("youtube auth upgrade: reusing the audio fallback's extract")
            if auth_info is None:
                try:
                    auth_info = _reextract_youtube_for_preview(full_url)
                except Exception as exc:
                    logger.info("youtube auth upgrade failed: %s", exc)
                    auth_info = None
            if auth_info:
                auth_merged = _dedupe_youtube_formats(auth_info.get("formats") or [])
                auth_hls = _deduped_hls_variants({"formats": auth_merged})
                if auth_hls:
                    info = auth_info
                    _resolve_youtube_preview_audio(info)
                    headers = _merge_youtube_session_cookies(
                        info.get("http_headers")
                        or {
                            "Referer": "https://www.youtube.com/",
                            "Origin": "https://www.youtube.com",
                        },
                        full_url,
                    )
                    merged = auth_merged
                    hls_variants = auth_hls
                    muxed_hls = [f for f in hls_variants if _is_muxed_format(f)]
                    muxed_with_height = [
                        f for f in muxed_hls if int(f.get("height") or 0) > 0
                    ]
                    with_height = [
                        f for f in hls_variants if int(f.get("height") or 0) > 0
                    ]
                    logger.info(
                        "youtube auth upgrade: hls=%d heights=%s (fast answer had none)",
                        len(with_height),
                        [int(f.get("height") or 0) for f in with_height][:8],
                    )

        if muxed_with_height:
            for fmt in muxed_hls:
                stream_url = fmt.get("url") or ""
                if stream_url and _url_looks_like_master(stream_url):
                    if fmt.get("http_headers"):
                        headers = {**headers, **fmt["http_headers"]}
                    return _yt_resolve("hls", stream_url, muxed_with_height)
            chosen_url = _pick_variant_by_height(
                [
                    (int(v.get("height") or 0), v.get("url") or "")
                    for v in muxed_with_height
                ],
                prefer_height=prefer_height,
            )
            if chosen_url:
                picked = next(
                    (f for f in muxed_with_height if f.get("url") == chosen_url), None
                )
                if picked and picked.get("http_headers"):
                    headers = {**headers, **picked["http_headers"]}
                return _yt_resolve(
                    "hls",
                    chosen_url,
                    muxed_with_height,
                    custom_master=len(muxed_with_height) >= 2,
                )

        # Unparsed master (height=0) — still valid HLS with audio + seek.
        if not with_height and hls_variants:
            master_fmt = hls_variants[0]
            stream_url = master_fmt.get("url") or ""
            if stream_url:
                if master_fmt.get("http_headers"):
                    headers = {**headers, **master_fmt["http_headers"]}
                return _yt_resolve("hls", stream_url, hls_variants)
        if with_height:
            for fmt in hls_variants:
                stream_url = fmt.get("url") or ""
                if stream_url and _url_looks_like_master(stream_url):
                    return _yt_resolve("hls", stream_url, with_height)
            chosen_url = _pick_variant_by_height(
                [(int(v.get("height") or 0), v.get("url") or "") for v in with_height],
                prefer_height=prefer_height,
            )
            if chosen_url:
                return _yt_resolve(
                    "hls", chosen_url, with_height, custom_master=len(with_height) >= 2
                )
        video_heights = [f for f in merged if int(f.get("height") or 0) > 0]
        if video_heights:
            chosen_url = _pick_variant_by_height(
                [
                    (int(v.get("height") or 0), v.get("url") or "")
                    for v in video_heights
                ],
                prefer_height=prefer_height,
            )
            if (
                chosen_url
                and _formats_are_dash_https(video_heights)
                and _youtube_needs_dash_window_hls(
                    merged,
                    info,
                )
            ):
                return _yt_resolve("hls", chosen_url, video_heights, custom_master=True)
        if len(video_heights) >= 2:
            chosen_url = _pick_variant_by_height(
                [
                    (int(v.get("height") or 0), v.get("url") or "")
                    for v in video_heights
                ],
                prefer_height=prefer_height,
            )
            if chosen_url:
                # DASH video-only tiers: window HLS mux (entire crop window to local HLS).
                if _formats_are_dash_https(
                    video_heights
                ) and _youtube_needs_dash_window_hls(
                    merged,
                    info,
                ):
                    return _yt_resolve(
                        "hls", chosen_url, video_heights, custom_master=True
                    )
                if _formats_are_dash_https(video_heights):
                    _resolve_youtube_preview_audio(info)
                    if not info.get("_preview_audio_format"):
                        try:
                            alt = _reextract_youtube_for_preview(full_url)
                            if alt:
                                info = alt
                                merged = _dedupe_youtube_formats(
                                    info.get("formats") or []
                                )
                                video_heights = [
                                    f for f in merged if int(f.get("height") or 0) > 0
                                ]
                                _resolve_youtube_preview_audio(info)
                                if _youtube_needs_dash_window_hls(merged, info):
                                    chosen_url = (
                                        _pick_variant_by_height(
                                            [
                                                (
                                                    int(v.get("height") or 0),
                                                    v.get("url") or "",
                                                )
                                                for v in video_heights
                                            ],
                                            prefer_height=prefer_height,
                                        )
                                        or chosen_url
                                    )
                                    return _yt_resolve(
                                        "hls",
                                        chosen_url,
                                        video_heights,
                                        custom_master=True,
                                    )
                        except Exception as exc:
                            logger.debug("youtube dash audio re-extract: %s", exc)
                    # never return DASH video-only as progressive — window HLS only path
                    if _youtube_needs_dash_window_hls(merged, info):
                        return _yt_resolve(
                            "hls", chosen_url, video_heights, custom_master=True
                        )
                    return _yt_resolve("progressive", chosen_url, video_heights)
                return _yt_resolve("hls", chosen_url, video_heights, custom_master=True)
        progressive = _deduped_progressive_variants({"formats": merged})
        if progressive:
            heights_urls = [
                (int(v.get("height") or 0), v.get("url") or "") for v in progressive
            ]
            chosen_url = _pick_variant_by_height(
                heights_urls, prefer_height=prefer_height
            )
            if not chosen_url and progressive:
                chosen_url = progressive[0].get("url") or ""
            if chosen_url:
                picked = next(
                    (f for f in progressive if f.get("url") == chosen_url), None
                )
                if picked and picked.get("http_headers"):
                    headers = {**headers, **picked["http_headers"]}
                if _formats_are_dash_https(
                    progressive
                ) and _youtube_needs_dash_window_hls(
                    merged,
                    info,
                ):
                    return _yt_resolve(
                        "hls", chosen_url, progressive, custom_master=True
                    )
                return _yt_resolve("progressive", chosen_url, progressive)
        from services.youtube_diag import format_summary, log_extract_fail
        from services.youtube_innertube import extract_video_id

        log_extract_fail(
            extract_video_id(full_url) or "?",
            "preview_no_playable_url",
            detail=format_summary(info),
        )
        raise RuntimeError("YouTube video has no playable stream URL")

    # Twitch VODs — fast GQL + Usher path; fall back to yt-dlp if auth/geo fails.
    if platform == "Twitch" and not is_clip_url(url):
        from services.twitch_gql_service import (
            TwitchVodUnavailable,
            _extract_video_id,
            get_vod_playback_sync,
        )

        # Cache the resolve like clips/YouTube do — every play used to re-run
        # the serial GQL token -> Usher master chain (~1-11s) before any probe.
        vid = _extract_video_id(url)
        cache_key = f"twvod:{vid}:{prefer_height}" if vid else None
        if cache_key and not force_fresh:
            cached = _get_resolved_stream_cached(cache_key)
            if cached is None and vid:
                # Same height-key trap as the YouTube snapshot: this entry is the
                # master playlist + the full variant ladder, so ANY stored height
                # serves this click. Without it a quality change paid a full
                # re-resolve - measured 2026-10-11: 192 ms cached vs 4,667 ms at
                # another height on the same Twitch VOD 15 s later.
                cached = _get_resolved_stream_cached_any_height(
                    f"twvod:{vid}:", prefer_height,
                )
                if cached is not None:
                    logger.info(
                        "twitch resolve reused across heights vid=%s h=%d",
                        vid, prefer_height,
                    )
            if cached is not None:
                return cached
        try:
            master_url, vod_headers, vod_variants = _twitch_vod_playback_sync_once(
                url, origin=origin, cache_key=cache_key, prefer_height=prefer_height
            )
            with_height = [v for v in vod_variants if int(v.get("height") or 0) > 0]
            if master_url:
                result = (
                    master_url,
                    vod_headers,
                    platform,
                    with_height or vod_variants,
                    "hls",
                    None,
                )
                if cache_key and not force_fresh:
                    _put_resolved_stream_cache(cache_key, result)
                return result
        except TwitchVodUnavailable:
            # Sub-only/geo/removed — the old path fell into a 30-60s yt-dlp
            # extract that reproduced the same failure. Surface it immediately.
            raise
        except Exception as exc:
            logger.debug(
                "Twitch VOD GQL resolve failed, falling back to yt-dlp: %s", exc
            )

    opts = _build_ydl_opts(full_url, os.devnull)
    opts["_priority"] = priority
    hls_info = _extract_hls_info(full_url, opts)
    variants = _deduped_hls_variants(hls_info)
    with_height = [fmt for fmt in variants if int(fmt.get("height") or 0) > 0]

    if len(with_height) >= 2:
        for fmt in variants:
            stream_url = fmt.get("url") or ""
            if stream_url and _url_looks_like_master(stream_url):
                headers = fmt.get("http_headers") or hls_info.get("http_headers") or {}
                return stream_url, headers, platform, [], "hls", None

        first = with_height[0]
        stream_url = first.get("url") or ""
        if not stream_url:
            raise RuntimeError("Twitch VOD has no HLS stream URL")
        headers = first.get("http_headers") or hls_info.get("http_headers") or {}
        return stream_url, headers, platform, with_height, "hls", None

    fmt = _find_hls_format(hls_info)
    stream_url = fmt.get("url") or hls_info.get("url") or ""
    if not stream_url:
        raise RuntimeError("Twitch VOD has no HLS stream URL")
    headers = fmt.get("http_headers") or hls_info.get("http_headers") or {}
    return stream_url, headers, platform, [], "hls", None
def _pick_preview_variant(
    master_text: str, master_url: str, prefer_height: int = 720
) -> Optional[str]:
    """Pick a preview variant (default ~720p) for faster startup and prewarm."""
    lines = master_text.splitlines()
    variants: list[tuple[int, int, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            bw_m = _BANDWIDTH_RE.search(line)
            res_m = _RESOLUTION_RE.search(line)
            bw = int(bw_m.group(1)) if bw_m else 0
            height = int(res_m.group(2)) if res_m else 0
            if i + 1 < len(lines):
                nxt = lines[i + 1].strip()
                if nxt and not nxt.startswith("#"):
                    variants.append((height, bw, nxt))
                    i += 2
                    continue
        i += 1

    if not variants:
        return None

    for height, _bw, path in variants:
        if height == prefer_height:
            return urljoin(master_url, path)

    at_or_below = [v for v in variants if v[0] and v[0] <= prefer_height]
    if at_or_below:
        at_or_below.sort(key=lambda t: t[0], reverse=True)
        return urljoin(master_url, at_or_below[0][2])

    with_height = [v for v in variants if v[0]]
    if with_height:
        with_height.sort(key=lambda t: t[0])
        return urljoin(master_url, with_height[0][2])

    variants.sort(key=lambda t: t[1])
    return urljoin(master_url, variants[0][2])
def _resolve_preview_entry(
    session: PreviewSession, entry_url: str, prefer_height: int = 720
) -> str:
    """Follow master playlist to a single media playlist for prewarm."""
    from services.preview.hls import _http_get_bytes
    if session.variant_entries:
        picked = _pick_variant_by_height(session.variant_entries, prefer_height)
        if picked:
            return picked

    data, _, _, _ = _http_get_bytes(session, entry_url)
    if not data or not data.lstrip().startswith(b"#EXTM3U"):
        raise RuntimeError("Upstream returned an empty or invalid HLS playlist")

    text = data.decode("utf-8", errors="replace")
    # Keep the master text on the session: the live edge prewarm
    # (_prewarm_live_edge) needs the rung list to warm the rung the player
    # actually opens on, and re-fetching the same master to re-parse it would
    # spend a second upstream round-trip inside the click's warm window.
    session.master_text = text
    # Seed the rewritten master — the browser's first master.m3u8 request is
    # served from this probe instead of re-fetching upstream through the proxy.
    try:
        rewritten = _rewrite_playlist(text, session, entry_url)
        _playlist_cache(session)[entry_url] = (rewritten.encode("utf-8"), time.time())
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    if "#EXT-X-STREAM-INF" not in text:
        return entry_url

    variant_url = _pick_preview_variant(text, entry_url, prefer_height)
    if not variant_url:
        return entry_url

    logger.info("Preview resolved %s -> %s", entry_url[:80], variant_url[:80])
    return variant_url
def _resource_id(session: PreviewSession, upstream: str) -> str:
    # Stable per-URL id within session so playlist re-fetches stay consistent.
    digest = hashlib.sha256(upstream.encode()).hexdigest()[:16]
    session.resource_map[digest] = upstream
    return digest
def _proxy_url(session: PreviewSession, upstream: str) -> str:
    rid = _resource_id(session, upstream)
    return f"/api/preview/hls/{session.session_id}/resource?id={rid}"
def _rebuild_synthetic_resource_map(session: PreviewSession) -> None:
    """Re-register googlevideo URLs when resource_map was cleared but master text remains."""
    if not session.custom_master:
        return
    for _height, url in session.variant_entries:
        if url:
            _resource_id(session, url)
    audio = session.preview_audio_url or ""
    if audio:
        _resource_id(session, audio)
def _parse_playlist_assets(text: str, playlist_url: str) -> Tuple[list[str], list[str]]:
    """Return (init/key URLs, media segment URLs in playlist order)."""
    base = playlist_url.rsplit("/", 1)[0] + "/"
    inits: list[str] = []
    segments: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if 'URI="' in stripped:
                m = _URI_IN_TAG.search(stripped)
                if m:
                    inits.append(urljoin(playlist_url, m.group(1)))
            continue
        segments.append(urljoin(base, stripped))
    return inits, segments
def _segment_index_for_time(text: str, target_sec: float) -> int:
    """Map a VOD timestamp to a segment index using EXTINF durations."""
    index = 0
    pos = 0.0
    pending_duration: Optional[float] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:"):
            pending_duration = float(stripped.split(":")[1].split(",")[0])
        elif stripped and not stripped.startswith("#") and pending_duration is not None:
            if target_sec < pos + pending_duration or index == 0:
                return index
            pos += pending_duration
            index += 1
            pending_duration = None
    return max(0, index - 1)
def _playlist_total_duration(text: str) -> float:
    """Sum EXTINF durations — the current playable length of a media playlist.

    Works for both live (no ENDLIST, grows) and completed VOD playlists.
    """
    total = 0.0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:") and "," in stripped:
            try:
                total += float(stripped.split(":", 1)[1].split(",", 1)[0])
            except (TypeError, ValueError):
                continue
    return total


def _strip_low_latency_param(url: str) -> Optional[str]:
    """Rebuild a usher URL without low_latency — the non-LL fallback master.

    The token params (nauth/nauthsig) stay valid; only the playlist shape
    requested from usher changes.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "low_latency"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def _twitch_login_from_master(master_url: str) -> Optional[str]:
    """Extract the channel login from a usher live master URL."""
    m = re.search(r"/api/channel/hls/([^/?]+)\.m3u8", master_url or "")
    return m.group(1) if m else None


def _kick_slug_from_master(master_url: str) -> Optional[str]:
    """Best-effort channel slug from a Kick URL.

    Handles kick.com/{slug}/... channel pages and kick.com/hls/{slug}/...
    playback URLs; non-kick CDN hosts (playback.live-video.net) yield None.
    """
    m = re.search(r"kick\.com/(?:hls/)?([^/?#]+)", master_url or "")
    if not m:
        return None
    slug = m.group(1)
    if slug.lower() in ("videos", "clips", "api"):
        return None
    return slug


def _apply_growing_vod_duration(session: PreviewSession) -> None:
    """Probe the resolved media playlist for Twitch/Kick VODs without yt_info.

    In-progress VODs have no #EXT-X-ENDLIST and a duration that grows while
    the broadcast runs; yt-dlp/GQL metadata is absent or a 3600 placeholder,
    so _clamp_session_crop_to_vod_duration leaves vod_duration=0 (dead rail
    on the frontend). Summing EXTINF gives the real current length. Completed
    VODs are unaffected — the probe only fills in what metadata missed.
    """
    if session.kind != "hls" or (session.platform or "") == "YouTube":
        return
    if getattr(session, "dash_window_hls", False) or not session.entry_url:
        return
    try:
        from services.preview.hls import _http_get_bytes

        data, _, _, _ = _http_get_bytes(session, session.entry_url)
    except Exception:
        return
    text = data.decode("utf-8", errors="replace")
    total = _playlist_total_duration(text)
    session.growing_vod = "#EXT-X-ENDLIST" not in text
    # Seed the proxy's rewritten-playlist cache from this probe — the browser's
    # first media-playlist request then hits the cache instead of re-fetching
    # the same upstream playlist through the proxy (the create-time probe was
    # previously thrown away). Completed VODs get a 30s TTL so the seed survives
    # until hls.js asks; growing VODs keep the short TTL so live knobs pick up
    # newly published segments.
    session.playlist_ttl_sec = 2.0 if session.growing_vod else 30.0
    if text.lstrip().startswith("#EXTM3U"):
        try:
            rewritten = _rewrite_playlist(text, session, session.entry_url)
            _playlist_cache(session)[session.entry_url] = (
                rewritten.encode("utf-8"),
                time.time(),
            )
        except Exception:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    if total <= 0:
        return
    session.vod_duration = total
    client_end = float(session.crop_end or 0)
    # 3600/7200 are frontend placeholders for "unknown length" — replace with
    # the probed length; keep a real client-supplied end when it is sane.
    if client_end <= 0 or client_end >= 3600:
        session.crop_end = total
        if session.crop_start >= session.crop_end:
            session.crop_start = max(0.0, session.crop_end - 0.5)


def _rewrite_playlist_line(
    line: str,
    session: PreviewSession,
    playlist_url: str,
    base: str,
    base_host: str = "",
) -> str:
    stripped = line.strip()
    if not stripped:
        return line
    if stripped.startswith("#"):
        if 'URI="' in stripped:

            def _sub(m: re.Match) -> str:
                abs_url = urljoin(playlist_url, m.group(1))
                host = urlparse(abs_url).hostname
                if host:
                    session.allowed_hosts.add(host)
                return f'URI="{_proxy_url(session, abs_url)}"'

            return _URI_IN_TAG.sub(_sub, line)
        return line
    abs_url = _resolve_playlist_uri(stripped, base, playlist_url)
    # A relative segment shares the playlist's host; only an absolute URI can
    # bring in a new one, and that test is a cheap prefix compare.
    if base_host and abs_url.startswith(base):
        host = base_host
    else:
        host = urlparse(abs_url).hostname or ""
    if host:
        session.allowed_hosts.add(host)
    return _proxy_url(session, abs_url)


_EXTINF_RE = re.compile(r"#EXTINF:")
_MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")


def _playlist_motion(text: str) -> str:
    """`seq=… segs=…` for a playlist body: did the live edge actually MOVE?

    Measured 2026-11-05: the 20 s hold arm froze in 4 of 6 gate runs while the log
    showed `playlist_refresh result=refreshed` and `live_keepwarm` on schedule.
    Those two lines prove the SERVER did work; they cannot prove the body the
    player got was any newer, and `fp=` is a fingerprint of the URL, not of the
    bytes - so a playlist returning the same body forever looks identical to a
    healthy one. MEDIA-SEQUENCE is the only field that answers it.
    """
    m = _MEDIA_SEQ_RE.search(text)
    return f"seq={m.group(1) if m else '-'} segs={len(_EXTINF_RE.findall(text))}"


def _rewrite_playlist(content: str, session: PreviewSession, playlist_url: str) -> str:
    base = playlist_url.rsplit("/", 1)[0] + "/"
    m = _ORIGIN_RE.match(playlist_url)
    base_host = (urlparse(m.group(1)).hostname or "") if m else ""
    # Trim BEFORE rewriting: a live DVR playlist is re-fetched every few seconds
    # while the player is open, and rewriting all 3 098 lines to throw away
    # 3 078 of them cost ~1 s of CPU per reload (32 324 urlparse calls measured
    # on this very function). The kept tail is all that needs a URL rewrite.
    trimmed = _trim_live_dvr_playlist(content, session, playlist_url)
    out = [
        _rewrite_playlist_line(line, session, playlist_url, base, base_host)
        for line in trimmed.splitlines()
    ]
    return "\n".join(out) + "\n"


# How many tail segments a DVR-style live playlist is trimmed to. Big enough for
# hls.js to find its liveSyncDurationCount (3) sync point plus buffer, small
# enough that the whole playlist is one small response instead of 118 KB.
LIVE_DVR_WINDOW_SEGMENTS = 20


def _trim_live_dvr_playlist(
    text: str,
    session: PreviewSession,
    playlist_url: str = "",
) -> str:
    """Land a DVR-style live playlist on its LIVE EDGE instead of its start.

    YouTube serves a livestream as ``#EXT-X-PLAYLIST-TYPE:VOD`` + ``#EXT-X-ENDLIST``
    over the WHOLE DVR — measured 2026-10-30 on a live channel: 3 098 lines,
    7 940 s. Passed through verbatim, hls.js opens that as a finished VOD at
    segment 0, i.e. at the beginning of a recording that started hours ago. Two
    costs, both measured on the acceptance harness:

    * the preview shows old footage, not the stream;
    * the fragment it asks for is an OLD segment, which is the slowest bytes on
      the CDN (1.0-6.0 MB at 0.3-1.0 MB/s measured) while the tail segments are
      the ones being written right now.

    So a live session whose upstream playlist ends with ENDLIST keeps only its
    last ``LIVE_DVR_WINDOW_SEGMENTS`` segments, gets an ``#EXT-X-MEDIA-SEQUENCE``
    that matches, and loses the ENDLIST and the VOD type — hls.js then treats it
    as live and starts ``liveSyncDurationCount`` behind the edge, which is the
    stream the owner asked to see.

    Twitch/Kick playlists are already live (no ENDLIST), so this is a no-op for
    them. A non-live session is never touched: its ENDLIST is the point.
    """
    if not getattr(session, "is_live", False):
        return text
    if playlist_url and playlist_url == (getattr(session, "archive_entry_url", None) or ""):
        # The replay snapshot IS the DVR; trimming it would cut the archive.
        return text
    lines = text.splitlines()
    if not any(l.strip() == "#EXT-X-ENDLIST" for l in lines):
        return text
    for line in lines:
        s = line.strip()
        if s.startswith("#EXT-X-BYTERANGE:") and "@" not in s:
            # An offset-less range starts where the PREVIOUS sub-range ended, and
            # the trim drops that previous fragment: the window edge would point
            # at bytes the player cannot resolve. Leave such a playlist whole.
            return text
    header: list[str] = []
    segs: List[List[str]] = []
    cur: List[str] = []
    seq0 = 0
    for line in lines:
        s = line.strip()
        if not s or s == "#EXT-X-ENDLIST":
            continue
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq0 = int(s.split(":", 1)[1].strip())
            except ValueError:
                seq0 = 0
            continue
        if s.startswith("#EXT-X-PLAYLIST-TYPE"):
            continue
        if s.startswith("#"):
            cur.append(line)
            continue
        # A URI closes whatever tags were pending: with an #EXTINF among them it
        # is a segment (and keeps the discontinuity/byte-range/program-date tags
        # that introduce it), without one it is part of the header.
        cur.append(line)
        inf_at = next(
            (i for i, x in enumerate(cur) if x.strip().startswith("#EXTINF")), -1
        )
        if inf_at < 0:
            # No #EXTINF pending: header tags (EXTM3U/VERSION/TARGETDURATION/MAP)
            # or a stray tag after the last segment.
            header.extend(cur)
        elif inf_at and not segs:
            # Tags before the FIRST #EXTINF are header, not part of that segment
            # — this is what keeps #EXT-X-MAP alive through the trim.
            header.extend(cur[:inf_at])
            segs.append(cur[inf_at:])
        else:
            segs.append(cur)
        cur = []
    if cur:
        header.extend(cur)
    if len(segs) <= LIVE_DVR_WINDOW_SEGMENTS:
        return text
    first_kept = len(segs) - LIVE_DVR_WINDOW_SEGMENTS
    out = list(header)
    out.append(f"#EXT-X-MEDIA-SEQUENCE:{seq0 + first_kept}")
    for entry in segs[first_kept:]:
        out.extend(entry)
    if _dvr_has_stopped(session, seq0 + len(segs), _playlist_target_duration(header)):
        # The broadcast ended: without ENDLIST hls.js reloads a list that will
        # never advance, forever.
        out.append("#EXT-X-ENDLIST")
    # No ENDLIST otherwise on purpose: that is what makes hls.js read this as a
    # stream instead of a finished VOD that opens at segment 0.
    return "\n".join(out) + "\n"


# How long an unchanged DVR must stay unchanged before its list is declared
# finished, in multiples of #EXT-X-TARGETDURATION. A live DVR rewrites its
# manifest every few seconds; a factor of 4 at 6 s segments means 24 s of no
# movement, which no running broadcast produces but an ended one always does.
LIVE_DVR_STOPPED_FACTOR = 4.0


def _playlist_target_duration(header: List[str]) -> float:
    for line in header:
        s = line.strip()
        if s.startswith("#EXT-X-TARGETDURATION:"):
            try:
                return float(s.split(":", 1)[1].strip())
            except ValueError:
                return 0.0
    return 0.0


def _dvr_has_stopped(
    session: PreviewSession, total: int, target_duration: float
) -> bool:
    """True when this session's DVR has not grown for LONGER than a live DVR can
    plausibly stand still. Stateful on purpose: one unchanged count proves
    nothing (two reloads can land inside the same segment), a count unchanged
    across LIVE_DVR_STOPPED_FACTOR target durations does."""
    now = time.time()
    state = getattr(session, "_live_dvr_state", None)
    if not state or state[0] != total:
        try:
            session._live_dvr_state = (total, now)
        except Exception:  # noqa: BLE001 - a frozen dataclass simply never ends
            return False
        return False
    window = max(10.0, LIVE_DVR_STOPPED_FACTOR * (target_duration or 2.0))
    return (now - state[1]) > window


LIVE_EDGE_FROZEN_FACTOR = 4.0
LIVE_EDGE_FROZEN_MIN_SEC = 12.0


def _live_edge_frozen_sec(session, motion: str) -> float:
    """Seconds the live edge has stood still, or 0.0 when it moved.

    `motion` is `_playlist_motion`'s `seq=N segs=M`. Nothing in this codebase used
    to compare playlist bodies: freshness was the cache's WRITE time, which a
    frozen upstream re-stamps on every fetch, so a pinned live edge was served
    forever with `path=cache_hit age_ms=0` and every log line reading as success.
    Measured 2026-11-05: the 20 s hold arm froze in 4 of 6 gate runs, the page
    made 12 media requests in a whole run, and the server reported a healthy
    stream throughout. This is the observation that was missing; the window is
    `LIVE_EDGE_FROZEN_FACTOR` target durations (minimum 12 s) because two
    reloads legitimately land on the same segment.
    """
    now = time.time()
    state = getattr(session, "_live_edge_state", None)
    if not state or state[0] != motion:
        try:
            session._live_edge_state = (motion, now)
        except Exception:  # noqa: BLE001 - a frozen session simply reports nothing
            return 0.0
        if getattr(session, "live_edge_frozen", False):
            # The edge moved again: the condition the client may be recovering
            # from is over, and `/status` must stop advertising it. Only OUR
            # message may be cleared - `live_upstream_error` also carries the
            # background prewarm's real failures (a 403 from a one-shot usher
            # URL, a dead googlevideo master), and erasing one of those because a
            # playlist moved would report a broken stream as healthy. Measured
            # 2026-11-05: a live session held `upstream HTTP 403 for
            # usher.ttvnw.net` while its rung advanced normally.
            try:
                session.live_edge_frozen = False
                if str(getattr(session, "live_upstream_error", "") or "").startswith(
                    "live playlist frozen"
                ):
                    session.live_upstream_error = None
            except Exception:  # noqa: BLE001
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        return 0.0
    return now - state[1]


# Serialises the read-modify-write of `_live_edge_state` / `live_edge_frozen`.
# Playlist serves run on the PREVIEW_STREAM_EXECUTOR pool, so two concurrent frozen
# serves both read `live_edge_frozen is False` and both emit `playlist_frozen`
# (review, 2026-11-05). The flag is diagnostic, but a flapping flag and a doubled
# line are exactly what makes a log untrustworthy.
_LIVE_EDGE_LOCK = threading.Lock()


def note_live_edge_motion(
    session, body: bytes, target_duration: float = 0.0
) -> str:
    """Log-and-flag one served live playlist: returns the `seq=/segs=` motion.

    Sets `session.live_edge_frozen` and `session.live_upstream_error` (the field
    `/api/preview/session/{id}/status` already exposes to the player) once the
    edge has not moved for the window, and emits ONE `playlist_frozen` line per
    crossing - not one per serve, which would be the same noise the cache made.
    """
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    motion = _playlist_motion(text)
    # A MASTER (rung list) has no MEDIA-SEQUENCE and must never be judged: it is
    # stable by design, and a Twitch live session serves exactly that on
    # `/master.m3u8`. Measured 2026-11-05 by smoke test: the first version of this
    # detector flagged a healthy Twitch master after 13 s with
    # `live playlist frozen: seq=- segs=0` - a false positive on the status field
    # the player reads. Only a body that actually carries a segment list moves.
    if "#EXT-X-STREAM-INF" in text or (
        "#EXT-X-MEDIA-SEQUENCE" not in text and "#EXTINF" not in text
    ):
        try:
            session._live_edge_state = None
        except Exception:  # noqa: BLE001
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        return motion
    with _LIVE_EDGE_LOCK:
        return _note_live_edge_motion_locked(session, motion, target_duration)


def _note_live_edge_motion_locked(session, motion: str, target_duration: float) -> str:
    frozen_for = _live_edge_frozen_sec(session, motion)
    window = max(LIVE_EDGE_FROZEN_MIN_SEC, LIVE_EDGE_FROZEN_FACTOR * (target_duration or 2.0))
    if frozen_for >= window and getattr(session, "is_live", False):
        if not getattr(session, "live_edge_frozen", False):
            try:
                session.live_edge_frozen = True
                session.live_upstream_error = (
                    f"live playlist frozen: {motion} for {frozen_for:.0f}s"
                )[:240]
            except Exception:  # noqa: BLE001
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
            try:
                from services.preview_timing import log_preview_timing

                log_preview_timing(
                    platform=getattr(session, "platform", "") or "",
                    surface="server",
                    event="playlist_frozen",
                    server_ms=frozen_for * 1000.0,
                    session_id=getattr(session, "session_id", "") or "",
                    detail=f"{motion} window_s={window:.0f}",
                )
            except Exception:  # noqa: BLE001 - timing never fails a serve
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return motion


def _fetch_and_rewrite_playlist_streaming(
    session: PreviewSession,
    upstream_url: str,
) -> Tuple[bytes, int]:
    """Stream upstream m3u8 and rewrite line-by-line (long VOD playlists exceed 512KB)."""
    from services.preview.hls import (
        _UPSTREAM_PLAYLIST_DEADLINE_SEC,
        _UPSTREAM_PLAYLIST_TTFB_SEC,
        _iter_upstream_bounded,
        _open_with_ttfb,
    )

    base = upstream_url.rsplit("/", 1)[0] + "/"
    _m = _ORIGIN_RE.match(upstream_url)
    base_host = (urlparse(_m.group(1)).hostname or "") if _m else ""
    _stage_t0 = time.monotonic()
    # Headers are bounded separately from the body: `_iter_upstream_bounded`
    # starts counting only once the response exists, so a host that never sends
    # headers used to hold this caller for tens of seconds (20.4 s measured).
    resp = _open_with_ttfb(
        lambda: _open_upstream_stream(session, upstream_url),
        _UPSTREAM_PLAYLIST_TTFB_SEC,
        upstream_url[:80],
    )
    # STAGE TIMING, first axis: connect+TLS+upstream-headers vs body+parse.
    # The arm was bimodal in a way one "latency" number could not describe
    # (TTFB 1.3 s with 5.3 s after first byte, and 9.7 s TTFB in another rep),
    # so this line emits both halves per fetch instead of their sum.
    _stage_headers = time.monotonic()
    out = bytearray()
    raw: List[str] = []
    raw_bytes = 0
    status = resp.status_code
    # A list of fragments, not `pending += chunk`: a 29-hour Twitch DVR
    # playlist is megabytes of text, and repeated += rebuilt the whole string
    # per chunk (quadratic). Join once per batch and keep only the unterminated
    # tail for the next one.
    pending: list[str] = []
    try:
        # Wall-clock watchdog: a stalled upstream (no bytes for 20s) aborts
        # the read instead of pinning a PREVIEW_EXECUTOR worker for libcurl's
        # whole 3600s low-speed window (see hls._iter_upstream_bounded).
        for chunk in _iter_upstream_bounded(
            resp, _UPSTREAM_PLAYLIST_DEADLINE_SEC, upstream_url[:80]
        ):
            if not chunk:
                continue
            pending.append(chunk.decode("utf-8", errors="replace"))
            buf = "".join(pending)
            if "\n" not in buf:
                pending = [buf]
                continue
            *lines, tail = buf.split("\n")
            pending = [tail]
            raw.extend(lines)
            raw_bytes += sum(len(l) + 1 for l in lines)
            if raw_bytes > _MAX_REWRITTEN_PLAYLIST_BYTES:
                raise RuntimeError(
                    f"Upstream playlist exceeds {_MAX_REWRITTEN_PLAYLIST_BYTES} byte cap",
                )
        rest = "".join(pending)
        if rest:
            raw.append(rest)
            raw_bytes += len(rest) + 1
    finally:
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    if not raw:
        raise RuntimeError("Upstream playlist is empty")
    session.touch()
    # Trim in RAW space, then rewrite only the kept tail: a live DVR is refetched
    # every few seconds while the player is open, and rewriting the whole DVR to
    # discard 99% of it was ~1 s of CPU per reload.
    trimmed = _trim_live_dvr_playlist("\n".join(raw) + "\n", session, upstream_url)
    out = bytearray()
    for line in trimmed.splitlines():
        row = (
            _rewrite_playlist_line(line, session, upstream_url, base, base_host) + "\n"
        ).encode("utf-8")
        if len(out) + len(row) > _MAX_REWRITTEN_PLAYLIST_BYTES:
            raise RuntimeError(
                f"Rewritten playlist exceeds {_MAX_REWRITTEN_PLAYLIST_BYTES} byte cap",
            )
        out.extend(row)
    try:
        from services.preview_timing import log_preview_timing

        _stage_done = time.monotonic()
        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="upstream_playlist",
            server_ms=(_stage_done - _stage_t0) * 1000.0,
            session_id=getattr(session, "session_id", "") or "",
            detail=(
                f"ttfb_ms={(_stage_headers - _stage_t0) * 1000.0:.0f} "
                f"body_ms={(_stage_done - _stage_headers) * 1000.0:.0f} "
                f"bytes={len(out)} status={status} "
                # fp, not just the first 60 chars: "is this the SAME url the
                # prewarm seeded?" cannot be answered from a shared prefix, and
                # byte size does not settle it either (a VOD master and its
                # picked variant differ by 100 KB+ without differing in kind).
                f"fp={_playlist_url_fp(upstream_url)} "
                f"{_playlist_motion(trimmed)} "
                f"url={upstream_url[:60]}"
            ),
        )
    except Exception:
        # Timing must never fail a fetch that already succeeded.
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return bytes(out), status
def _cache_path(session: PreviewSession, url: str) -> Path:
    digest = hashlib.sha256(url.encode()).hexdigest()[:32]
    path = urlparse(url).path.lower()
    if path.endswith(".m4s"):
        ext = ".m4s"
    elif path.endswith(".mp4"):
        ext = ".mp4"
    elif _is_playlist_url(url):
        ext = ".m3u8"
    else:
        ext = ".ts"
    return session.cache_dir / f"{digest}{ext}"
def _evict_cache_if_needed(session: PreviewSession) -> None:
    if session.cache_bytes <= SESSION_CACHE_MAX_BYTES:
        return
    files: list[tuple[float, Path, int]] = []
    for entry in session.cache_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            st = entry.stat()
            files.append((st.st_atime, entry, st.st_size))
        except OSError:
            continue
    files.sort(key=lambda t: t[0])
    for _atime, path, size in files:
        if session.cache_bytes <= SESSION_CACHE_MAX_BYTES:
            break
        try:
            path.unlink()
            session.cache_bytes = max(0, session.cache_bytes - size)
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
def _read_cache(session: PreviewSession, url: str) -> Optional[bytes]:
    path = _cache_path(session, url)
    if path.is_file():
        try:
            return path.read_bytes()
        except OSError:
            return None
    return None
def _write_cache(session: PreviewSession, url: str, data: bytes) -> None:
    if len(data) > MAX_SEGMENT_BYTES or _is_playlist_url(url):
        return
    path = _cache_path(session, url)
    try:
        path.write_bytes(data)
        session.cache_bytes += len(data)
        _evict_cache_if_needed(session)
    except OSError:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
def _warm_and_prewarm_session(session_id: str, crop_start: float) -> None:
    """Background: cache playlists + segments near trim start (off session-create hot path)."""
    try:
        from services.preview.hls import proxy_playlist

        session = get_session(session_id)
        if not session:
            return
        if getattr(session, "dash_window_hls", False):
            schedule_youtube_window_hls_mux(session_id)
            return
        try:
            if session.custom_master:
                pass  # synthetic master — entry URLs are multi-GB VOD files, never buffer
            else:
                proxy_playlist(session_id, session.master_url)
                if session.entry_url != session.master_url:
                    proxy_playlist(session_id, session.entry_url)
        except Exception as exc:
            logger.debug("Playlist warm skipped session=%s: %s", session_id[:8], exc)
        _prewarm_session(session_id, crop_start)
    except Exception as exc:
        logger.warning("Warm/prewarm failed session=%s: %s", session_id[:8], exc)
def _prewarm_session(session_id: str, crop_start: float) -> None:
    """Background: cache rewritten playlist + segments near trim start."""
    from services.preview.hls import _http_get_bytes, proxy_segment
    try:
        session = get_session(session_id)
        if not session:
            return
        # A synthetic master normally means the entry URL is a multi-GB media
        # file, and buffering that is exactly what this guard prevents. Twitch
        # VOD is the case that made the guard too broad: its master is synthetic
        # too (the variant list is rebuilt), but its entry URL is a real
        # `index-dvr.m3u8` — so the warm returned immediately and the player paid
        # the 278-430 KB media playlist itself, 1 090-1 313 ms of the arm.
        # Measured 2026-10-28 (session 2b435bdb): `preview master_synthetic`
        # followed by `upstream_playlist bytes=278810 server_ms=1250`, with no
        # prewarm line at all.
        if session.custom_master and not _is_playlist_url(session.entry_url):
            return

        # WHICH rung to warm is not a detail: it must be the rung the player
        # opens on, or the warm is a cache entry nobody reads.
        #
        # The player opens the LOWEST level `capLevelToPlayerSize` allows, and that
        # level is chosen from the session's own `prefer_height` — so the answer is
        # the ENTRY rung whenever the ask was honest about the box. Warming the
        # lowest level instead was measured wrong on 2026-10-28 (session 4e014277):
        # ask 360 -> entry `360p30/index-dvr.m3u8`, warm `160p30/index-dvr.m3u8`,
        # and the player asked for the rung the warm did NOT hold. The lowest rung
        # only wins when the ask is a cap nobody renders, which is the bug the
        # client-side height measurement now closes (§54.4/§54.7).
        open_rung = _prewarm_open_rung_url(session) or ""
        # THE FIRST FRAGMENT IS THE LOWEST RUNG, so the warm targets THAT rung.
        #
        # Measured 2026-10-30 (Twitch VOD 2913537299, session 26109fd6): the
        # served master carries 1080p/720p/480p/360p/160p; the player opened
        # 720p (`/resource?id=a60dfed8...`, BANDWIDTH 3417758 -> a 4.33 MB
        # ten-second fragment), this warm held the same 720p, every server leg
        # answered in 0-31 ms (`path=prefetch_hit`) and `canplay` still landed
        # 3.6 s after `session_ready`. The append and decode of that fragment IS
        # the cost. The client now pins the player to the cheapest mapped level
        # until the first frame is on screen (previewFirstFrameSeenRef in
        # src/App.tsx) and climbs afterwards, so the warm holds THAT rung.
        warm_url = ""
        for candidate in (open_rung, session.entry_url or ""):
            if candidate and _is_playlist_url(candidate):
                warm_url = candidate
                break
        if not warm_url:
            return
        if open_rung and open_rung != session.entry_url:
            logger.info(
                "prewarm follows the FIRST FRAME session=%s rung=%s entry=%s "
                "(the lowest rung holds the first fragment; the entry rung is the climb)",
                session_id[:8],
                _playlist_url_fp(open_rung),
                _playlist_url_fp(session.entry_url or ""),
            )

        raw, _, _, _ = _http_get_bytes(session, warm_url)
        if not raw:
            return

        text = raw.decode("utf-8", errors="replace")

        # Seed the player's own media-playlist request from the bytes already in
        # hand. The LIVE warm has done this since §16 (`_cache_playlist(rung,
        # _rewrite_playlist(...))`); the VOD/archive warm did not, so a completed
        # VOD downloaded its whole media playlist here and then threw the bytes
        # away — the player asked for the same URL seconds later and paid for it
        # a second time. Measured 2026-10-28 (§48.2, page timeline on the real
        # route): 429 960 B in 472-1 090 ms, on the arm that must fit in 3 s.
        # A completed VOD's playlist does not move, and `playlist_ttl_sec` is 30 s
        # for one (2 s only while it is still growing), so this is safe to keep.
        try:
            _seed_body = _rewrite_playlist(text, session, warm_url).encode("utf-8")
            _seeded = _cache_playlist(session, warm_url, _seed_body, time.time())
            # One line per warm: "did the seed land, and for WHICH upstream URL" is
            # the only way to tell a pointless seed (key mismatch with the player's
            # request) from a useful one. Kaput seeds fail silently by design.
            # `body_sid` / `cache_dict` are the two facts that tell a correct
            # session-scoped seed from a crossover (§56.1): the body must name
            # THIS session, and every playlist cached for this session must live
            # in one dict identity. Measured 2026-10-29: two sessions for the same
            # Twitch VOD were created ~50 ms apart, both seeded, and the later
            # session then SERVED a body naming the earlier one - which is the
            # `404 Unknown preview resource` class at its root.
            _body_sids = sorted({
                _m.group(1).decode("ascii", "replace")
                for _m in re.finditer(rb"/api/preview/hls/([0-9a-f]{8,})/", _seed_body)
            })
            logger.info(
                "prewarm playlist seed session=%s stored=%s fp=%s text_len=%d "
                "body_bytes=%d body_sid=%s cache_dict=%x url=%s",
                session_id[:8],
                _seeded,
                _playlist_url_fp(warm_url),
                len(text),
                len(_seed_body),
                ",".join(_body_sids) or "-",
                id(getattr(session, "rewritten_playlists", None) or {}),
                (warm_url or "")[:90],
            )
        except Exception as exc:  # noqa: BLE001 - a failed seed is just a cache miss
            # Logged at INFO, not DEBUG: a seed that never lands is invisible
            # otherwise, and an invisible seed reads exactly like a seed that
            # works. Measured 2026-10-28 - the first version logged at DEBUG and
            # the run showed "Prewarm done segments=5" with no seed line, which
            # could not be told apart from "no seed written at all".
            logger.info(
                "prewarm playlist seed FAILED session=%s url=%s err=%s: %s",
                session_id[:8], (warm_url or "")[:80],
                type(exc).__name__, exc,
            )
        inits, segments = _parse_playlist_assets(text, warm_url)
        targets: list[str] = list(dict.fromkeys(inits))

        if segments:
            idx = _segment_index_for_time(text, max(0.0, crop_start))
            idx = min(idx, len(segments) - 1)
            start = max(0, idx - 1)
            end = min(len(segments), start + PREWARM_SEGMENT_COUNT)
            targets.extend(segments[start:end])

        warmed_bytes = 0
        seg_targets = [t for t in targets if t not in set(inits)]
        for upstream in targets:
            try:
                body, _ctype, _headers, _status = proxy_segment(session_id, upstream)
            # survival guarantee for prewarm segment — best-effort; skip failed segments silently
            except Exception as exc:
                # best-effort — proxy_segment(session_id, upstream)
                logger.debug("Prewarm segment skipped %s: %s", upstream[:80], exc)
                continue
            if upstream in seg_targets:
                warmed_bytes += len(body)

        # THE SECOND SEGMENT IS THE FIRST FRAME (Twitch/Kick). Only after a SMALL
        # tail has been warmed, so YouTube keeps the single-fragment rule that
        # measurement gave it (see PREWARM_SEGMENT_COUNT).
        if segments and 0 < warmed_bytes <= PREWARM_SMALL_SEGMENT_BYTES:
            extra_start = min(len(segments), start + len(segments[start:end]))
            for upstream in segments[extra_start:extra_start + PREWARM_SMALL_EXTRA_COUNT]:
                try:
                    body, _ctype, _headers, _status = proxy_segment(session_id, upstream)
                except Exception as exc:  # noqa: BLE001 - the player can pay for it
                    logger.debug("Prewarm extra segment skipped %s: %s", upstream[:80], exc)
                    continue
                targets.append(upstream)
                if body:
                    logger.info(
                        "prewarm extra tail segment session=%s bytes=%d (small tail: "
                        "the player's first frame waits on this one)",
                        session_id[:8],
                        len(body),
                    )

        # THE CLIMB RUNG, LAST AND ONLY WHEN NOBODY ELSE WARMED IT.
        #
        # The first frame is pinned to the cheapest level (above), and the player
        # CLIMBS to `entry_url` as soon as a frame is on screen. `_warm_and_prewarm_session`
        # already proxies `entry_url` for a REAL master, so this exists for the
        # synthetic-master case (Twitch VOD), where that warm is skipped and the
        # climb leg paid the whole 278-430 KB / 1 090-1 313 ms media-playlist
        # fetch itself. It runs AFTER the first-frame fragments on purpose: a
        # click landing mid-warm must find the segments it waits for, never a
        # playlist it does not.
        entry_rung = session.entry_url or ""
        if (
            session.custom_master
            and entry_rung
            and entry_rung != warm_url
            and _is_playlist_url(entry_rung)
        ):
            try:
                from services.preview.hls import _playlist_cached

                if _playlist_cached(session, entry_rung) is None:
                    entry_raw, _, _, _ = _http_get_bytes(session, entry_rung)
                    if entry_raw and entry_raw.lstrip().startswith(b"#EXTM3U"):
                        entry_text = entry_raw.decode("utf-8", errors="replace")
                        if "#EXT-X-STREAM-INF" not in entry_text:
                            _cache_playlist(
                                session,
                                entry_rung,
                                _rewrite_playlist(entry_text, session, entry_rung).encode("utf-8"),
                                time.time(),
                            )
                            logger.info(
                                "prewarm climb rung seeded session=%s fp=%s bytes=%d",
                                session_id[:8],
                                _playlist_url_fp(entry_rung),
                                len(entry_raw),
                            )
            except Exception as exc:  # noqa: BLE001 - the climb can pay its own way
                logger.debug("prewarm climb rung skipped %s: %s", entry_rung[:80], exc)

        logger.info(
            "Prewarm done session=%s segments=%d inits=%d at=%.1fs",
            session_id[:8],
            len(targets) - len(inits),
            len(inits),
            crop_start,
        )
    # survival guarantee for prewarm — best-effort; warn on failure but don't abort session creation
    except Exception as exc:
        # best-effort — )
        logger.warning("Prewarm failed session=%s: %s", session_id[:8], exc)
def _live_prewarm_targets(
    text: str,
    base_url: str,
    edge_count: int = PREWARM_SEGMENT_COUNT,
    sync_count: int = LIVE_PREWARM_SYNC_COUNT,
) -> Tuple[List[str], List[str]]:
    """(inits, segments) that a live player requests FIRST, in request order.

    NOT the head of the playlist. A live media playlist is a sliding window: its
    first line is the OLDEST segment still in the window, which no player ever
    asks for on open. hls.js here opens at ``startLevel: 0`` (lowest rung) with
    ``liveSyncDurationCount: 3`` (LivePlayerPopup.tsx), so the one fragment that
    gates first frame sits ``sync_count`` segments behind the edge. The tail is
    therefore warmed, sized to span the hover->click gap (~edge_count segment
    durations of wall clock) so both the sync point and an edge snap are covered.

    Pure and local: the caller owns the network, this owns "which URLs".
    """
    inits, segments = _parse_playlist_assets(text, base_url)
    if not segments:
        return inits, []
    span = max(1, edge_count, sync_count + 1)
    tail = segments[max(0, len(segments) - span):]
    # ORDER MATTERS (2026-10-30): the player blocks on the sync point and on
    # nothing else, so that fragment is warmed FIRST and alone, and the rest of
    # the tail follows it. Measured cost of not doing this: five 4-11 MB
    # googlevideo fragments fetched at once, so the one the player joins
    # finished last (`segment_serve body_ms=2500` for a fragment that a lone
    # fetch pulls in 234-400 ms on the same box).
    ordered: List[str] = []
    if len(tail) > sync_count:
        ordered.append(tail[len(tail) - 1 - sync_count])
    ordered.extend(reversed([u for u in tail if u not in ordered]))
    # dict.fromkeys keeps first-seen order and drops duplicates (a live window
    # can repeat a URL right after a discontinuity).
    return list(dict.fromkeys(inits)), list(dict.fromkeys(ordered))
def _prewarm_live_edge(session_id: str, edge_count: int = PREWARM_SEGMENT_COUNT) -> None:
    """Background: cache the playlist + segments a live click blocks on.

    ``create_live_session`` used to warm the master playlist and the ~720p rung,
    and no segments at all. But the player opens on the LOWEST rung and, after
    the master (cached) and the rung playlist (0.5 s TTL, so usually refetched),
    it blocks on its first fragments — cold upstream fetches of the two terms
    that dominated click->first-frame. Published segment URLs are immutable, so
    their bytes stay valid for the session's whole life: warming them ONCE
    removes those fetches from every open that follows, warm opens included.

    Best-effort by construction: every failure is logged at debug and swallowed
    — an unreachable edge must never fail a create that already answered 200.
    """
    from services.preview.hls import (
        _http_get_bytes,
        fetch_playlist_joining_inflight,
        proxy_segment,
    )

    try:
        session = get_session(session_id)
        if not session or not session.is_live or session.closed:
            return
        master = session.master_url or ""
        text = session.master_text or ""
        if not text:
            # NOT THROUGH `proxy_playlist` EITHER (measured 2026-11-01): the
            # served body is the REWRITTEN DVR, which on a 6-hour YouTube live
            # is 654 KB of local-URL lines - the prewarm then took 10 172 ms and
            # the body was refused by the cache byte cap, i.e. slower AND still
            # uncached. The prewarm only needs the raw manifest, and it must not
            # be the slowest thing on the click path.
            raw = fetch_playlist_joining_inflight(session, master)
            if not raw:
                return
            text = raw.decode("utf-8", errors="replace")
            session.master_text = text
        # prefer_height=0 has no exact match and nothing at-or-below it, so
        # _pick_preview_variant falls through to its lowest-height branch —
        # exactly the rung hls.js opens on. (prefer 720 would warm a rung the
        # first frame never asks for.)
        rung = master
        if "#EXT-X-STREAM-INF" in text:
            rung = _pick_preview_variant(text, master, 0) or master
        if rung == master:
            # A YouTube live entry IS its own media playlist: the master body is
            # already the rung body, and fetching it a second time here was a
            # third duplicate of the same ~9 KB playlist per create.
            media_text = text
        else:
            media, _, _, _ = _http_get_bytes(session, rung)
            if not media or not media.lstrip().startswith(b"#EXTM3U"):
                return
            media_text = media.decode("utf-8", errors="replace")
        if "#EXT-X-STREAM-INF" in media_text:
            return  # still a master (nested resolution) — nothing to warm
        inits, segments = _live_prewarm_targets(media_text, rung, edge_count)
        if not segments:
            return
        head_len = len(dict.fromkeys(inits)) + 1  # init(s) + the sync point
        # Seed the browser's first media-playlist request from the text already
        # in hand, the same way _resolve_preview_entry seeds the master: no
        # second upstream fetch. The 0.5 s live TTL means this only wins when the
        # click lands inside that window — the segments below are the durable
        # part, this is the free part.
        try:
            _cache_playlist(
                session, rung, _rewrite_playlist(media_text, session, rung), time.time()
            )
        except Exception:  # noqa: BLE001 - a seed that fails is just a cache miss
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        stored = 0
        # PARALLEL (2026-10-27): this loop used to fetch the targets ONE BY ONE,
        # and that serialisation was being paid by the PLAYER, not just by the
        # warm. proxy_segment is single-flight per upstream URL, so the first
        # fragment hls.js asks for often lands on a fetch this thread already
        # owns - the player then waits for the leader (hls.py:750). Warmed
        # serially, that wait was the SUM of every fragment queued ahead of it:
        # measured this session, `live edge prewarm ... segments=5/5` completed
        # 6.2 s after session create, and a pinned live arm failed at 3794 ms
        # while the same arm measured 184-944 ms when the warm had finished
        # first. Independent upstream GETs have no ordering requirement, so a
        # join now costs one fetch instead of the queue.
        targets = list(dict.fromkeys(list(inits) + list(segments)))
        t0 = time.monotonic()
        per_fetch: List[str] = []
        if targets:
            # The head of `targets` is the init + the ONE fragment the player
            # blocks on. It is fetched with no competitor, because a fetch that
            # shares the link with four other multi-MB GETs is what the click
            # ends up joining (measured: 2.5 s for 3.7 MB through this path vs
            # 234 ms for the same bytes alone).
            head, rest = targets[: head_len], targets[head_len:]
            for upstream in head:
                try:
                    proxy_segment(session_id, upstream)
                    stored += 1
                    per_fetch.append(f"ok={int((time.monotonic() - t0) * 1000)}ms")
                except Exception as exc:  # noqa: BLE001 - one bad fragment skips itself
                    logger.debug("live edge prewarm skipped %s: %s", upstream[:80], exc)
            if rest:
                with ThreadPoolExecutor(
                    max_workers=min(len(rest), PREWARM_PARALLELISM),
                    thread_name_prefix=f"live-warm-{session_id[:6]}",
                ) as pool:
                    futures = [
                        (upstream, pool.submit(proxy_segment, session_id, upstream))
                        for upstream in rest
                    ]
                    for upstream, fut in futures:
                        try:
                            fut.result()
                            stored += 1
                            per_fetch.append(
                                f"ok={int((time.monotonic() - t0) * 1000)}ms"
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.debug(
                                "live edge prewarm skipped %s: %s", upstream[:80], exc
                            )
        logger.info(
            "live edge prewarm session=%s rung=%s segments=%d/%d wall=%dms",
            session_id[:8],
            rung.rsplit("/", 1)[-1][:40],
            stored,
            len(targets),
            int((time.monotonic() - t0) * 1000),
        )
    except Exception as exc:  # noqa: BLE001 - background warm never raises
        logger.debug("live edge prewarm failed session=%s: %s", session_id[:8], exc)
def _heights_from_master_text(text: str) -> List[int]:
    heights: List[int] = []
    for line in text.splitlines():
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        res_m = _RESOLUTION_RE.search(line)
        if res_m:
            height = int(res_m.group(2))
            if height > 0:
                heights.append(height)
    return sorted(set(heights))
def session_quality_labels(session: PreviewSession) -> List[str]:
    """Human-readable quality tiers for the preview quality menu."""
    heights = session_variant_heights(session)
    if not heights:
        return []
    labels: List[str] = []
    for height in heights:
        label = f"{height}p"
        if label not in labels:
            labels.append(label)
    return labels
def session_variant_heights(session: PreviewSession) -> List[int]:
    if _session_not_playable(session):
        # Pending create: no upstream master exists yet. Without this guard the
        # fallback below fetches an EMPTY master_url on every status/poll call.
        return []
    heights = sorted({h for h, _ in session.variant_entries if h > 0})
    if heights:
        return heights
    if session.custom_master:
        heights = _heights_from_master_text(session.custom_master)
        if heights:
            return heights
    # LIVE: the master text is already in memory (the background resolve stores
    # it as `master_text`), so parsing it costs nothing. Falling through to the
    # network below put a FULL COLD UPSTREAM PLAYLIST FETCH on the click's
    # critical path — inside POST /api/preview/live — for a value that comes
    # back EMPTY for a single-rung live master. MEASURED 2026-10-26: a YouTube
    # live master is 117-423 KB and 535-838 ms backend-only, and the field it
    # produced was []; in the page the same fetch was 2.5-8.2 s of the POST and
    # the player then fetched the identical URL again for itself.
    if getattr(session, "is_live", False):
        text = getattr(session, "master_text", None) or ""
        if text:
            return _heights_from_master_text(text)
        return []
    if session.kind == "hls":
        try:
            text = get_master_playlist(session.session_id)
            heights = _heights_from_master_text(text)
            if heights:
                return heights
        # survival guarantee for height detection — best-effort; returns empty list on failure
        except Exception:
            # best-effort — return heights
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    if session.kind == "progressive" and session.entry_url:
        m = re.search(r"/(\d{3,4})/", session.entry_url)
        if m:
            return [int(m.group(1))]
    return []
def session_active_height(session: PreviewSession) -> int:
    if session.variant_entries and session.entry_url:
        for height, url in session.variant_entries:
            if url == session.entry_url and height > 0:
                return height
    m = re.search(r"/(\d{3,4})/", session.entry_url or "")
    if m:
        return int(m.group(1))
    return 0
def set_session_prefer_height(session_id: str, prefer_height: int) -> PreviewSession:
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.prefer_height == prefer_height:
        return session
    session.prefer_height = prefer_height
    if session.platform == "YouTube":
        if getattr(session, "dash_window_hls", False):
            _refresh_youtube_window_hls_urls(session, prefer_height=prefer_height)
            _clear_youtube_mux_cache(session)
            _clear_youtube_window_hls_cache(session)
            session.resource_map = {
                k: v
                for k, v in session.resource_map.items()
                if not k.startswith(WINDOW_HLS_MARKER)
            }
            session.custom_master = _build_youtube_window_hls_master(session)
            schedule_youtube_window_hls_mux(session_id)
        else:
            _refresh_youtube_preview_urls(session, prefer_height=prefer_height)
            if session.variant_entries:
                picked = _pick_variant_by_height(session.variant_entries, prefer_height)
                if picked:
                    session.entry_url = picked
                    session.allowed_hosts.update(_hosts_for_url(picked))
        session.touch()
        return session
    if session.variant_entries:
        picked = _pick_variant_by_height(session.variant_entries, prefer_height)
        if not picked:
            raise ValueError("No preview variant for requested height")
        session.entry_url = picked
        session.allowed_hosts.update(_hosts_for_url(picked))
        session.touch()
        return session
    if session.kind != "progressive":
        raise ValueError("Preview session has no quality variants")
    raise ValueError("No preview variant for requested height")
def resolve_upstream(session_id: str, resource_id: Optional[str]) -> str:
    """Resolve a preview resource URL — only IDs registered in session.resource_map.

    For window HLS resource IDs (``window-playlist``, ``window-seg-NNN``) we
    lazily re-register before lookup so hot-mux or refresh paths don't 404 on
    stale IDs.
    """
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not resource_id:
        raise ValueError("Missing preview resource id")
    if getattr(session, "dash_window_hls", False) and (
        resource_id == WINDOW_HLS_PLAYLIST_RESOURCE
        or resource_id == "init.mp4"
        or resource_id.startswith(WINDOW_HLS_SEGMENT_RESOURCE_PREFIX)
    ):
        _register_youtube_window_hls_resources(session)
    if (
        resource_id == REPLAY_PLAYLIST_RESOURCE
        and REPLAY_PLAYLIST_RESOURCE not in session.resource_map
    ):
        # Live DVR archives resolve lazily — the first replay request (the
        # frontend's rail warm) triggers the GQL/Kick probe off the playback
        # critical path. No archive → 404 → the rail stays off, as before.
        _manager._ensure_live_archive(session)
    upstream = session.resource_map.get(resource_id)
    if not upstream and session.custom_master:
        _rebuild_synthetic_resource_map(session)
        upstream = session.resource_map.get(resource_id)
    if not upstream and _is_synthetic_resource_id(resource_id):
        # MEASURED (2026-10-12): the player was handed a master whose variant URI
        # is a resource id from an OLD extract. The id is a sha256 prefix of the
        # upstream URL, so every fresh extract (stale-URL recovery, the window-HLS
        # fallback, a re-resolve on a rehydrated session) invalidates the IDs in a
        # master the browser already fetched - and every segment then 404s
        # "Unknown preview resource". That is the user-facing failure: the preview
        # loads nothing, forever. A stale synthetic id is a RE-RESOLVE, not a dead
        # player: serve the session's current variant so the segment the player
        # asked for actually streams.
        current = _current_variant_for_session(session, resource_id)
        if current:
            logger.warning(
                "preview resource %s... is stale (master predates the current URLs); "
                "serving the current variant instead of 404ing",
                resource_id[:8],
            )
            upstream = current
    if not upstream:
        # NAME THE ID. The 404 that killed a live preview (2026-10-31, the
        # owner's own session: video played, the popup painted its error, then
        # froze on a still frame) was logged as "Unknown preview resource" with
        # no id, so the request that failed could not be identified at all. A
        # dead resource is diagnosable only if the log says WHICH one.
        logger.warning(
            "preview resource %r is not registered (sid=%s kind=%s live=%s "
            "window_hls=%s registered=%d)",
            resource_id,
            session_id[:8],
            getattr(session, "kind", "?"),
            bool(getattr(session, "is_live", False)),
            bool(getattr(session, "dash_window_hls", False)),
            len(session.resource_map),
        )
        raise ValueError(f"Unknown preview resource: {resource_id}")
    return upstream


def _is_synthetic_resource_id(resource_id: str) -> bool:
    """True for synthetic-master ids only (16 hex chars = sha256 prefix).

    Window-HLS (``window-playlist``, ``window-seg-NNN``, ``init.mp4``) and replay
    ids are named markers and must never take the stale-id path: they have their
    own lazy re-registration above.
    """
    return len(resource_id) == 16 and all(c in "0123456789abcdef" for c in resource_id)


def _current_variant_for_session(
    session: PreviewSession, resource_id: str
) -> Optional[str]:
    """The current URL for the variant a STALE master still names, or None.

    googlevideo URLs are signed and short-lived, so a master the browser already
    fetched names sha256 digests of URLs from an older extract. This is the
    self-healing half of that: same height the master advertised, current URL.

    Only IDs that this session's MASTER TEXT names may be resolved - anything
    else stays a 404 (see resolve_upstream's contract: "only IDs registered in
    session.resource_map"). An id invented or replayed by a client must not buy
    media, and a height the master never advertised must not be served silently.
    """
    master = session.custom_master or ""
    marker = "id=%s" % resource_id
    if resource_id not in master or marker not in master:
        return None
    shipped = 0
    for line in master.splitlines():
        if line.startswith("#EXT-X-STREAM-INF"):
            m = _RESOLUTION_RE.search(line)
            if m:
                shipped = int(m.group(2))
        elif marker in line:
            break
    entries = [
        (int(h), u)
        for h, u in (getattr(session, "variant_entries", None) or [])
        if u
    ]
    if not entries:
        return session.entry_url or None
    if shipped:
        for h, u in entries:
            if h == shipped:
                return u
        logger.warning(
            "preview resource %s... names height %s the session no longer offers; "
            "serving the nearest current variant",
            resource_id[:8],
            shipped,
        )
        return min(entries, key=lambda hu: abs(hu[0] - shipped))[1]
    prefer = int(getattr(session, "prefer_height", 0) or 0)
    if prefer:
        return min(entries, key=lambda hu: abs(hu[0] - prefer))[1]
    return max(entries, key=lambda hu: hu[0])[1]
    entries = [
        (int(h), u)
        for h, u in (getattr(session, "variant_entries", None) or [])
        if u
    ]
    if not entries:
        return session.entry_url or None
    prefer = int(getattr(session, "prefer_height", 0) or 0)
    if prefer:
        return min(entries, key=lambda hu: abs(hu[0] - prefer))[1]
    return max(entries, key=lambda hu: hu[0])[1]
def get_master_playlist(session_id: str) -> str:
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    from services.preview.hls import proxy_playlist

    if session.custom_master:
        return session.custom_master
    body, _, _, _ = proxy_playlist(session_id, session.master_url)
    return body.decode("utf-8")
_manager = PreviewManager()
_cleanup_stale_sessions = _manager._cleanup_stale_sessions
delete_session = _manager.delete_session
get_session = _manager.get_session
create_session = _manager.create_session
create_live_session = _manager.create_live_session
peek_session = _manager.peek_session


# --- Instant (pending) create ------------------------------------------------
#
# MEASURED 2026-10-21: a cold YouTube click held POST /api/preview/session for
# 10.4-13.6 s through the Vite proxy (7.8 s in isolation). Every way of cutting
# that on the *response* alone made it worse: the 4 s cap failed 100% of cold
# clicks, the 8 s cap killed the 10-13 s ones, and 15 s only made the failure
# rarer. The wait was never the extract's fault — it is the honest duration of
# an unauthenticated YouTube resolve. The defect was putting it in front of the
# user's click.
#
# So the click registers the session FIRST and answers immediately; the resolve
# runs on its own small pool and its result is adopted under the same id. The
# client already had to poll /status before attaching (window-HLS attaches an
# EMPTY playlist otherwise), so nothing new is asked of it — and no budget is
# guessed: `_PREVIEW_PENDING_INLINE_WAIT_SEC` is only how long the POST is
# willing to wait for a WARM resolve to finish, not a timeout on the work.
#
# Measured 2026-10-26, real clicks through the Vite proxy (PREVIEW_TIMING
# platform=YouTube surface=server event=session_created): server_ms 2516 /
# 2625 / 2500 / 2875 / 3360 / 3921 while the same sessions' resolves were
# still running at 32-38 s (event=session_resolve_failed open_ms=31976 /
# 38075). A warm snapshot lands in 0-47 ms and a cold YouTube resolve cannot
# land in 2.5 s, so that wait was paid IN FULL on every cold click and
# returned `resolving=true` anyway - the whole 3 s preview budget, spent to
# learn nothing. `done.wait()` returns the moment the resolve lands, so the
# value only has to cover the warm case it was written for. Measured 2026-11-01
# on two never-previewed videos: this wait was 300 ms of the POST's 313 / 329 /
# 375 ms — i.e. the whole of it, paid on every cold click to learn nothing.
# 80 ms is still ~1.7x the slowest measured snapshot hit (47 ms), so a warm body
# still comes back complete in one round trip; a cold click answers in ~35-80 ms
# and the client's existing poll path (App.tsx `res.resolving === true`) carries
# the resolve, with the status endpoint reporting `resolve_error` for failures.
_PREVIEW_PENDING_INLINE_WAIT_SEC = 0.08
# FIRST-OUTPUT CEILING for a pending resolve, not a wall clock on the work.
# The owner's sentence is "e para de fazer timeout. e fail fast ou sucesso": a
# preview that produces NO event at all must produce an honest failure with a
# name, instead of sitting in a spinner. Measured 2026-10-26: one VOD rep out of
# four hung for 30 s while the other three finished in 1.0-4.6 s, i.e. a wait
# that could be silent indefinitely. 15 s is above the documented honest cost of
# a cold resolve (8-13 s) so it never converts a slow success into a failure;
# what it removes is the unbounded case.
_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC = 15.0
# The error carries the silence in its own text, so a log line or a client
# banner cannot confuse it with "the video is gone" or "the gate is armed".
PREVIEW_NO_OUTPUT_ERROR = "PreviewNoOutput: no media event within {ms} ms"


def _bounded_future(fut, stage: str, ceiling_s: float, session=None) -> bool:
    """Wait on a future under a FIRST-OUTPUT CEILING instead of forever.

    Defect by form: every `.result()` inside the preview path used to be
    unbounded, so a wedged upstream CDN fetch could hold a pool worker - and,
    through `ThreadPoolExecutor.__exit__`'s `shutdown(wait=True)`, the thread
    that called it - indefinitely. A future without a timeout is a wedge
    waiting for a slow Tuesday, whether or not it happened to wedge today.

    Returns True when the future produced a value (or raised - its exception is
    deliberately swallowed, the caller owns the result), False when the ceiling
    expired. On expiry the silence is NAMED with its stage, and recorded on the
    session when one is supplied, so the status surface cannot report all-green.
    """
    try:
        fut.result(timeout=ceiling_s)
        return True
    except FuturesTimeout:
        ms = int(ceiling_s * 1000)
        msg = PREVIEW_NO_OUTPUT_ERROR.format(ms=ms) + f" (stage={stage})"
        if session is not None:
            try:
                session.live_upstream_error = msg[:240]
            except Exception:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        logger.warning(
            "preview stage %s produced no output within %d ms - not waiting further",
            stage,
            ms,
        )
        return False
    except Exception:
        return True
# The resolve pool is deliberately separate from PREVIEW_EXECUTOR: a pending
# resolve is not on any request's critical path, and PREVIEW_EXECUTOR workers
# are what the attach/segment requests need.
_PENDING_RESOLVE_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="preview-pending"
)
_PENDING_ADOPT_LOCK = threading.Lock()


def _pending_session_shell(
    url: str,
    crop_start: float,
    crop_end: float,
    prefer_height: int,
) -> PreviewSession:
    """A registered, not-yet-resolved session that the client can already hold."""
    import tempfile

    session_id = secrets.token_hex(8)
    # A REAL directory, never the dataclass default `Path()` — that is ".", and
    # _finalize_delete rmtrees cache_dir: deleting a pending session would have
    # tried to wipe the process CWD. Cheap and disposable; adoption removes it.
    shell_cache = Path(tempfile.mkdtemp(prefix="vodrip-pending-"))
    shell = PreviewSession(
        session_id=session_id,
        vod_url=url,
        master_url="",
        entry_url="",
        platform=detect_platform(url),
        crop_start=crop_start,
        crop_end=crop_end,
        prefer_height=prefer_height or 360,
        kind="hls",
        mux_status="pending",
        cache_dir=shell_cache,
        resolving=True,
        resolve_error=None,
    )
    shell.timing_created_mono = time.monotonic()
    # NO _cleanup_stale_sessions() and NO _persist_sessions() here. Both take
    # the manager lock and the second serialises every session to JSON; a
    # channel warm wave keeps hundreds of sessions alive, so paying that on the
    # user's click path bought nothing (create_session does its own sweep a few
    # milliseconds later) and cost the media plane its responsiveness.
    with _manager._lock:
        _manager._sessions[session_id] = shell
    return shell


def _adopt_resolved_session(shell: PreviewSession, resolved: PreviewSession) -> None:
    """Move a finished resolve's state onto the shell WITHOUT changing its id.

    The id must survive: the client already holds master/playback URLs built
    from it. The shell also keeps its own TTL clock and its closed flags.
    """
    keep = {
        "session_id", "last_access", "closed", "closed_at",
        "timing_created_mono", "resolving", "resolve_error", "resolve_exc",
    }
    shell_cache = shell.cache_dir
    with _PENDING_ADOPT_LOCK:
        state = {
            k: v for k, v in vars(resolved).items() if k not in keep
        }
        vars(shell).update(state)
        shell.resolving = False
        shell.resolve_error = None
    # The placeholder dir from the shell is not the resolved one — drop it, or
    # every pending click leaves an empty temp directory behind.
    try:
        if shell_cache != shell.cache_dir and shell_cache.is_dir():
            shutil.rmtree(shell_cache, ignore_errors=True)
    except OSError:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    old_id = resolved.session_id
    if old_id != shell.session_id:
        # The resolve built several values with ITS OWN id baked in: the
        # synthetic master's resource URLs and `master_url` (which the proxy
        # re-fetches for sessions without a custom master). Adoption changes
        # the id the client holds, so those must follow it — otherwise the
        # master loads and every segment 404s: the player sits at readyState 0
        # with no error (measured 2026-10-21 on the first browser click after
        # adoption).
        #
        # EXPLICIT field list, never a blanket walk: `cache_dir` and
        # `cached_progressive_path` are filesystem paths that contain the id as
        # a DIRECTORY NAME, and rewriting them would point at a directory that
        # does not exist.
        for attr in ("master_url", "entry_url", "custom_master"):
            value = getattr(shell, attr, None)
            if isinstance(value, str) and old_id in value:
                setattr(shell, attr, value.replace(old_id, shell.session_id))
        resource_map = getattr(shell, "resource_map", None)
        if isinstance(resource_map, dict):
            shell.resource_map = {
                key: (value.replace(old_id, shell.session_id)
                      if isinstance(value, str) else value)
                for key, value in resource_map.items()
            }
        # The rewritten playlists came across by REFERENCE from `resolved`, and
        # every line in them already names the OLD id. Missing this is the root of
        # §56.1: the shell then served a media playlist whose segment URLs pointed
        # at the session that no longer exists, the page requested them, and each
        # one answered `404 Unknown preview resource` — while the preview itself
        # was healthy. Two call sites were patched around the symptom (§56,
        # `578bdb1` + `545de81`) before this line existed.
        # MEASURED 2026-10-29 with the body-sid audit (`/api/health`
        # playlist_foreign_audits): 9 foreign serves in one batch, every one of
        # them exactly this pair — shell `f2a166d8` serving bodies rewritten for
        # `2dbdc908`, `5be707ad` for `cb280f6b`, `a1a24ee8` for `8372f74f`,
        # `d8b07c9e` for `57d4497d` — and the seed lines showed both ids sharing
        # one `rewritten_playlists` identity, which is what adoption does.
        old_bytes = old_id.encode("ascii", "ignore")
        new_bytes = shell.session_id.encode("ascii", "ignore")
        cached = getattr(shell, "rewritten_playlists", None)
        if isinstance(cached, dict) and old_bytes:
            fixed: Dict[str, Tuple[bytes, float]] = {}
            for key, entry in list(cached.items()):
                try:
                    body, stamp = entry
                except (TypeError, ValueError):
                    fixed[key] = entry  # unknown shape: leave it alone
                    continue
                if isinstance(body, (bytes, bytearray)) and old_bytes in body:
                    body = bytes(body).replace(old_bytes, new_bytes)
                fixed[key] = (body, stamp)
            shell.rewritten_playlists = fixed
    # Drop the duplicate registration. Do NOT delete_session(): that schedules
    # an rmtree of cache_dir, which the shell now owns (both point at the same
    # directory). The background mux jobs the resolve started are re-armed
    # below under the shell's id.
    if resolved.session_id != shell.session_id:
        with _manager._lock:
            _manager._sessions.pop(resolved.session_id, None)
    if getattr(shell, "closed", False):
        # Closed while the resolve was landing: the registry no longer holds
        # this object, so nothing will ever serve from it — free the bytes
        # instead of leaking a full session until the TTL sweep.
        shutil.rmtree(shell.cache_dir, ignore_errors=True)
        return
    if getattr(shell, "dash_window_hls", False):
        schedule_youtube_window_hls_mux(shell.session_id)
    elif _youtube_entry_needs_mux(shell):
        schedule_youtube_preview_mux(shell.session_id)
    # The resolve's own `_warm_and_prewarm_session` thread was keyed to the id
    # we just dropped, so it no-ops on lookup. Re-arm the prewarm for the id the
    # client actually holds — without it the first segment is fetched by the
    # player's first playlist request instead of being on disk.
    threading.Thread(
        target=_warm_and_prewarm_session,
        args=(shell.session_id, float(getattr(shell, "crop_start", 0.0) or 0.0)),
        daemon=True,
        name=f"pending-prewarm-{shell.session_id[:8]}",
    ).start()


def _resolve_pending_session(
    shell: PreviewSession,
    url: str,
    crop_start: float,
    crop_end: float,
    prefer_height: int,
) -> None:
    # The resolve's own duration, so a client-side `open_ms` that outruns the
    # POST can be attributed to the resolve instead of guessed at.
    _resolve_started = time.monotonic()
    try:
        resolved = _manager.create_session(
            url,
            crop_start,
            crop_end,
            prefer_height=prefer_height,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced through /status
        logger.warning(
            "preview pending resolve failed url=%s: %s: %s",
            url[:100],
            type(exc).__name__,
            str(exc)[:300],
        )
        shell.resolve_error = f"{type(exc).__name__}: {exc}"[:400]
        shell.resolve_exc = exc
        shell.mux_status = "error"
        shell.resolving = False
        return
    try:
        _adopt_resolved_session(shell, resolved)
        # The player's FIRST read of a progressive session opens the upstream
        # connection itself (measured 2026-10-31: first range 3 058 ms, next
        # 64 KB 99 ms). That cost is the connection, so it belongs in the
        # background the moment the URL exists - `_kick_upstream_connection_warm`
        # was only reached from the mux->progressive switch, never from a
        # session that resolved straight to progressive (the card's path).
        if (getattr(shell, "kind", "") or "") == "progressive":
            _kick_upstream_connection_warm(shell)
        from services.preview_timing import log_preview_timing

        log_preview_timing(
            platform=getattr(shell, "platform", "") or "",
            surface="server",
            event="session_resolved",
            server_ms=(time.monotonic() - _resolve_started) * 1000.0,
            session_id=shell.session_id,
            detail="kind=%s" % (getattr(shell, "kind", "") or ""),
        )
    except Exception:  # noqa: BLE001 - never leave a shell resolving forever
        logger.warning(
            "preview pending adopt failed sid=%s", shell.session_id[:8], exc_info=True
        )
        shell.resolve_error = "preview session could not be adopted"
        shell.mux_status = "error"
        shell.resolving = False
        return


def create_session_pending(
    url: str,
    crop_start: float = 0.0,
    crop_end: float = 0.0,
    prefer_height: int = 360,
    origin: str = "user",
    inline_wait_sec: float = _PREVIEW_PENDING_INLINE_WAIT_SEC,
) -> PreviewSession:
    """Register a preview session NOW, resolve it on a worker.

    Returns in ~inline_wait_sec worst case (2 s). The returned object mutates in
    place: `resolving` flips to False when the resolve lands, and every field
    the response builder reads (variant_heights, trim_timeline, mux bounds,
    duration) is filled then. A warm click — snapshot hit, Twitch, Kick — still
    completes inline and returns a fully-resolved session, so no client path
    changes for it.
    """
    prefer_height = prefer_height or 360
    shell = _pending_session_shell(url, crop_start, crop_end, prefer_height)
    done = threading.Event()

    # FIRST-OUTPUT CEILING. Started before the work is submitted, so it covers a
    # resolve that never starts (starved pool) exactly as it covers one that
    # starts and goes silent. It fails the SESSION, not the thread: the resolve
    # may still land afterwards and adopt, and a late success is not discarded.
    def _fail_silent() -> None:
        if not getattr(shell, "resolving", False):
            return
        ms = int(_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC * 1000)
        shell.resolve_error = PREVIEW_NO_OUTPUT_ERROR.format(ms=ms)
        shell.resolving = False
        logger.warning(
            "preview resolve produced no output in %d ms - failing it (url=%s)",
            ms,
            url[:90],
        )

    ceiling = threading.Timer(_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC, _fail_silent)
    ceiling.daemon = True
    ceiling.start()

    def _job() -> None:
        try:
            _resolve_pending_session(shell, url, crop_start, crop_end, prefer_height)
        finally:
            ceiling.cancel()
            done.set()

    _PENDING_RESOLVE_EXECUTOR.submit(_job)
    done.wait(max(0.0, inline_wait_sec))
    return shell

if __name__ == "__main__":
    assert _formats_are_dash_https([{"protocol": "https", "url": "https://x/v.mp4"}])
    assert not _formats_are_dash_https(
        [{"protocol": "m3u8_native", "url": "https://x/m.m3u8"}]
    )
    # self-check — YouTube segments must not be classified as playlists
    assert not _is_playlist_url(
        "https://rr1---sn.example.googlevideo.com/videoplayback/id/x/itag/231"
        "/source/youtube/playlist/index.m3u8/seg.ts"
    )
    assert _is_playlist_url(
        "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/master.m3u8"
    )
    assert _clamp_range_header("bytes=8388608-8454143", 3697756) == "bytes=3435612-3697755"
    assert preview_mux_ready(
        PreviewSession(
            session_id="x",
            vod_url="",
            master_url="",
            entry_url="",
            platform="Kick",
        )
    )
    _window_pl_sess = PreviewSession(
        session_id="x",
        vod_url="",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=60,
        custom_master="#EXTM3U\n",
    )
    _window_pl_sess.dash_window_hls = True  # dynamic attr
    assert not preview_playlist_ready(_window_pl_sess)
    # mux_ready requires on-disk seg0; custom_master alone does not flip mux_ready
    assert not preview_mux_ready(_window_pl_sess)
    assert not preview_segment_buffer_ready(_window_pl_sess)
    assert _bytes_response_for_range(b"abcdef", "bytes=1-3")[2] == 206
    assert issubclass(PreviewMuxPending, RuntimeError)
    _dash_only = {
        "formats": [
            {
                "height": 720,
                "protocol": "https",
                "url": "https://x/v.mp4",
                "acodec": "none",
            },
            {
                "height": 480,
                "protocol": "https",
                "url": "https://x/v2.mp4",
                "acodec": "none",
            },
        ],
    }
    assert _youtube_info_is_dash_only_progressive(_dash_only)
    assert not _youtube_info_is_dash_only_progressive(
        {
            "formats": [
                {"height": 720, "protocol": "m3u8_native", "url": "https://x/m.m3u8"}
            ],
        }
    )
    assert _youtube_needs_dash_window_hls(
        _dash_only["formats"],
        {"_preview_audio_format": {"url": "https://x/a.m4a"}},
        crop_span_sec=30,
    )
    assert _youtube_needs_dash_window_hls(
        _dash_only["formats"],
        {"_preview_audio_format": {"url": "https://x/a.m4a"}},
        crop_span_sec=120,
    )
    assert not _youtube_needs_dash_window_hls(_dash_only["formats"], {})
    _window_sess = PreviewSession(
        session_id="x",
        vod_url="https://www.youtube.com/watch?v=x",
        platform="YouTube",
        master_url="",
        entry_url="https://example.com/v",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=25,
    )
    _window_sess.dash_window_hls = True  # dynamic attr
    _pl = _build_youtube_window_hls_master(_window_sess)
    assert _pl.startswith("#EXTM3U") and "window-playlist" in _pl
    assert _pl.splitlines()[3].startswith("#EXT-X-STREAM-INF:")
    assert "resource?id=window-playlist" in _pl
    assert getattr(_window_pl_sess, "dash_window_hls", False) is True
    assert session_trim_timeline(_window_sess) is True
    _explore_sess = PreviewSession(
        session_id="y",
        vod_url="https://www.youtube.com/watch?v=y",
        platform="YouTube",
        master_url="",
        entry_url="https://example.com/v",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=7200,
    )
    _explore_sess.dash_window_hls = True  # dynamic attr
    assert session_trim_timeline(_explore_sess) is False
    assert _window_hls_dir(_window_sess).name == "window_hls"
    assert _window_hls_playlist_path(_window_sess).name == "window.m3u8"
    assert _window_hls_segment_path(_window_sess, 0).name == "seg_000.ts"
    assert _window_hls_segment_path(_window_sess, 7).name == "seg_007.ts"
    assert not _window_hls_seg0_ready(_window_sess)
    assert not _window_hls_playlist_complete(_window_sess)
    _window_hls_dir(_window_sess).mkdir(parents=True, exist_ok=True)
    (_window_hls_dir(_window_sess) / "seg_000.ts").write_bytes(b"\x47" * 60000)
    assert _window_hls_seg0_ready(_window_sess)
    _stamp_window_hls_mux_start(_window_sess, 0)
    assert _window_hls_seg0_matches_bounds(_window_sess)
    _clear_youtube_window_hls_cache(_window_sess)
    assert not _window_hls_seg0_matches_bounds(_window_sess)
    import shutil as _sh

    _sh.rmtree(_window_hls_dir(_window_sess), ignore_errors=True)
    # Build a synthetic session for media-playlist builder assertions (no network).
    import tempfile as _tmp

    _with_dir = _tmp.mkdtemp(prefix="dash_window_hls_test_")
    _mp_sess = PreviewSession(
        session_id="mp",
        vod_url="https://www.youtube.com/watch?v=x",
        platform="YouTube",
        master_url="",
        entry_url="https://example.com/v",
        cache_dir=Path(_with_dir),
        crop_start=0,
        crop_end=20,
    )
    _mp_sess.dash_window_hls = True  # dynamic attr
    (_with_dir_p := Path(_with_dir) / "window_hls").mkdir(parents=True, exist_ok=True)
    (_with_dir_p / "seg_000.ts").write_bytes(b"\x47" * 60000)
    (_with_dir_p / "seg_001.ts").write_bytes(b"\x47" * 50000)
    (_with_dir_p / "window.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:5\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXTINF:4.000,\nseg_000.ts\n#EXTINF:4.000,\nseg_001.ts\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    _mp_body = _build_youtube_window_hls_media_playlist(_mp_sess)
    assert _mp_body.startswith(b"#EXTM3U")
    assert b"window-seg-000" in _mp_body
    assert b"window-seg-001" in _mp_body
    assert b"#EXT-X-ENDLIST" in _mp_body
    assert preview_mux_ready(_mp_sess)
    assert _window_hls_playlist_complete(_mp_sess)
    _register_youtube_window_hls_resources(_mp_sess)
    assert _mp_sess.resource_map[WINDOW_HLS_PLAYLIST_RESOURCE] == f"{WINDOW_HLS_MARKER}playlist"
    _mp_seg_ext = ".m4s" if USE_FMP4 else ".ts"
    assert _mp_sess.resource_map["window-seg-000"] == f"{WINDOW_HLS_MARKER}seg_000{_mp_seg_ext}"
    assert _mp_sess.resource_map["window-seg-001"] == f"{WINDOW_HLS_MARKER}seg_001{_mp_seg_ext}"
    if USE_FMP4:
        assert _mp_sess.resource_map[WINDOW_HLS_INIT_RESOURCE] == f"{WINDOW_HLS_MARKER}init.mp4"
        assert b"#EXT-X-PART-INF" in _mp_body
        assert b"#EXT-X-SERVER-CONTROL" in _mp_body
        assert b"#EXT-X-MAP:URI=\"" in _mp_body
        assert b"#EXT-X-PART:DURATION=0.5" in _mp_body
        assert b"#EXT-X-PRELOAD-HINT" in _mp_body
        assert _mp_body.splitlines()[1].startswith(b"#EXT-X-VERSION:9")
    assert _is_youtube_window_hls_resource(
        _mp_sess.resource_map[WINDOW_HLS_PLAYLIST_RESOURCE]
    )
    assert _is_youtube_window_hls_resource("youtube-window-hls:anything")
    assert not _is_youtube_window_hls_resource("https://googlevideo.com/v")
    _sh.rmtree(_with_dir, ignore_errors=True)
    assert _get_resolved_stream_cached("missing:key") is None
    _put_resolved_stream_cache("t:720", ("u", {}, "YouTube", [], "hls", {}))
    assert _get_resolved_stream_cached("t:720")[0] == "u"
    assert int("window-seg-000".rsplit("-", 1)[1]) == 0
    _sess = PreviewSession(
        session_id="t",
        vod_url="",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=7200,
    )
    _clamp_session_crop_to_vod_duration(_sess, {"duration": 212})
    assert _sess.crop_end == 212
    assert _sess.vod_duration == 212
    _under = PreviewSession(
        session_id="u",
        vod_url="",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=50,
    )
    _clamp_session_crop_to_vod_duration(_under, {"duration": 19})
    assert _under.crop_end == 50 and _under.vod_duration == 50
    _placeholder = PreviewSession(
        session_id="p",
        vod_url="https://www.youtube.com/watch?v=x",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=7200,
    )
    _clamp_session_crop_to_vod_duration(_placeholder, {"duration": 19})
    assert _placeholder.crop_end == 19, (
        "placeholder clamp without extract dur stays at extract dur"
    )
    assert (
        _youtube_warm_inflight_key("https://www.youtube.com/shorts/dQw4w9WgXcQ")
        == "dQw4w9WgXcQ"
    )
    assert (
        _youtube_warm_inflight_key("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        == "dQw4w9WgXcQ"
    )
    _long = PreviewSession(
        session_id="long",
        vod_url="",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=1158,
    )
    _long.dash_window_hls = True  # dynamic attr — window HLS is not a dataclass field
    _lo, _hi = _window_hls_mux_bounds(_long)
    assert _hi - _lo <= WINDOW_HLS_INITIAL_CHUNK_SEC + 0.01
    assert _hi == WINDOW_HLS_INITIAL_CHUNK_SEC
    _short = PreviewSession(
        session_id="short",
        vod_url="",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=Path("/tmp"),
        crop_start=0,
        crop_end=30,
    )
    _short.dash_window_hls = True  # dynamic attr — window HLS is not a dataclass field
    _slo, _shi = _window_hls_mux_bounds(_short)
    assert _shi == 30 and _slo == 0
    _seek_lo, _seek_hi = _window_hls_mux_bounds(_long, around_sec=868.5)
    assert _seek_lo < 868.5 < _seek_hi
    assert _seek_hi - _seek_lo <= WINDOW_HLS_MUX_CHUNK_SEC + 0.01
    _long.vod_duration = WINDOW_HLS_LONG_VOD_MIN_SEC + 1
    assert _window_hls_seek_chunk_sec(_long) == WINDOW_HLS_MUX_CHUNK_LONG_SEC
