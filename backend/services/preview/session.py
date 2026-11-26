"""Session-scoped HLS proxy for in-browser VOD trim preview (no ffmpeg)."""
from __future__ import annotations
import hashlib
import json
import logging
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
from dataclasses import dataclass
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


class UnservableSession(RuntimeError):
    """A session was built that can never answer `master.m3u8`.

    The session is REGISTERED nowhere and the click gets an honest error
    instead of a black panel: `hls.proxy_master` raises
    `ValueError("Preview session has no upstream master yet")` for exactly this
    shape, so a `kind=hls` session with no custom master and no entry host has
    no resource to serve, for as long as it lives.

    MEASURED 2026-11-09 on two paths, which is why the check exists at both:
      * a warm snapshot warmed before the progressive gate (`kind=hls`,
        `entry_url=""`, `variant_muxed` empty) — 7 of 8 YouTube rows of the
        gate's channel measured `first_frame=none` in 20 s and the master
        answered `404 {"detail":"Preview session has no upstream master yet"}`
        in 2/2 direct probes;
      * a resolve whose formats carry no usable entry (the row is
        members-only/removed upstream) — `create_session` still answered 200
        and the census (`scripts/preview-row-census.py`) measured the master
        404 for 3 of 6 rows.
    """


def _servability_error(session: object) -> str:
    """Why this session can never serve a master, or "" when it can.

    The predicate is `hls.proxy_master`'s own: a `custom_master`, an entry URL
    with a host, the synthetic window-HLS master the route can build, or — for
    a Twitch/Kick VOD — the warm head on disk that the route builds the master
    from. The warm head is the one source that can DISAPPEAR (the refresher
    keeps the newest N per channel), which is why readiness has to ask it at
    read time instead of trusting the resolve that once answered "" for it:
    measured 2026-11-09, a registry-restored session held master_url="" and
    entry_url="", `/status` said playlist_ready=true, and master.m3u8 answered
    404 the moment the head aged out.
    """
    if getattr(session, "kind", "") != "hls":
        return ""
    if getattr(session, "custom_master", None):
        return ""
    if "://" in (getattr(session, "entry_url", "") or ""):
        return ""
    if getattr(session, "dash_window_hls", False):
        return ""
    platform = getattr(session, "platform", "") or ""
    if platform in ("Twitch", "Kick"):
        from services.preview.vod_head import warmed_media_playlist

        if warmed_media_playlist(getattr(session, "vod_url", "") or "", platform):
            return ""
    return (
        "kind=hls with no entry host, no custom master, no window master and no "
        "warm head: every master.m3u8 request would answer 404"
    )


def _apply_resolved_stream(
    session: object,
    raw_entry: str,
    headers: dict,
    platform: str,
    variant_formats: list,
    yt_info: Optional[dict],
) -> None:
    """Copy a `resolve_stream_info` result onto an existing session.

    The two doors that adopt a resolve without creating a session — registry
    recovery and the master route's rebuild — must land the same state, so the
    copy lives in one place.
    """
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
    # Same rule as the create doors: a recovered BROADCAST is live, and the
    # resolve is already holding the extract that says so.
    if (yt_info or {}).get("live_status") == "is_live":
        session.is_live = True
        session.playlist_ttl_sec = LIVE_MEDIA_PLAYLIST_TTL_SEC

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

from services.preview.window_hls import (  # window-HLS mechanics (report.md #7)
    USE_FMP4,
    WINDOW_HLS_HD_PLAYLIST_RESOURCE,
    WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX,
    WINDOW_HLS_INITIAL_CHUNK_SEC,
    WINDOW_HLS_INIT_RESOURCE,
    WINDOW_HLS_LONG_VOD_MIN_SEC,
    WINDOW_HLS_MARKER,
    WINDOW_HLS_MUX_CHUNK_LONG_SEC,
    WINDOW_HLS_MUX_CHUNK_SEC,
    WINDOW_HLS_MUX_TIMEOUT_SEC,
    WINDOW_HLS_PLAYLIST_RESOURCE,
    WINDOW_HLS_SEGMENT_RESOURCE_PREFIX,
    WINDOW_HLS_SHORT_VOD_MAX_SEC,
    _build_youtube_window_hls_master,
    _build_youtube_window_hls_media_playlist,
    _clear_youtube_window_hls_cache,
    _init_window_hls_mux_bounds,
    _is_youtube_window_hls_resource,
    _position_in_window_hls_mux,
    _register_youtube_window_hls_hd_resources,
    _register_youtube_window_hls_resources,
    _stamp_window_hls_mux_start,
    _window_hls_all_segments_done,
    _window_hls_bytes_cached,
    _window_hls_dir,
    _window_hls_hd_dir,
    _window_hls_hd_height,
    _window_hls_hd_ready,
    _window_hls_mux_bounds,
    _window_hls_playlist_complete,
    _window_hls_playlist_path,
    _window_hls_readiness,
    _window_hls_seek_chunk_sec,
    _window_hls_seg0_matches_bounds,
    _window_hls_seg0_ready,
    _window_hls_segment_path,
)

# The session MODEL (dataclass, allowlist policy, lifecycle constants) lives in
# `state_model` — report.md #7. Re-imported here so every caller keeps the name
# it had; this module owns the orchestration around the model.
from services.preview.state_model import (
    LRU_SIZE_HARD_LIMIT,
    SESSION_TTL_SEC,
    PreviewSession,
    _ALLOWED_HOST_SUFFIXES,
    _MAX_LEARNED_HOSTS,
    _MAX_SESSIONS,
    _PERSISTED_SESSION_MAX_AGE_SEC,
    _PERSISTED_SESSION_VERSION,
    _RESOLUTION_RE,
    _SESSION_CLOSED_MAX_LINGER_SEC,
    _SESSION_DELETE_GRACE_SEC,
    _SESSION_READ_PROTECT_SEC,
    _current_variant_for_session,
    _host_allowed,
    _hosts_for_url,
    _is_synthetic_resource_id,
    is_host_allowed,
)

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
# The ABSOLUTE ceiling on how old a live rung body may be and still be SERVED
# from cache (instantly, with a refresh already in flight behind it).
#
# This replaces the old "open window" gate (10 s after the master request), and
# the difference is what the box actually measured on 2026-11-26: hls.js reloads
# the rung every second, and past the 2 s playlist TTL every reload whose open
# window had lapsed blocked SYNCHRONOUSLY on the CDN — reload latencies were
# bimodal, `6, 149, 5, 106, 7, 100, 40, 120, 5, 123, 7, 94` ms, because the media
# playlist request is served from the API's own loop and a slow CDN read stalls
# the player's next segment fetch. The gate was not protecting the player from a
# frozen session: the background refresh is what advances the ladder, so serving
# stale plus refreshing always moves forward.
#
# 12 s is the narrowest live window this product meets: Twitch media playlists
# carry ~6 segments of 2 s. A body older than one whole window names segments the
# CDN has already dropped, so it is a guaranteed 404 — past this the reader waits
# for the real fetch again (the recovery path, not the common path; with the
# refresh running on every reload, ordinary staleness is 2-3 s, not 12).
LIVE_RUNG_SERVED_STALE_MAX_SEC = 12.0
# ...AND THE OPERATIVE BOUND IS THE BODY'S OWN WINDOW, not that absolute ceiling.
# Measured (both lanes, 2026-11-26): the stale arm is entered only AFTER the
# fresh-TTL probe misses, so every body reaching it is already >= TTL old; an
# `age <= target` rule would refuse 164/164 serves instead of trimming the tail.
# The measured tail was p50 2 772 / p90 3 859 / max 8 817 ms. Twitch's media
# playlist declares TARGETDURATION 6 and normalizes to 2 (15 x EXTINF:2.0), so a
# body window is 2 s: `ttl(2) + 3 windows(6) = 8 s` serves every measured serve
# but the extreme, and past it the reader waits for the real fetch. Three windows
# rather than one because the serve is now BRIDGED to the refresh it kicks
# (`LIVE_STALE_HEDGE_SEC`): a 5 s-old body whose refresh lands 107 ms later hands
# the player the CURRENT generation, so refusing it would pay a CDN round trip
# for a body the player can use. Bodies declaring a longer target scale with it,
# still capped by the ceiling above.
LIVE_RUNG_STALE_MAX_TARGETS = 3.0
# How many distinct playlist refreshes may run at once. This is the declared
# ceiling on background CDN work: `_PLAYLIST_REFRESH_POOL` uses it verbatim, and
# one pending refresh per `(session, url)` is the only further bound needed.
LIVE_PLAYLIST_REFRESH_MAX_CONCURRENT = 4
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
# REPLAY (DVR) — the live popup plays the channel's in-progress VOD via an
# ENDLIST snapshot of the archive media playlist. Same resource pattern as
# window-playlist: a marker URL in resource_map + a dedicated open_*_proxy.
REPLAY_HLS_MARKER = "replay-hls:"  # resource_map marker for replay resources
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
    _validate_proxy_url,
)
from services.preview.warm import (
    _ANON_PROBE_EXECUTOR,
    _ANON_PROBE_HEAD_START_SEC,
    _await_youtube_warm_catchup,
    _get_resolved_stream_cached,
    _get_resolved_stream_cached_any_height,
    _get_session_snapshot,
    _get_session_snapshot_closest,
    _invalidate_youtube_resolve_caches,
    _put_resolved_stream_cache,
    _resolve_and_cache_youtube_snapshot,
    _try_adopt_preflight_mux,
    _youtube_warm_inflight_key,
    await_youtube_warm_if_pending,
    youtube_warm_is_pending,
)
from services.preview.playlist import (
    _URI_IN_TAG,
    _parse_playlist_assets,
    parse_playlist,
    _playlist_motion,
    _playlist_total_duration,
    _proxy_url,
    _resource_id,
    _rewrite_playlist,
    _rewrite_playlist_line,
    _segment_index_for_time,
)
from services.preview.prog_head import (  # progressive-head cache (report.md #7)
    ProgHeadDeps,
    _try_prog_head_proxy,
    kickoff_youtube_prog_head_warm as _kickoff_youtube_prog_head_warm,
)
from services.preview.proxy import (  # HTTP proxy/serving layer (report.md #7)
    MAX_SEGMENT_BYTES,
    PreviewMuxPending,
    ProxyDeps,
    REPLAY_PLAYLIST_RESOURCE,
    _bytes_response_for_range,
    _clamp_range_header,
    _fetch_and_rewrite_playlist_streaming as _proxy_fetch_playlist,
    get_master_playlist as _proxy_get_master_playlist,
    _is_playlist_url,
    _legacy_proxy_window_hls_playlist as _proxy_legacy_window_hls_playlist,
    open_progressive_proxy as _proxy_open_progressive_proxy,
    open_replay_hls_proxy as _proxy_open_replay_hls_proxy,
    open_segment_proxy as _proxy_open_segment_proxy,
    _open_upstream_stream as _proxy_open_upstream_stream,
    open_window_hls_segment_proxy as _proxy_open_window_hls_segment_proxy,
    open_youtube_window_hls_proxy as _proxy_open_youtube_window_hls_proxy,
    _playlist_url_fp,
    _segment_url_fp,
    resolve_upstream as _proxy_resolve_upstream,
    _total_from_content_range,
)
SESSION_CACHE_MAX_BYTES = 100 * 1024 * 1024
# How often the cache ceiling is actually ENFORCED. `_evict_cache_if_needed`
# sweeps the whole session directory (iterdir + stat + sort) and used to do it on
# every write once the cap was reached - 16.65 ms per write at 400 files,
# measured 2026-11-05. Amortised the same way `snapshot_store` prunes its tier.
_EVICT_EVERY_WRITES = 32
# The cap bounds DISK, so a modulo alone would let the directory drift far past
# it between sweeps (31 x MAX_SEGMENT_BYTES). Past this overshoot the sweep runs
# at once: one large fragment, which is the granularity a write has anyway.
_EVICT_SLACK_BYTES = 8 * 1024 * 1024
_writes_since_evict = 0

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


def _prog_head_deps() -> ProgHeadDeps:
    """The session-layer callables `prog_head` borrows (it may not import us).

    Read at CALL time, not import time: late binding is what keeps the seams
    patchable (`_open_upstream_stream`) and what lets these names be defined
    further down this module.
    """
    return ProgHeadDeps(
        resolve_stream_info=resolve_stream_info,
        progressive_variants=_deduped_progressive_variants,
        pick_variant_by_height=_pick_variant_by_height,
        merge_cookies=_merge_youtube_session_cookies,
        total_from_content_range=_total_from_content_range,
        open_upstream=_open_upstream_stream,
        active_height=session_active_height,
    )


def kickoff_youtube_prog_head_warm(url: str, prefer_height: int = 360) -> None:
    """Background warm of the progressive head cache (see `prog_head.py`)."""
    _kickoff_youtube_prog_head_warm(url, prefer_height, _prog_head_deps())


# --- HTTP proxy / serving layer (report.md #7) ------------------------------
#
# `services.preview.proxy` owns everything that answers "given a resource id or
# a URL, fetch it upstream and stream the bytes back with the right headers":
# the upstream opener and its retry/range logic, the local-file and in-memory
# responses, the playlist fetch + rewrite-and-stream path, the progressive /
# segment / window-HLS / replay entry points and the resource-id resolver.
# This module owns the sessions themselves, so the proxy may not import it: what
# the serving paths need from here arrives as ONE frozen `ProxyDeps` bundle,
# rebuilt at CALL time so a monkeypatched seam in this module
# (`_open_upstream_stream`, `get_session`, ...) still changes what the proxy
# does. The entry points below are that port's session-side end, not
# compatibility shims: every importer keeps the name and signature it had.
def _proxy_deps() -> ProxyDeps:
    """The session-layer callables the serving paths borrow, read NOW."""
    return ProxyDeps(
        get_session=get_session,
        ensure_live_archive=lambda session: _manager._ensure_live_archive(session),
        rebuild_synthetic_resource_map=_rebuild_synthetic_resource_map,
        current_variant=_current_variant_for_session,
        is_synthetic_resource_id=_is_synthetic_resource_id,
        host_allowed=_host_allowed,
        hosts_for_url=_hosts_for_url,
        youtube_refresh_and_remap=_youtube_refresh_and_remap,
        read_cache=_read_cache,
        write_cache=_write_cache,
        prog_head_splice=lambda session, range_header: _try_prog_head_proxy(
            session, range_header, _prog_head_deps()
        ),
        active_height=session_active_height,
        entry_needs_mux=_youtube_entry_needs_mux,
        mux_file_if_ready=_youtube_mux_file_if_ready,
        ensure_preview_mux=_ensure_youtube_preview_mux,
        best_muxed_variant_url=_best_muxed_variant_url,
        recover_progressive_session=_recover_youtube_progressive_session,
        refresh_youtube_preview_urls=_refresh_youtube_preview_urls,
        schedule_window_hls_mux=schedule_youtube_window_hls_mux,
        schedule_window_hls_hd_mux=schedule_youtube_window_hls_hd_mux,
        open_upstream=_open_upstream_stream,
    )


def _open_upstream_stream(
    session: PreviewSession,
    url: str,
    range_header: Optional[str] = None,
    *,
    _retried: bool = False,
):
    """Open a streaming HTTP GET upstream — see `proxy._open_upstream_stream`."""
    return _proxy_open_upstream_stream(
        session, url, range_header, _retried=_retried, deps=_proxy_deps()
    )


def open_progressive_proxy(
    session_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Return (chunk_generator, content_type, headers, status, cleanup)."""
    return _proxy_open_progressive_proxy(
        session_id, range_header, deps=_proxy_deps()
    )


def open_segment_proxy(
    session_id: str,
    upstream_url: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Stream a segment/init/key through the preview proxy (Range-aware)."""
    return _proxy_open_segment_proxy(
        session_id, upstream_url, range_header, deps=_proxy_deps()
    )


def open_youtube_window_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve either the window-playlist or a window-seg-NNN resource."""
    return _proxy_open_youtube_window_hls_proxy(
        session_id, resource_id, range_header, deps=_proxy_deps()
    )


def open_replay_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve a VOD-typed snapshot of the live session's archive media playlist."""
    return _proxy_open_replay_hls_proxy(
        session_id, resource_id, range_header, deps=_proxy_deps()
    )


def _legacy_proxy_window_hls_playlist(session_id: str) -> Tuple[bytes, str, dict, int]:
    """Dispatch window.m3u8 requests to the resource-based path."""
    return _proxy_legacy_window_hls_playlist(session_id, deps=_proxy_deps())


def open_window_hls_segment_proxy(
    session_id: str,
    segment_name: str,
    range_header: Optional[str] = None,
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """legacy alias — prefer ``open_youtube_window_hls_proxy`` via /resource."""
    return _proxy_open_window_hls_segment_proxy(
        session_id, segment_name, range_header, deps=_proxy_deps()
    )


def _fetch_and_rewrite_playlist_streaming(
    session: PreviewSession,
    upstream_url: str,
) -> Tuple[bytes, int]:
    """Stream upstream m3u8 and rewrite it line-by-line through the proxy."""
    return _proxy_fetch_playlist(
        session, upstream_url, deps=_proxy_deps()
    )


def resolve_upstream(session_id: str, resource_id: Optional[str]) -> str:
    """Resolve a preview resource id to its upstream URL."""
    return _proxy_resolve_upstream(session_id, resource_id, deps=_proxy_deps())


def get_master_playlist(session_id: str) -> str:
    """The session's master playlist, already rewritten for the proxy."""
    return _proxy_get_master_playlist(session_id, deps=_proxy_deps())


from services.http_fingerprint import twitch_http_headers

_DEFAULT_TWITCH_HEADERS: dict = twitch_http_headers()
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_RESOURCE_ID_RE = re.compile(r"resource\?id=([0-9a-fA-F]{8,32})")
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
            # THE RESTORE PATH HAD NO CAP, AND IT IS THE ONE PATH THAT RUNS
            # EVERY RESTART. Measured 2026-11-15 on this box after a day of dev
            # reloads (each reload respawns the worker): /api/preview/cache/stats
            # answered `sessions: 23, max_sessions: 12, cache_bytes: 130 503 015,
            # ceiling_bytes: 104 857 600, used_fraction: 1.2446` — the table was
            # nearly double its own cap and the disk 24 % past its ceiling, with
            # every LRU check passing because each insert happened on a FRESH
            # process that restored a little more than the last one.
            #
            # A cap nobody enforces on the way in is not a cap. Enforcing here
            # also means the coldest persisted sessions are dropped at bind time,
            # which is exactly what the boot warm wants: room for the tiles.
            self._enforce_session_lru_locked()

    def _recover_persisted_session(self, session: "PreviewSession") -> None:
        if not session.needs_recovery:
            return
        with session.recovery_lock:
            if not session.needs_recovery:
                return
            raw_entry, headers, platform, variant_formats, kind, yt_info = (
                resolve_stream_info(
                    session.vod_url,
                    prefer_height=session.prefer_height or 360,
                )
            )
            if kind != "hls":
                raise RuntimeError("Persisted preview no longer resolves to HLS")
            _apply_resolved_stream(
                session, raw_entry, headers, platform, variant_formats, yt_info
            )
            if _servability_error(session):
                # `resolve_stream_info` short-circuits a warm Twitch/Kick VOD to
                # ("", ...) because the head on disk is enough to serve the
                # master. A session restored from the registry then holds NO
                # upstream master at all, and the head is the only thing making
                # it servable: the refresher evicts it and master.m3u8 becomes a
                # 404 while /status still said playlist_ready=true (measured
                # 2026-11-09). Pay the real resolve instead — one call, only for
                # a session that otherwise cannot serve anything.
                raw_entry, headers, platform, variant_formats, kind, yt_info = (
                    resolve_stream_info(
                        session.vod_url,
                        prefer_height=session.prefer_height or 360,
                        skip_warm_head=True,
                    )
                )
                if kind != "hls":
                    raise RuntimeError("Persisted preview no longer resolves to HLS")
                _apply_resolved_stream(
                    session, raw_entry, headers, platform, variant_formats, yt_info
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
        # THE CAP BELONGS HERE, NOT ON THE CLICK.
        #
        # The two WARM insert paths (`create_warm_session` and the shell
        # builder) deliberately skip `_enforce_session_lru_locked`: they run on
        # the user's click path, and enforcing there would evict the very
        # session being opened. Their own comment says a channel warm wave
        # "keeps hundreds of sessions alive" and pays no sweep.
        #
        # The consequence, measured 2026-11-15 after warming two channels at
        # 8 slots each (`_CHANNEL_WARM_SLOTS_MAX`) plus 11 live sessions:
        # `sessions 28 / max_sessions 12`, with `_MAX_SESSIONS` still 20 — the
        # hard cap was 8 rows past. Nothing sweeps by COUNT: `_cleanup_stale_
        # sessions` only removes closed rows and rows past `SESSION_TTL_SEC`.
        #
        # Sweeping here keeps the click path free of the lock while bounding
        # the table, and the two-tier rule still protects a row read in the
        # last 15 s — which is exactly the warm row a user is about to click.
        self._enforce_session_lru_locked()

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
        # The LIVE DVR ring is the session's other on-disk artefact and it is
        # bounded per session (256 MB), not per process. `routers/preview.py`'s
        # DELETE calls `live_dvr.forget` eagerly, but this path is the one every
        # IDLE-expired session takes, and without it measured 2026-11-19: 20 ring
        # directories / 221 MB under the temp dir whose sessions were long gone.
        from services.preview import live_dvr

        try:
            live_dvr.forget(session)
        except Exception:  # noqa: BLE001 - teardown must never fail the wipe
            logger.debug("session: live_dvr.forget swallowed", exc_info=True)
        try:
            import shutil

            if session.cache_dir.is_dir():
                shutil.rmtree(session.cache_dir, ignore_errors=True)
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        self._persist_sessions()

    def stats(self) -> dict:
        """What the cache is holding right now — the instrument §82.3 asked for.

        Before this, "is this tile warm" could only be answered by clicking it.
        The ceiling (`SESSION_CACHE_MAX_BYTES`) and the LRU have existed since
        §15 but nothing reported them, so a cache that had silently grown to its
        cap looked identical to an empty one from outside.
        """
        now = time.time()
        with self._lock:
            sessions = list(self._sessions.values())
        live = sum(1 for s in sessions if getattr(s, "is_live", False))
        total = sum(int(getattr(s, "cache_bytes", 0) or 0) for s in sessions)
        warmest = sorted(
            (float(getattr(s, "last_access", 0.0) or 0.0) for s in sessions),
            reverse=True,
        )[:8]
        # THE CEILING IS PER SESSION, NOT FOR THE TABLE. `SESSION_CACHE_MAX_BYTES`
        # bounds ONE session's directory (`_evict_session_cache_over_ceiling`
        # computes `session.cache_bytes - SESSION_CACHE_MAX_BYTES`), so dividing
        # the SUM of every session by it reported `used_fraction: 1.2446` on a
        # cache that was entirely healthy — 23 sessions x ~5.6 MB against a
        # 100 MB PER-SESSION cap. A fraction above 1 from a correct cache is the
        # instrument lying, and it nearly sent this lane hunting an LRU bug that
        # was not there. The aggregate ceiling is the per-session cap times the
        # table cap, and `max_session_bytes` is what a single directory may hold.
        aggregate_ceiling = SESSION_CACHE_MAX_BYTES * max(1, self._max_sessions)
        return {
            "sessions": len(sessions),
            "live_sessions": live,
            "cache_bytes": total,
            "ceiling_bytes": aggregate_ceiling,
            "max_session_bytes": SESSION_CACHE_MAX_BYTES,
            "over_ceiling_sessions": sum(
                1
                for s in sessions
                if int(getattr(s, "cache_bytes", 0) or 0) > SESSION_CACHE_MAX_BYTES
            ),
            "used_fraction": round(total / aggregate_ceiling, 4)
            if aggregate_ceiling
            else 0.0,
            "max_sessions": self._max_sessions,
            # The age of the most recently READ sessions — the only honest answer
            # to "is the strip's warm wave still holding". Ages in seconds since
            # last read, newest first; a list short of 8 means fewer sessions.
            "newest_read_age_sec": [round(now - t, 1) for t in warmest],
        }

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
        prove_muxed: bool = True,
    ) -> PreviewSession:
        """rebuild a PreviewSession from the warm's prebuilt snapshot.

        All post-resolve work (variant build, custom-master, audio URL, host
        set, window-HLS bounds, format stash, duration clamp) is done once
        during the warm. The click path just creates the live session object
        and registers it — no extract, no network, no variant-build.

        The session_id and cache_dir come from the snapshot so the window-HLS
        master (which bakes session_id into the resource URL) matches the
        live session. The cache_dir was already created by the warm.

        ``prove_muxed=False`` skips the one NETWORK call on this path (the
        muxed-tier probe below). The disk-only warm-session route passes it: a
        snapshot that would have been promoted to progressive instead keeps its
        HLS kind, and the master route answers it from the warm head (409) —
        the same bytes, one step later, with no upstream probe inside a route
        that promises no network.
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
        # ONE INVARIANT: a session that carries a cached progressive file IS
        # progressive, because `services/preview/hls.py` answers 409 on its master
        # for exactly that condition and both players then have to switch source.
        # Measured 2026-11-12 (twitch clip row, gate `--phase`): the create body
        # said `kind=hls, playlist_ready=false`, the master answered `409` on TEN
        # tries over 19.4 s, hls.js retried each one, and the row painted no frame
        # in 20 s - while `/api/preview/hls/<sid>/stream.mp4` served a real MP4 in
        # 157 ms. The resolve path sets kind and the path together (see the
        # `_try_use_full_mux_cache` branch below); the SNAPSHOT restore carried the
        # path without the kind, so the two halves disagreed.
        if getattr(session, "cached_progressive_path", None):
            session.kind = "progressive"
        # Same rule as the resolve path: a snapshot of a BROADCAST is a live
        # session. The RAM tier carries the extract it was warmed from
        # (`explore_yt_info`); the DISK tier drops that dict and persists the one
        # fact this needs as `live_status` (services/preview/snapshot_store.py
        # _encode) — without the fallback every broadcast reloaded from disk came
        # back as a VOD and the player kept its live knobs off.
        _snap_live_status = (
            (snapshot.get("explore_yt_info") or {}).get("live_status")
            or snapshot.get("live_status")
        )
        if _snap_live_status == "is_live":
            session.is_live = True
            session.playlist_ttl_sec = LIVE_MEDIA_PLAYLIST_TTL_SEC
        # A snapshot warmed BEFORE the progressive gate carries kind="hls", and
        # every click on it then pays the window remux (measured 2026-10-31 on
        # the URL card: session_ready 1.19 s, first frame 4.05 s, of which 2.75 s
        # was the mux). The snapshot also carries the MUXED tier, and the tier is
        # still the fastest thing YouTube offers - so the click proves it and
        # promotes, with the same evidence the resolve uses. A refused tier keeps
        # the ladder; nothing is decided on doubt.
        if prove_muxed and session.kind != "progressive" and session.variant_muxed:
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
        # A snapshot that cannot answer `master.m3u8` is not a fast click, it is a
        # DEAD one: the route raises ValueError("Preview session has no upstream
        # master yet") — the same predicate as hls.proxy_master (custom_master /
        # an entry URL with a host / a synthetic window-HLS master) — and the
        # player never paints, so the click shows a black panel forever.
        # MEASURED 2026-11-09 against the running server, warm YouTube rows of the
        # gate's channel (7 of 8: `first_frame=none` in 20 s, gate verdict RED;
        # 2 probed directly: `master 404 {"detail":"Preview session has no
        # upstream master yet"}` while `POST /api/preview/session` answered 200
        # and the session resolved with `extract_source=innertube_anonymous_360p`).
        # Refusing the snapshot here makes the click pay a real resolve instead:
        # it is slower than a snapshot hit and correct, where the snapshot was
        # fast and unplayable. The snapshot is also dropped, so the next warm
        # rebuilds one that can serve.
        _unservable = _servability_error(session)
        if _unservable:
            invalidate_session_snapshot(
                extract_video_id(url or "") or "", int(prefer_height or 0) or None,
            )
            raise UnservableSession(f"warm snapshot cannot serve a master ({_unservable})")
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
        defer_warm: bool = False,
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
                try:
                    session = self._reuse_youtube_snapshot(
                        url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                    )
                except UnservableSession as exc:
                    # The snapshot was read and thrown away (the helper already
                    # invalidated it), so this click pays a real resolve and the
                    # next warm rebuilds a snapshot that can serve a master.
                    logger.info(
                        "preview snapshot UNUSABLE vid=%s h=%s: %s — resolving instead",
                        vid[:11],
                        prefer_height,
                        exc,
                    )
                else:
                    logger.info(
                        "preview session reused from snapshot sid=%s vid=%s h=%d",
                        session.session_id[:8], vid[:11], prefer_height,
                    )
                    return _finalize_youtube_session(
                        session, crop_start, defer_warm=defer_warm
                    )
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
                    try:
                        session = self._reuse_youtube_snapshot(
                            url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                        )
                    except UnservableSession as exc:
                        logger.info(
                            "preview snapshot UNUSABLE (catchup) vid=%s h=%s: %s — resolving instead",
                            vid[:11], prefer_height, exc,
                        )
                    else:
                        logger.info(
                            "preview session reused from warm catchup sid=%s vid=%s h=%d",
                            session.session_id[:8], vid[:11], prefer_height,
                        )
                        return _finalize_youtube_session(
                            session, crop_start, defer_warm=defer_warm
                        )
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
                try:
                    session = self._reuse_youtube_snapshot(
                        url, crop_start, crop_end, prefer_height, snap, anonymous=youtube_anonymous
                    )
                except UnservableSession as exc:
                    logger.info(
                        "preview snapshot UNUSABLE (inline resolve) vid=%s h=%s: %s — using the resolved entry",
                        resolved[0][:11], prefer_height, exc,
                    )
                else:
                    logger.info(
                        "preview session from inline resolve+cache sid=%s vid=%s h=%d",
                        session.session_id[:8], resolved[0][:11], prefer_height,
                    )
                    return _finalize_youtube_session(
                        session, crop_start, defer_warm=defer_warm
                    )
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
        # A BROADCAST IS A LIVE SESSION, and only the extract knows it. Without
        # this the card's YouTube live became an ordinary HLS VOD: the client
        # kept its live knobs off (a live playlist that grows under a fixed
        # duration stalls at the edge), and `_prewarm_live_edge` refused the
        # session outright (`if not session.is_live: return`), so the click paid
        # the master AND the first segment cold — measured 2026-11-07 on the URL
        # card: `upstream_playlist 468 ms` + `segment_serve ttfb 453 ms` after a
        # 1.3 s resolve, which is how a live paste landed at 3 388 ms.
        if (yt_info or {}).get("live_status") == "is_live":
            session.is_live = True
            session.playlist_ttl_sec = LIVE_MEDIA_PLAYLIST_TTL_SEC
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
        elif kind == "hls" and not raw_entry and not session.custom_master:
            # WARM session: there is no upstream master by design — the master
            # route builds it from the head on disk (vod_head.warmed_media_playlist).
            # Resolving an entry here fetched an empty URL and killed the click
            # with `PermissionError: URL host not allowed for preview: <empty>`
            # (500) on the first try. Provenance stays the VOD page.
            #
            # ONLY WHEN THE HEAD IS ACTUALLY ON DISK. Measured 2026-11-09: a
            # resolve that picked nothing took this branch, was handed the VOD
            # page as its entry, and the master route proxied that page as if it
            # were a playlist - `{"detail":"Preview session has no upstream
            # master yet"}` in 16 ms and a black panel for the session's whole
            # life (4 of 10 census rows). The head is the only thing that makes
            # this shape servable, so it is now the condition, not an assumption.
            from services.preview.vod_head import warmed_media_playlist

            if not warmed_media_playlist(url, platform):
                raise UnservableSession(
                    "resolve produced no entry and no warmed head exists "
                    "(kind=hls, no custom master)"
                )
            session.entry_url = url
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

        _unservable = _servability_error(session)
        if _unservable:
            raise UnservableSession(f"resolved session cannot serve a master ({_unservable})")

        with self._lock:
            self._sessions[session_id] = session
            session.timing_created_mono = time.monotonic()  # dynamic attr
            self._enforce_session_lru_locked()

        self._persist_sessions()
        return _finalize_youtube_session(
            session, crop_start, defer_warm=defer_warm
        )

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
        preview_ladder: Optional[List[dict]] = None,
        dvr_start_sec: float = 0.0,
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

        def _adopt_archive_hint(target: "PreviewSession") -> None:
            """A dedupe hit must inherit the caller's DVR hint.

            MEASURED 2026-11-19: the strip's hover pre-warm posts this route
            without `vod_url`, so it creates the session with no archive
            candidate; the popup's own create (which DOES send the slug)
            dedupes onto that session. Kick serves live video from
            `playback.live-video.net`, so `master_url` carries no slug and
            `_resolve_live_archive` had nothing to resolve from — the rail's
            `replay-playlist` 404'd for the whole life of every pre-warmed
            session (sid 4160bb8d, fde41c75: `archive_duration: 0.0`). The
            hint is adopted here, never dropped; the lazy resolve retries on
            the next replay request because it keys on `archive_entry_url`.
            """
            if not vod_url or getattr(target, "archive_candidate_url", None):
                return
            target.archive_candidate_url = vod_url
            logger.info(
                "live dedupe adopted archive hint id=%s hint=%s",
                target.session_id[:8],
                vod_url[:80],
            )

        def _adopt_dvr_start(target: "PreviewSession") -> None:
            """A deduped live session keeps the mirror's DVR seek point."""
            if dvr_start_sec <= 0:
                return
            target.dvr_start_sec = dvr_start_sec
            target.crop_start = dvr_start_sec
            target.crop_end = dvr_start_sec + 4 * 3600.0
            logger.info(
                "live dedupe adopted DVR start id=%s start=%.1fs",
                target.session_id[:8], dvr_start_sec,
            )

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
                    target, preview_url, audio_url or None, preview_height,
                    preview_ladder,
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
                        _adopt_archive_hint(existing)
                        _adopt_dvr_start(existing)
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
                    _adopt_archive_hint(existing)
                    _adopt_dvr_start(existing)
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
            crop_start=max(0.0, float(dvr_start_sec or 0.0)),
            crop_end=max(0.0, float(dvr_start_sec or 0.0)) + 4 * 3600.0,
            vod_duration=4 * 3600.0,
            is_live=True,
            playlist_ttl_sec=LIVE_MEDIA_PLAYLIST_TTL_SEC,
            # Quality policy: YouTube live previews follow the same anonymous
            # 360p-only rule as VODs (surfaced to the frontend via the
            # response so the live popup can clamp its quality menu).
            anonymous=(platform or "").lower() == "youtube" and _youtube_preview_is_anonymous(),
        )
        session.dvr_start_sec = max(0.0, float(dvr_start_sec or 0.0))
        _ensure_preview_master(session)
        with self._lock:
            self._sessions[session_id] = session
            session.timing_created_mono = time.monotonic()  # dynamic attr
            self._enforce_session_lru_locked()
        # warm the master playlist through the proxy so the first
        # browser <video src> request gets an instant 200 instead of cold fetch.
        #
        # ONE upstream GET, not two. These two calls used to run concurrently
        # against the SAME URL, so a single live click fetched the master twice
        # — measured 2026-11-05 (PS08 probe, real Twitch live master):
        # `+16 ms proxy  usher.ttvnw.net/api/channel/hls/stableronaldo.m3u8` and
        # `+16 ms direct usher.ttvnw.net/api/channel/hls/stableronaldo.m3u8`.
        # The resolve parses that body and seeds the rewritten cache itself
        # (`_playlist_cache[url] = _rewrite_playlist(...)`), so the proxy warm
        # that follows it is a cache HIT: same bytes for the player (the same
        # rewrite function, from the body that was fetched), one GET instead of
        # two. Serialising costs nothing here because the two calls were never
        # independent work — they were one fetch counted twice.
        def _resolve_and_warm_master(pool, upstream_url: str) -> str:
            from services.preview.hls import _playlist_cached

            try:
                return _resolve_preview_entry(session, upstream_url)
            finally:
                # Nothing seeded (the variant-table short-circuit, a custom
                # master, or a resolve that failed): warm the proxy copy as
                # before. CEILING, not a wall clock — an unbounded `mf.result()`
                # inside a `finally` sat on an upstream CDN fetch. The fetch is
                # still allowed to finish and fill the playlist cache - we only
                # stop waiting on it, and the silence is named with its stage.
                if _playlist_cached(session, upstream_url) is None:
                    mf = pool.submit(proxy_playlist, session_id, upstream_url)
                    _bounded_future(
                        mf, "proxy_playlist", _PREVIEW_RESOLVE_FIRST_OUTPUT_SEC, session
                    )

        # Prewarm off the POST critical path - return session_id immediately so
        # the popup can attach hls.js while the master/variant resolve runs.
        def _bg_prewarm_live() -> None:
            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="live-create")
            started = time.monotonic()
            try:
                from services.preview.hls import UpstreamTtfbTimeout

                master_url = (session.entry_url if session.custom_master else url) or url
                try:
                    try:
                        entry = _resolve_and_warm_master(pool, master_url)
                    except UpstreamTtfbTimeout:
                        # A MASTER THAT ARRIVED LATE IS NOT A DEAD STREAM.
                        #
                        # MEASURED 2026-11-11 (gate run, `live#2`, Twitch
                        # caedrel): the prewarm's 1.5 s live-playlist budget
                        # expired, `live_upstream_error` was written, and the
                        # client's verdict poll painted "Falha na reprodução ao
                        # vivo" - while the SAME fetch was still in flight and
                        # returned the master at **1 859 ms**
                        # (`upstream_playlist server_ms=1859 ... bytes=4366
                        # status=200`), and the player's own `playlist_serve
                        # path=join_hit` then answered in 235 ms. The preview was
                        # one second from working and the rail reported it dead.
                        #
                        # The 1.5 s budget stays (it is the fast path); the
                        # retry is what makes a slow-but-alive master playable
                        # instead of terminal. It costs nothing on a healthy
                        # CDN (the first attempt answers) and only runs after a
                        # timeout has already been paid.
                        logger.info(
                            "live session %s master resolve timed out at the fast budget - retrying once",
                            session_id[:8],
                        )
                        entry = _resolve_and_warm_master(pool, master_url)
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
                # Interactive: this is the master-rebuild path a preview
                # needs to attach. Pin the user pool so the governor never
                # parks it (see get_vod_playback_sync's own docstring).
                master, _hdrs, _variants = get_vod_playback_sync(
                    vod_url, origin="user"
                )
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
                #
                # A `vod_url` that is NOT a VOD URL must fall through, not
                # fail. The popup sends the channel page (`https://kick.com/
                # <slug>`) when it has no VOD id, and `resolve_kick_stream_api`
                # raises `ValueError: Not a Kick VOD URL` for it — measured
                # 2026-11-15 — which aborted the whole archive resolve and left
                # `archive_duration=0.0` / no rail. The slug fallback below
                # recovers the channel from that same URL.
                try:
                    info = resolve_kick_stream_api(vod_url, origin="user")
                    master = info.m3u8_url
                except ValueError:
                    master = None
            if not master:
                from services.live_capture import kick_archive_info

                # THE MASTER CANNOT CARRY A SLUG. Kick serves live video from
                # `playback.live-video.net`, so `session.master_url` is a CDN
                # URL with no `kick.com/` in it and `_kick_slug_from_master`
                # answers None — measured 2026-11-15:
                #   _kick_slug_from_master("https://fa723fc1b171.us-west-2.
                #     playback.live-video.net/api/...channel.XQc...m3u8")
                #   -> None
                # so `kick_archive_info` was never called and the Kick DVR
                # `replay-playlist` route 404'd on every channel. The slug is
                # in the SESSION's page URLs (`vod_url`/`entry_url`), which is
                # exactly what the branch above already uses.
                slug = _kick_slug_from_master(session.master_url)
                if not slug:
                    for candidate in (vod_url, session.entry_url, session.vod_url):
                        slug = _kick_slug_from_master(candidate or "")
                        if slug:
                            break
                        # The popup may send the BARE slug or the channel page
                        # (`kick.com/<slug>`), because a Kick master carries
                        # none. A bare, sane slug is a valid answer — the
                        # page-URL parser rejects `videos`/`clips`/`api`, which
                        # is the only set that would mislead it.
                        bare = (candidate or "").strip().strip("/")
                        if bare and "/" not in bare and "." not in bare and bare.lower() not in (
                            "videos", "clips", "api", "hls",
                        ):
                            slug = bare
                            break
                info = kick_archive_info(slug) if slug else None
                master = (info or {}).get("url")
                # kick_archive_info is missing two things, both measured against
                # a real `stream.kick.com` archive on 2026-11-15:
                #
                #  1. NO USER-AGENT. The archive CDN answers **403** to a
                #     request without a desktop Chrome UA and **200** with one —
                #     same URL, same referer, four header sets tried:
                #       {} -> 403 · Referer only -> 403 · live headers -> 403
                #       · browser UA -> 200 (#EXT-X-STREAM-INF x5)
                #     So the rail got a master it could never read a segment
                #     from. The session's `http_headers` come from the LIVE
                #     master response (Referer/Origin, no UA), so they must be
                #     completed here rather than reused.
                #  2. A STALE TOKEN: `list_channel_videos_api` returns the m3u8
                #     captured at enumeration time. The VOD ID is stable, so
                #     re-resolving it mints a fresh one (the `vod_url` branch
                #     above does exactly this).
                vod_id = (info or {}).get("vod_id")
                if vod_id:
                    try:
                        from services.kick_api_service import resolve_kick_stream_api

                        fresh = resolve_kick_stream_api(
                            f"https://kick.com/{slug}/videos/{vod_id}", origin="user"
                        )
                        master = fresh.m3u8_url or master
                    except Exception as exc:  # noqa: BLE001 - keep the listed URL
                        logger.debug(
                            "live session %s: fresh kick archive token failed: %s",
                            session.session_id[:8],
                            exc,
                        )
                if master:
                    from services.http_fingerprint import BROWSER_USER_AGENT

                    session.http_headers.setdefault("Referer", "https://kick.com/")
                    session.http_headers.setdefault("Origin", "https://kick.com/")
                    session.http_headers.setdefault("User-Agent", BROWSER_USER_AGENT)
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

    THE CACHE HOLDS BYTES, AND THIS IS THE ONE PLACE THAT ENFORCES IT. One
    caller seeded it with `_rewrite_playlist(...)` — a `str` — and on the next
    serve `_live_stale_rung` called `.decode()` on it:
    `AttributeError: 'str' object has no attribute 'decode'`, which the resource
    route answered as a bare 502. Measured 2026-11-26 on the live lane: the
    YouTube media-playlist id 3f54ccdd7de18599 answered 502 three times
    (19:15:49, 19:16:26, 19:16:29) on a stream whose OTHER level ids served
    622 B in 422 ms — the same session, the same click, one cached body in the
    wrong type. Coercing here fixes every caller at once and keeps the readers
    (`_live_stale_rung`, `_playlist_cached`) on one type.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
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


# The rewritten cache above cannot answer the WARM's own questions: its bodies
# carry local `/api/preview/hls/<sid>/resource?id=…` URIs, while every warm path
# here parses the UPSTREAM variant/segment list (`session.master_text`, EXTINF
# sums, `urljoin` of segment URIs). That is why those readers used to call
# `_http_get_bytes` directly, around the cache — and paid for the same playlist
# twice inside one warm. Measured 2026-11-05 (Twitch VOD 2918807240, one click):
# `_apply_growing_vod_duration` fetched `720p60/index-dvr.m3u8` at create
# (+609 ms) and the warm's climb leg fetched that exact URL again at +5 953 ms;
# `_resolve_preview_entry` fetched the live master at +16 ms while the proxy
# warm fetched it too.
#
# So the raw body is kept beside the rewritten one, stamped when it was fetched,
# under the same TTL rule (`hls._playlist_ttl_for`) the rewritten entry is read
# with. A reader inside that window reads instead of fetching, and the bytes it
# gets ARE the bytes the direct fetch returned — no re-encoding, no rewrite.
# Bounds are deliberately smaller than the rewritten cache: these bodies exist
# for one warm, not for the life of the session.
_MAX_RAW_PLAYLIST_ENTRIES = 4
_MAX_RAW_PLAYLIST_BYTES = 4_000_000


def _raw_playlist_cache(session: PreviewSession) -> Dict[str, Tuple[bytes, float]]:
    cache = getattr(session, "raw_playlists", None)
    if cache is None:
        cache = {}
        session.raw_playlists = cache
    return cache


def _cache_raw_playlist(
    session: PreviewSession, url: str, body: bytes, now: Optional[float] = None
) -> None:
    """Store one RAW upstream playlist body, oldest-first eviction."""
    if not body:
        return
    with _PLAYLIST_CACHE_LOCK:
        cache = _raw_playlist_cache(session)
        cache.pop(url, None)
        cache[url] = (body, now if now is not None else time.time())
        while len(cache) > _MAX_RAW_PLAYLIST_ENTRIES:
            cache.pop(next(iter(cache)), None)
        total = sum(len(entry[0]) for entry in cache.values())
        while total > _MAX_RAW_PLAYLIST_BYTES and len(cache) > 1:
            dropped = cache.pop(next(iter(cache)), None)
            if dropped is None:
                break
            total -= len(dropped[0])


def _read_raw_playlist(
    session: PreviewSession, url: str, max_age: float
) -> Optional[bytes]:
    """This session's own raw body for `url`, while it is younger than `max_age`."""
    entry = _raw_playlist_cache(session).get(url)
    if entry is None:
        return None
    if time.time() - entry[1] >= max_age:
        return None
    return entry[0]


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
    new_url = _remap_youtube_url_after_refresh(
        failed_url,
        old_entry,
        old_variants,
        session,
        old_audio_url=old_audio,
    )
    # POINT THE IDS THE PLAYER ALREADY HOLDS AT THE FRESH URLS — the same
    # continuity `_twitch_live_refresh_and_remap` gives, and the thing this
    # function was missing.
    #
    # Measured 2026-11-26 on the YouTube live lane: one media-playlist id
    # (`49d0e8bf911867b9`, a `manifest.googlevideo.com` index) answered 502 at
    # 18:48:48, 18:49:16 and 18:49:18 while a DIFFERENT id served the same
    # playlist 622 B in 438 ms. The player reloads its level playlist by the
    # digest it already has, so a re-resolve that only aliases the ENTRY digest
    # (session.py's `_old_player_entry` branch) leaves every level id pinned to
    # a spent signature: the retry re-resolves the session and then answers the
    # same dead id again, forever. `_remap_youtube_url_after_refresh` returns
    # None unless the failed url is one of the new variant entries, so this
    # must not depend on its answer.
    _alias_refreshed_youtube_ids(session, old_entry, old_variants, old_audio)
    return new_url


def _alias_refreshed_youtube_ids(
    session: PreviewSession,
    old_entry: str,
    old_variants: List[Tuple[int, str]],
    old_audio: str,
) -> None:
    """Alias every URL the player may still poll to its fresh counterpart.

    Best-effort by construction: one bookkeeping failure must never fail a
    re-resolve that has already succeeded upstream.
    """
    try:
        pairs: List[Tuple[str, str]] = []
        if old_entry and session.entry_url:
            pairs.append((old_entry, session.entry_url))
        fresh_by_height = {h: u for h, u in session.variant_entries if u}
        for height, old_url in old_variants:
            fresh = fresh_by_height.get(height)
            if fresh:
                pairs.append((old_url, fresh))
        if old_audio and session.preview_audio_url:
            pairs.append((old_audio, session.preview_audio_url))
        for old_url, fresh_url in pairs:
            if old_url and fresh_url and old_url != fresh_url:
                session.resource_map[hashlib.sha256(old_url.encode()).hexdigest()[:16]] = fresh_url
    except Exception:  # noqa: BLE001 - never fail a completed resolve
        logger.debug("session: youtube id alias failed", exc_info=True)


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
    # The URL a PLAYING live session currently hands the browser as its level
    # (the synthetic master's variant). A re-resolve re-signs it, so the digest
    # the player polls dies unless it is aliased below.
    _old_player_entry = session.entry_url if getattr(session, "is_live", False) else ""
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
    if (
        _old_player_entry
        and session.entry_url
        and _old_player_entry != session.entry_url
    ):
        # THE PLAYER HOLDS THIS ID AND NEVER RE-READS THE MASTER. hls.js reloads
        # the media playlist every #EXT-X-TARGETDURATION, and the id it uses is
        # the digest of the URL that was just re-signed. Without the alias the
        # reload answers `404 Unknown preview resource` for the rest of the
        # session: playback runs to the end of the last parsed window and stops
        # (measured 2026-11-09: clock frozen at ct 29.9 s = 15 x EXTINF 2.0).
        # Keeping id -> current URL is the same continuity `_resource_id`
        # already gives a re-used upstream URL; the per-body index still bounds
        # growth.
        _rid = hashlib.sha256(_old_player_entry.encode()).hexdigest()[:16]
        session.resource_map[_rid] = session.entry_url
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


def _non_window_ready(session: PreviewSession) -> bool:
    """The one readiness verdict a non-window session has: all three flags equal.

    `playlist_ready`, `segment_buffer_ready` and `mux_ready` collapse to the same
    question outside window HLS — "can this session serve its master / is the
    entry's mux done" — and used to be asked three times per status poll.
    """
    if session.platform == "YouTube" and _youtube_entry_needs_mux(session):
        return session.mux_status == "ready" or bool(_youtube_mux_file_if_ready(session))
    # A session that cannot serve a master is NOT ready, whatever its other
    # flags say: the old unconditional True is what made /status answer
    # `playlist_ready=true` for a session whose master.m3u8 was a 404.
    return not _servability_error(session)


def preview_readiness(session: PreviewSession) -> Tuple[bool, bool, bool]:
    """``(mux_ready, playlist_ready, segment_buffer_ready)`` in ONE pass.

    The three flags share every input they have — the session flags, the
    segment directory, ``window.m3u8`` and ``.mux_start`` — so asking them
    separately read ``window.m3u8`` 4x, ``.mux_start`` 2x and scanned
    ``window_hls/`` 2x per ``preview_session_mux_status`` poll (measured
    2026-11-26; the panel repeats that poll every 2 500 ms while a preview is
    open). ``/api/preview/session`` needs the same three fields and now pays
    the same single pass.
    """
    if _session_not_playable(session):
        return False, False, False
    if getattr(session, "dash_window_hls", False):
        return _window_hls_readiness(session)
    ready = _non_window_ready(session)
    return ready, ready, ready


def preview_playlist_ready(session: PreviewSession) -> bool:
    """True when the player can attach (full VOD playlist or direct URL exists)."""
    return preview_readiness(session)[1]


def preview_segment_buffer_ready(session: PreviewSession) -> bool:
    """True when the first playback segment is on disk (window HLS seg0 ready)."""
    return preview_readiness(session)[2]


def preview_mux_ready(session: PreviewSession) -> bool:
    """True when mux is complete enough for playback.

    For window HLS, ready when ``window.m3u8`` is complete (contains
    ``#EXT-X-ENDLIST``) OR every contiguous segment the playlist declares is
    on disk. See `preview_readiness` for why this is a snapshot, not a probe.
    """
    return preview_readiness(session)[0]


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
    # ONE readiness pass for the whole payload: the schedule decision, the
    # `ready` flag and the two other flags all come from the same snapshot
    # (see `preview_readiness` — separate probes cost 4x window.m3u8,
    # 2x .mux_start and 2 scans per poll).
    ready, playlist_ready, segment_buffer_ready = preview_readiness(session)
    if getattr(session, "dash_window_hls", False) and not ready:
        schedule_youtube_window_hls_mux(session_id)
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
        "playlist_ready": playlist_ready,
        "segment_buffer_ready": segment_buffer_ready,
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
        #
        # A TIMEOUT IS VOID ONCE THE PLAYLIST PLAYS. Measured 2026-11-11: the
        # prewarm hit its 1.5 s TTFB budget, wrote the error, and the late fetch
        # then filled the playlist cache - the player served the master in
        # 235 ms while `/status` still carried the timeout, and the client polls
        # `live_upstream_error` BEFORE media, so the popup painted a failure
        # over a session that was about to play. A hard verdict (403, "not
        # currently live", an HTML error page) keeps standing; a TTFB timeout
        # describes the attempt, never the stream.
        live_err = session.live_upstream_error or ""
        # A HARD UPSTREAM ERROR IS VOID ON THE SAME TERMS AS A TIMEOUT
        # (measured 2026-11-12). The prewarm races several edge URLs; one of
        # them answered `upstream HTTP 403 for ...us-west-2.playback.live-video.net`
        # while the same session served its master in 277 ms and its first rung
        # in 139 ms / 4 021 B. `/status` kept the 403, the popup appended it to
        # "Live playback failed" and painted a failure over a stream that was
        # playing (`marks {mount:0, manifest:37}`). The question the field
        # answers is "is this stream dead?", so the evidence that settles it is
        # the master body arriving - for a 403 exactly as for a timeout.
        if live_err:
            # `playlist_ready` is NOT the test: it answers "this session could
            # serve a master" (`not _servability_error`), which is true for a
            # session whose only fetch timed out. The fact that the timeout is
            # void is that the MASTER BODY ARRIVED, and the proxy's playlist
            # cache is where that landing is recorded - the same cache the
            # player's `path=join_hit` served from in the measured run.
            try:
                # A LOCALLY BUILT MASTER IS THE STRONGEST EVIDENCE THERE IS: it
                # exists only when the client's own resolve handed this session
                # playable variants, so the channel is live and a prewarm edge
                # that 403'd is stale noise, not a verdict about the stream.
                if getattr(session, "custom_master", None):
                    arrived = True
                else:
                    from services.preview.hls import _playlist_cached

                    arrived = _playlist_cached(
                        session,
                        (session.entry_url if session.custom_master else session.master_url)
                        or session.vod_url
                        or "",
                    )
            except Exception:  # noqa: BLE001 - a status read never raises
                arrived = None
            if arrived:
                live_err = ""
                session.live_upstream_error = None
        status["live_upstream_error"] = live_err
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
    """LRU eviction for full-mux persistent cache — removes oldest files when budget exceeded.

    ONE `os.scandir` pass, the same shape `window_hls._scan_segments` documents
    (48.7 ms of `glob` + `Path.stat` against 0.45 ms of one `scandir` over 400
    entries — 108x, measured 2026-11-15). This used to walk `glob("*.mp4")` and
    then `Path.stat` every match THREE times: once for the size sum, once as the
    LRU sort key, once again per eviction. Windows returns the size and the
    mtime from the directory entry the scan already read, so the sum, the sort
    and the eviction all run off the collected rows and a file that is already
    under budget costs no stat at all.
    """
    cache_dir = _full_mux_cache_dir()
    if not cache_dir.is_dir():
        return
    rows: List[Tuple[float, int, str]] = []  # (mtime, size, name)
    total = 0
    try:
        with os.scandir(cache_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".mp4"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                total += st.st_size
                rows.append((st.st_mtime, st.st_size, entry.name))
    except OSError:
        return
    max_bytes = max_mb * 1024 * 1024
    if total <= max_bytes or not rows:
        return
    rows.sort(key=lambda row: row[0])  # LRU by mtime, as before
    for _mtime, sz, name in rows:
        if total <= max_bytes:
            break
        try:
            (cache_dir / name).unlink()
            total -= sz
            logger.debug(
                "full-mux cache evicted %s (%d MB), total now %d MB",
                name,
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


def _finalize_youtube_session(
    session: PreviewSession,
    crop_start: float,
    *,
    defer_warm: bool = False,
    disk_only: bool = False,
) -> PreviewSession:
    """post-register work that both the inline and snapshot-reuse
    create_session paths share. Runs the mux cache check, schedules the
    background full mux / window-HLS mux, prewarms the first segment,
    and emits the diagnostic log line.

    `disk_only` is the warm-snapshot route's promise made true: that route
    answers "no resolve, no network", and the playlist warm below is a real
    upstream fetch. MEASURED 2026-11-09 against the running server:
    `GET /api/preview/warm/status?session=1` cost a CONSTANT 2 021 ms per call
    (three calls, same session id) because of it — which is 2 s of black screen
    for a click that the disk lane was meant to make free. The player fetches
    the playlist through the proxy when it needs one; the route must not.
    """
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
        not disk_only
        and session.platform == "YouTube"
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
    if not defer_warm:
        # `defer_warm` is the pending-shell path: that resolve's id is adopted
        # away microseconds later (`_adopt_resolved_session`), and the warm is
        # re-armed there under the id the client actually holds. Starting one
        # here too meant the SAME playlist was fetched twice for one click —
        # measured 2026-11-05 (PS08, Twitch VOD 2917872953): `160p30/index-
        # muted-….m3u8` at +1 781 ms under the resolved id and at +1 797 ms
        # under the shell id.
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
        seeded = _seed_from_youtube_dash_head(session, out, start)
        if seeded is not None:
            return seeded
        video_url = _variant_url_for_height(session, height) or session.entry_url
        # THE BYTE-RANGE PATH NEEDS THE FORMAT. `_googlevideo_byte_range` turns
        # [start, end] into a byte span only when it can learn the stream's
        # duration and length; `_stash_youtube_preview_formats` keeps exactly
        # that metadata on the session for this call, and it was not being
        # passed — so every cold YouTube VOD mux read the stream from its START
        # to reach `-ss start`. Measured 2026-11-09: create answered in 92 ms and
        # `playlist_ready` only at 24 318 ms for `sVfLiVU8YD0` (8x the 3 s
        # budget); the same video's warm create is 7-8 ms once the mux exists.
        _download_muxed_dash_clip(
            video_url,
            session.preview_audio_url or "",
            str(out),
            start_sec=start,
            end_sec=end,
            headers=_merge_youtube_session_cookies(
                session.http_headers, session.vod_url
            ),
            video_fmt=getattr(session, "preview_video_fmt", None),
            vod_duration=float(getattr(session, "duration_sec", 0) or 0),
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


def _seed_from_youtube_dash_head(session: PreviewSession, out: Path, start: float) -> Optional[Path]:
    """Copy a DASH head the warm pass already muxed, instead of re-running ffmpeg.

    MEASURED (SS179 / SS18.2): `yt-dlp -F` shows some YouTube videos with EVERY
    video format `video only` at every height, so no progressive tier exists and
    the click's own two-stream ffmpeg is the only producer - while the warm leg
    has ALREADY run that same ffmpeg and stored a complete `_DASH_HEAD_SEC` file
    (`services/preview/prog_head.py:dash_head_path`; 127 457 B, 7.03 s measured
    on VfJedNCmmIU). Copying it removes both upstream fetches and the mux from
    the click.

    Constraints, each one measured or structural:
    * the head covers `[0, _DASH_HEAD_SEC]`, so it is used ONLY when the request's
      window starts at the media start (`start <= 0.5`) - otherwise the window
      would be silently short;
    * it is never spliced into an upstream (`_try_prog_head_proxy` refuses a
      `dash_mux` head for that reason);
    * a head under `_DASH_HEAD_MIN_BYTES` is not a complete file.
    """
    if start > 0.5:
        return None
    try:
        from services.preview import prog_head
        from services.youtube_innertube import extract_video_id

        vid = extract_video_id(session.vod_url or "")
        if not vid:
            return None
        head = prog_head.dash_head_path(vid)
        if head is None or not head.is_file():
            return None
        size = head.stat().st_size
        if size < prog_head._DASH_HEAD_MIN_BYTES:
            return None
        shutil.copyfile(head, out)
        logger.info(
            "preview mux seeded from the DASH head %s (%.0f KB) for %s",
            head.name, size / 1000, vid,
        )
        return out
    except Exception:
        logger.debug("session: dash head seed swallowed", exc_info=True)
        return None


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
# A LIVE answer is not an alternative to the chain — it is the ONLY answer a
# broadcast can produce (the anonymous ladder returns None for one, measured
# 2026-11-07: 2 245 ms spent, nothing returned). So it gets its own, longer
# window instead of borrowing the ladder's 2.8 s: the measured cold `live_fast`
# answer is 2 559 ms and the resolve monitor kills a session at 15 000 ms, so
# this is the difference between "preview" and "no media at all", not a
# preference between two doors.
_LIVE_ANSWER_ACCEPT_SEC = 6.0
# The chain gets its own workers: it is the long leg (seconds), and sharing the
# anonymous probe's pool would let two cold clicks queue the probe behind it.
_PREVIEW_CHAIN_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="preview-chain"
)
# The live probe is ONE InnerTube POST (`live_head_only`), so two workers cover
# concurrent clicks; it never shares the anonymous ladder's pool, which the
# comments above record as the bottleneck for a burst of clicks.
_LIVE_PROBE_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="preview-live-probe"
)


# The decision a resolve makes when the YouTube bot gate is armed. Pure, so
# `bend_core/LAWS.bend` can state it as a law and a proof can discharge it:
#   gate_armed_never_refuses_a_playable_rung
GATE_CONTINUE = "continue"
GATE_SERVE_ANONYM = "serve-anonymous"
GATE_REFUSE = "refuse"


def gate_armed_policy(armed: bool, anon_playable: bool) -> str:
    """What a YouTube resolve does given the gate and what it already holds.

    `continue` - the gate is open, walk the normal ladder.
    `serve-anonymous` - armed, and a playable rung is in hand: serve it. An
    armed gate is an IP-level bot wall; the anonymous ladder is documented to
    survive it, and the only reason its answer is normally set aside is that a
    cookie-holder deserves a full ladder. While armed there is no ladder to
    lose, so refusing here costs the user the whole freeze window.
    `refuse` - armed with nothing in hand: the only honest answer.
    """
    if not armed:
        return GATE_CONTINUE
    return GATE_SERVE_ANONYM if anon_playable else GATE_REFUSE


# A freeze armed by BACKGROUND work may not swallow a click (owner requirement:
# "para de fazer timeout. fail fast ou sucesso" is about WAITING, not about
# refusing a video that plays). Measured 2026-11-09 on this box: with the gate
# armed by a warm pass, `_extract_youtube_preview_info` refused `bXmj5_duK_s` in
# 344 ms, and the same call resolved it in 3 531 ms with the gate open. So a
# background-armed freeze gets one bounded attempt of its own; the healthy
# answers measured here are 0.3-2.8 s, which makes 8 s several times the honest
# cost and still far under the 15 s first-output ceiling.
_USER_GATE_BYPASS_BUDGET_SEC = 8.0


def gate_user_bypass(armed: bool, armed_by: str) -> bool:
    """True when the freeze was armed by background work only.

    Pure, so the rule is testable without a network: an arm recorded with
    origin='user' means YouTube actually refused the person waiting, and that
    refusal is what the freeze is for. Any other arm is a background guess.
    """
    return bool(armed) and (armed_by or "") != "user"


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


def _live_broadcast_answer(live_fut, vid: Optional[str]) -> Optional[dict]:
    """The live probe's answer when it says the video is a broadcast in HLS.

    ``live_fast=True`` is ONE InnerTube client (ANDROID), and for a live video
    its answer IS the preview: 6 ``m3u8_native`` rungs, no mux, no ladder to
    wait for. Measured on this box 2026-11-07: 2 559 ms on the process's first
    live video, 292 ms warm — against 15 000 ms of resolve that produced no
    output at all before the session monitor killed it.

    A VOD answer is NOT accepted here: the ladder the auth chain returns is
    better than one client's list, and returning early would trade it away.
    Never raises — a miss is just a miss.

    NEVER BLOCKS: this is a poll of a future that may not be done; the waiting
    belongs to the caller's own budget loop (`_first_playable_answer`). A
    `deadline` parameter used to sit here and both call sites passed the CURRENT
    time, so its `timeout` was always zero — a signature promising a wait the
    body never performed.
    """
    if live_fut is None:
        return None
    try:
        info = live_fut.result(timeout=0)
    except Exception:  # noqa: BLE001 - a failed probe must cost nothing
        return None
    if not info or info.get("live_status") != "is_live":
        return None
    from services.youtube_innertube import _info_carries_hls_master

    if not _info_carries_hls_master(info):
        return None
    logger.info(
        "preview resolve: live HLS answer taken for %s (the anon ladder cannot "
        "answer a broadcast)", (vid or "")[:40],
    )
    return info


def _rearm_user_gate_if_refused(vid: Optional[str], exc: BaseException) -> None:
    """A real refusal of the user's own attempt owns the freeze from here on.

    Only a genuine bot refusal re-arms. The generic "YouTube preview
    unavailable for this video" text matches the gate's marker list, so
    classifying on the exception text ALONE would turn any failure into a
    user-owned freeze and close the bypass for the rest of the window — the
    exact opposite of "re-arm only on a real refusal".
    """
    msg = (str(exc) or "").lower()
    refused = "sign in to confirm" in msg or "not a bot" in msg
    if not refused and vid:
        try:
            from services.youtube_innertube import innertube_playability_verdict

            _kind, status, reason = innertube_playability_verdict(vid) or ("", "", "")
            lowered = (reason or "").lower()
            refused = status == "LOGIN_REQUIRED" and (
                "bot" in lowered or "confirm" in lowered
            )
        except Exception:  # noqa: BLE001 - the verdict is evidence, not a dependency
            refused = False
    if not refused:
        return
    try:
        from services.yt_gate import note_youtube_gate

        note_youtube_gate(
            (str(exc) or "LOGIN_REQUIRED bot gate")[:200],
            surface="metadata",
            origin="user",
        )
        logger.info(
            "preview resolve: the click's own attempt was refused - freeze "
            "re-armed as user-origin vid=%s",
            (vid or "")[:40],
        )
    except Exception:  # noqa: BLE001 - instrumentation must never mask the failure
        logger.debug("session: swallowed in a best-effort path", exc_info=True)


def _first_playable_answer(
    chain_fut,
    anon_fut,
    deadline: float,
    vid: Optional[str],
    anon_declined: Optional[dict] = None,
    live_fut=None,
    live_deadline: Optional[float] = None,
    chain_budget_s: Optional[float] = None,
):
    """Return whichever of the two answers can play first, chain last.

    Returns the chain's dict, or the anonymous dict when it lands and serves
    inside ``deadline``. Raises only the chain's own exception - which is what
    the caller's failure handling (negative cache, warm kickoff) expects.

    ``anon_declined`` is an anonymous answer the ladder rule already set aside
    (cookies imported, a single rung): it may NOT win early - that would spend
    the chain's ladder for nothing - but it is what the budget falls back to.

    ``live_fut`` is the `live_fast` probe. A broadcast's ONLY fast answer, and
    the anonymous ladder above can never produce one (it returns None for a
    live video, measured 2026-11-07), so a live HLS answer wins as soon as it
    lands — see `_live_broadcast_answer`.
    ``chain_budget_s`` bounds the final wait on the chain. ``None`` keeps the
    historical unbounded wait (the click's own chain is allowed its measured
    24-40 s wall); a number is for a caller that must answer inside a budget of
    its own — the user attempt made under a background-armed freeze.
    """
    live_pending = live_fut is not None
    while True:
        if chain_fut.done():
            return chain_fut.result()
        now = time.monotonic()
        # The live answer may outlive the ladder's window (see
        # `_LIVE_ANSWER_ACCEPT_SEC`): a broadcast has no other fast door, so the
        # loop keeps polling for it after the anon budget is spent. A probe that
        # has ANSWERED with "not live" (or with no HLS) is settled for good —
        # waiting out the live window for it would turn a VOD's 2.8 s budget into
        # 6 s for an answer that can never come.
        remaining = deadline - now
        live_remaining = (live_deadline if live_deadline is not None else deadline) - now
        if live_pending:
            live_answer = _live_broadcast_answer(live_fut, vid)
            if live_answer is not None:
                return live_answer
            if live_fut is None or live_fut.done():
                live_pending = False
        if remaining <= 0 and (not live_pending or live_remaining <= 0):
            break
        if remaining <= 0:
            # THE LIVE WINDOW IS FOR BROADCASTS ONLY. Once the ladder's budget
            # is spent, an answer already IN HAND settles the click: a queued
            # probe (the pool holds two) would otherwise hold a VOD's resolve
            # open to 6.0 s for an answer that cannot be `is_live`.
            if anon_declined is not None and _anon_answer_is_playable(anon_declined):
                break
            if anon_fut is not None and anon_fut.done():
                break
            time.sleep(min(0.025, max(live_remaining, 0.0)))
            continue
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
    return chain_fut.result(timeout=chain_budget_s)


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
            innertube_extract_info,
        )
        vid = extract_video_id(full_url)
    except Exception:
        vid = None
    anon_fut = None
    live_fut = None
    # Read the gate ONCE, at the top: it decides how long the anonymous probe may
    # hold this click (below) and whether the auth chain can possibly succeed
    # (after the anon block). Guarded YouTube previews are a GUARANTEED loss, and
    # the owner's requirement is verbatim "para de fazer timeout. fail fast ou
    # sucesso" - so the click must not sit in a spinner waiting out a freeze.
    from services.yt_gate import gate_armed_by, youtube_gate_active

    _gate_armed = youtube_gate_active()
    # A freeze armed by BACKGROUND work may not refuse a person's click: the
    # click gets one bounded attempt (see `gate_user_bypass` /
    # `_USER_GATE_BYPASS_BUDGET_SEC`). Only an interactive, full-chain resolve
    # qualifies — a bulk warm (`warm_light`, priority='background') stays
    # frozen, which is what the freeze is for.
    _user_bypass = (
        gate_user_bypass(_gate_armed, gate_armed_by())
        and priority == "interactive"
        and not warm_light
    )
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
        # A LIVE broadcast has no muxed progressive rung and no DASH ladder, so
        # the anonymous ladder above cannot answer it at all: measured 2026-11-07
        # on this box, `innertube_extract_anon_preview` spent 2 245 ms on a live
        # video and returned None, the click then paid the whole auth chain
        # (6 747 ms warm), and the cold case never produced output at all — the
        # session's 15 s resolve monitor killed it ("preview resolve produced no
        # output in 15000 ms"), which is what a pasted live URL did to the URL
        # card (two runs, 0 `<video>` in the DOM). ONE ANDROID client answers a
        # live video in 2 559 ms cold / 292 ms warm with `m3u8_native` formats
        # (measured, same box, `live_fast=True`), so it races here and a live
        # answer wins outright — a live preview IS a playlist attach.
        #
        # SUBMITTED LAZILY, on the anonymous timeout below, and never on the
        # path where the anonymous answer lands (review 2026-11-07): a healthy
        # VOD click answers in ~150 ms, and a probe submitted here would be one
        # extra `/player` POST per click, paid by the governor, whose answer
        # nobody reads. A live video is exactly the case where the anonymous
        # ladder does NOT answer, so the timeout is the honest trigger.
        def _start_live_probe():
            """The `live_fast` probe, started once, only where it can matter."""
            nonlocal live_fut
            if live_fut is not None or _gate_armed:
                return
            # Its OWN executor: two probes per click on the anonymous ladder's
            # 6 workers would halve a burst's headroom (`warm.py:1033` records
            # what happens when that pool serializes — clicks fall onto the
            # yt-dlp chain). One worker per click, one request per probe.
            live_fut = _LIVE_PROBE_EXECUTOR.submit(
                innertube_extract_info,
                full_url,
                live_fast=True,
                live_head_only=True,
                source="user",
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
            # The anonymous ladder did not answer in its head start — the shape
            # of a broadcast. Start the live probe now (see `_start_live_probe`).
            _start_live_probe()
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

    if _gate_armed and not _user_bypass:
        # A RUNG THAT PLAYS BEATS A HALF HOUR OF NOTHING (see
        # `gate_armed_policy`, which bend_core/LAWS.bend proves). Without this,
        # every YouTube click for the whole freeze window answered "YouTube
        # preview unavailable", the client retried the master 39 times and
        # painted no frame - measured 2026-11-09 on the warm gate, row 3:
        # 39 x master.m3u8 = 404 over 19 069 ms.
        _holdable = anon_declined is not None and _anon_answer_is_playable(
            anon_declined
        )
        _policy = gate_armed_policy(True, _holdable)
        if _policy == GATE_SERVE_ANONYM:
            logger.info(
                "preview resolve: gate armed, serving the anonymous rung vid=%s",
                (vid or full_url)[:40],
            )
            return anon_declined
        logger.info(
            "preview resolve skipped: YouTube gate armed (LOGIN_REQUIRED) vid=%s",
            (vid or full_url)[:40],
        )
        raise RuntimeError("YouTube preview unavailable for this video")
    if _user_bypass:
        logger.info(
            "preview resolve: background-armed freeze, giving the click its own "
            "%.0fs attempt vid=%s",
            _USER_GATE_BYPASS_BUDGET_SEC,
            (vid or full_url)[:40],
        )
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
                live_fut,
                _resolve_started + _LIVE_ANSWER_ACCEPT_SEC,
                # A background-armed freeze buys the click ONE bounded attempt,
                # not the chain's full 24-40 s wall (see
                # `_USER_GATE_BYPASS_BUDGET_SEC`).
                chain_budget_s=(
                    max(0.0, _resolve_started + _USER_GATE_BYPASS_BUDGET_SEC
                        - time.monotonic())
                    if _user_bypass
                    else None
                ),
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
            # A person's click may release a held single-rung answer early
            # (`_grace_release` in ytdlp_hls); a bulk warm may not. The flag
            # TRAVELS WITH THE OPTS because the race is invoked from the extract
            # pass, which never sees `priority`.
            opts["_interactive_click"] = bool(priority != "background" and not warm_light)
            info = cached_extract_info(full_url, opts, priority=priority)
    except Exception as exc:
        # ZERO wait: on this path the click is already failing, and a probe that
        # has not answered cannot be waited for (a VOD never satisfies the live
        # gate at all, so a wait here is pure latency in front of the error).
        live_answer = _live_broadcast_answer(live_fut, vid)
        if live_answer is not None:
            return live_answer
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
        if _user_bypass:
            # The click spent its own attempt and lost. If YouTube refused it as
            # a bot, the freeze is now USER-owned (and the next click is
            # refused fast instead of paying another 8 s); any other failure
            # leaves the background arm alone.
            _rearm_user_gate_if_refused(vid, exc)
        raise
    if _user_bypass:
        # The click answered while a background pass believed the IP was walled.
        # Leaving the freeze armed would refuse the NEXT click on a guess this
        # answer just disproved for interactive traffic.
        from services.yt_gate import clear_youtube_gate

        clear_youtube_gate()
        logger.info(
            "preview resolve: answered under a background-armed freeze - freeze "
            "lifted vid=%s",
            (vid or full_url)[:40],
        )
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


def _clip_error_is_terminal(exc: BaseException) -> bool:
    """True when the clip resolve failed because upstream says it is GONE.

    Delegates to `vod_availability.is_terminal_gone`, the single classifier the
    route already uses to choose its status code, so a clip the resolver calls
    terminal can never disagree with the answer the user is given.

    A clip is IMMUTABLE: unlike a live channel or a re-resolved VOD, a clip that
    Twitch reports as missing never reappears, so there is nothing to retry and
    the honest verdict is the terminal one (measured 2026-11-15: a saved clip
    answered `resolving=true` and then 503 for every later master request).
    """
    try:
        from services import vod_availability

        return vod_availability.is_terminal_gone(exc, "")
    except Exception:  # noqa: BLE001 - an unclassifiable failure is not terminal
        return False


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
    ladder: Optional[List[dict]] = None,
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

    ``ladder`` is the FULL set of rungs the viewer may reach. Omitting it — or
    passing a single rung — is what made a live preview permanently 480p: the
    master listed the small rung alone, so hls.js had nothing to climb to and
    no ABR ever ran. The opening rung is still the one named by ``video_url`` /
    ``height``, and hls.js starts on the lowest level regardless of listing
    order (`test_master_lowest_first` pins that), so carrying the whole ladder
    costs nothing at first frame and restores full quality once playback
    settles.
    """
    group = "live-audio"
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    if audio_url:
        session.allowed_hosts.update(_hosts_for_url(audio_url))
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{group}",NAME="main",'
            f'DEFAULT=YES,AUTOSELECT=YES,URI="{_proxy_url(session, audio_url)}"'
        )

    rungs = [r for r in (ladder or []) if r.get("url") and int(r.get("height") or 0) > 0]
    if not rungs:
        # NO LADDER: one rung that may legitimately carry no height at all — the
        # caller knows the URL and nothing else (a platform whose master is not
        # a per-quality list). Skipping it would emit a master with zero
        # variants, which is a hard player error, not a degraded preview.
        rungs = [{"height": int(height or 0), "url": video_url,
                  "width": 0, "tbr": 0.0, "muxed": not audio_url}]
    entries: List[tuple] = []
    for rung in rungs:
        h = int(rung.get("height") or 0)
        upstream = rung["url"]
        if not upstream:
            continue
        session.allowed_hosts.update(_hosts_for_url(upstream))
        w = int(rung.get("width") or 0) or (int(round(h * 16 / 9)) if h else 0)
        bandwidth = int(float(rung.get("tbr") or 0) * 1000) or 1_200_000
        res = f",RESOLUTION={w}x{h}" if h else ""
        # A muxed rung brings its own audio; a video-only one needs the group.
        needs_group = audio_url and not rung.get("muxed", not audio_url)
        audio_attr = f',AUDIO="{group}"' if needs_group else ""
        codecs = "avc1.4d401e,mp4a.40.2" if not needs_group else "avc1.4d401e"
        lines.append(
            f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth}{res},CODECS="{codecs}"{audio_attr}'
        )
        lines.append(_proxy_url(session, upstream))
        entries.append((h, upstream))

    session.custom_master = "\n".join(lines) + "\n"
    session.variant_entries = entries
    session.variant_muxed = {
        h: bool(next((r.get("muxed") for r in rungs
                      if int(r.get("height") or 0) == h), False))
        if ladder else (not audio_url)
        for h, _u in entries
    }
    opening = int(height or 0) or (entries[0][0] if entries else 0)
    session.preview_audio_url = audio_url or None
    session.entry_url = video_url
    logger.info(
        "live preview master id=%s opening=%s rungs=%d audio=%s",
        session.session_id[:8],
        opening or "?",
        len(entries),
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
        session.custom_master = _build_youtube_window_hls_master(
            session, _pick_mux_height(session, fast=True)
        )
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


_kick_window_hls_mux = schedule_youtube_window_hls_mux
proxy_window_hls_playlist = None  # set by shim below for backward compatibility
proxy_window_hls_playlist = _legacy_proxy_window_hls_playlist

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
# (answer, published_at) — a JOINED answer only, valid for the seconds a click
# and its paste-warm can be in flight together, never as a general cache.
_TWITCH_VOD_INFLIGHT_RESULT: Dict[str, tuple] = {}
_TWITCH_VOD_RESULT_TTL_SEC = 10.0
_TWITCH_VOD_INFLIGHT_LOCK = threading.Lock()


def _twitch_vod_playback_sync_once(
    url: str, *, origin: str, cache_key: Optional[str], prefer_height: int
):
    """The serial GQL -> Usher chain, resolved ONCE per URL for all waiters.

    Measured 2026-10-31 (Twitch VOD 2913537299, this box): the URL card's
    paste-warm and the user's click both resolved the same VOD, and the click
    logged ``gql_ms=3203`` while the warm's answer landed 2.6 s in and sat in
    the cache BEHIND it.

    The leader's ANSWER is published, not just its completion: the first shape
    of this waited on the event and then re-ran the whole chain whenever the
    answer was not in `_get_resolved_stream_cached` (any failure, or a caller
    with no cache_key — the click path's own case). That is a shared
    computation in name only: every waiter still paid the GQL round trip. Now
    the leader stores its tuple in `_TWITCH_VOD_INFLIGHT_RESULT` and every
    waiter returns it, so N concurrent opens cost ONE chain.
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
        # Bounded by the leader's own budget, not a cap of our own: the leader
        # is one GQL+Usher round trip (measured 3.2 s worst case), and a waiter
        # that gives up must still be able to answer itself.
        inflight.wait(timeout=8.0)
        # Read WITHOUT popping: 3 concurrent opens means 1 leader + 2 waiters,
        # and a pop would send the second waiter back down the chain. The entry
        # is short-lived (`_TWITCH_VOD_RESULT_TTL_SEC`) so a later, unrelated
        # request cannot be served an answer that has since expired.
        with _TWITCH_VOD_INFLIGHT_LOCK:
            held = _TWITCH_VOD_INFLIGHT_RESULT.get(key)
            shared = held[0] if held and (time.time() - held[1]) < _TWITCH_VOD_RESULT_TTL_SEC else None
            if held is not None and shared is None:
                _TWITCH_VOD_INFLIGHT_RESULT.pop(key, None)
        if shared is not None:
            logger.info("twitch resolve joined an in-flight resolve vid-key=%s", key)
            return shared
        if cache_key:
            cached = _get_resolved_stream_cached(cache_key)
            if cached is not None:
                logger.info("twitch resolve joined an in-flight warm vid-key=%s", key)
                return cached[0], cached[1], cached[3]
        return get_vod_playback_sync(url, origin=origin)
    try:
        answer = get_vod_playback_sync(url, origin=origin)
    except BaseException:
        # A failed leader must not hand waiters a poisoned answer, and it must
        # not leave them with nothing either: they resolve themselves.
        with _TWITCH_VOD_INFLIGHT_LOCK:
            _TWITCH_VOD_INFLIGHT.pop(key, None)
        inflight.set()
        raise
    with _TWITCH_VOD_INFLIGHT_LOCK:
        _TWITCH_VOD_INFLIGHT.pop(key, None)
        now = time.time()
        if len(_TWITCH_VOD_INFLIGHT_RESULT) > 64:
            _TWITCH_VOD_INFLIGHT_RESULT.clear()
        _TWITCH_VOD_INFLIGHT_RESULT[key] = (answer, now)
    inflight.set()
    return answer


def resolve_stream_info(
    url: str,
    prefer_height: int = 720,
    *,
    force_fresh: bool = False,
    warm_light: bool = False,
    origin: str = "auto",
    priority: str = "interactive",
    skip_warm_head: bool = False,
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

    ``skip_warm_head`` refuses the warm-head shortcut below and pays the real
    platform resolve. The shortcut answers ``""`` because the head on disk can
    serve the master, which is fine for a click but wrong for a caller that
    needs an entry URL of its own (registry recovery, master rebuild): the head
    is evictable, and a session holding ``""`` dies with it.
    """
    platform = detect_platform(url)
    headers: dict = {}

    # A WARM VOD's session needs no resolve at all: the head, its media playlist
    # and its segments are on disk (the refresher keeps the newest 8 per platform
    # per channel), and the master route builds the manifest from them. Measured
    # 2026-11-08 on the gate arms: the Twitch session-create phase alone cost
    # 357-552 ms on rows whose warm status said ready BEFORE the click, and it was
    # the largest remaining phase on 8/8 Twitch arms and on 3/8 Kick arms. The
    # master route then answers in ~31 ms off disk instead of waiting for GQL.
    if platform in ("Twitch", "Kick") and not is_clip_url(url) and not skip_warm_head:
        from services.preview.vod_head import warmed_media_playlist

        if warmed_media_playlist(url, platform):
            logger.info("preview resolve skipped: warm head on disk platform=%s", platform)
            return "", {}, platform, [], "hls", None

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

        terminal_error: Optional[BaseException] = None
        gql_error: Optional[BaseException] = None
        try:
            variants = get_clip_signed_variants_sync(url)
        except Exception as exc:
            # A DELETED CLIP SAYS SO, and that verdict must survive the
            # fallback chain (measured 2026-11-15). This used to be a bare
            # debug log, so `RuntimeError("Twitch clip not found: <slug>")` from
            # GQL was discarded and replaced by the generic "no progressive
            # formats" below — a message that classifies as 500, is never
            # remembered as gone, and left the click retrying a deleted clip
            # forever. Keep the terminal one and raise it when nothing else
            # serves the media.
            logger.debug("Twitch clip signed GQL resolve failed: %s", exc)
            gql_error = exc
            if _clip_error_is_terminal(exc):
                terminal_error = exc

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
            if terminal_error is not None:
                raise terminal_error
            if gql_error is not None:
                # SAY WHAT UPSTREAM SAID. "no progressive formats" claims the clip
                # was found and had none; MEASURED 2026-11-25, a clip Twitch
                # answered `clip not found` for (its page still 200) surfaced as
                # that sentence, so the URL card blamed the formats for a resolve
                # that never happened. The not-found stays TRANSIENT (see
                # `vod_availability.is_terminal_gone`), only the wording changes.
                raise RuntimeError(
                    f"Twitch clip resolve failed: {type(gql_error).__name__}: {gql_error}"
                ) from gql_error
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

        _phase_t0 = time.monotonic()
        info = (
            _reextract_youtube_for_preview(full_url)
            if force_fresh
            else _extract_youtube_preview_info(
                full_url, warm_light=warm_light, priority=priority
            )
        )
        _t_extract = time.monotonic() - _phase_t0
        _resolve_youtube_preview_audio(info)
        _dash_only = _youtube_info_is_dash_only_progressive(info)
        _t_reextract = 0.0
        if _dash_only:
            try:
                _t_re = time.monotonic()
                alt = _reextract_youtube_for_preview(full_url)
                _t_reextract = time.monotonic() - _t_re
                if alt and not _youtube_info_is_dash_only_progressive(alt):
                    info = alt
            except Exception as exc:
                logger.debug("youtube dash-only re-extract: %s", exc)
        # ONE line per click, because the click's own number (open->playable) is
        # the one the owner reads and it could not be attributed to a phase:
        # MEASURED 2026-11-20 on his larokashi click — five extracts answered in
        # 2.0 s, the session was created in 372 ms, and the picture only came at
        # 35.9 s with no line saying where the other 33 s went.
        logger.info(
            "youtube resolve phases vid=%s extract=%.0fms dash_only=%s reextract=%.0fms priority=%s",
            full_url.rsplit("=", 1)[-1][:11],
            _t_extract * 1000,
            _dash_only,
            _t_reextract * 1000,
            priority,
        )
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
            # A PARTIAL answer (a single 360 rung released on the click's grace
            # window) must not become the canonical resolve for this video: the
            # next click re-races (~2-3 s, the same answer it is aiming for) and
            # can pick up the full ladder instead of being pinned to 360 for the
            # life of the cache.
            if cache_key and not force_fresh and not (info or {}).get("_preview_partial"):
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
        # THE PROOF MAY ALREADY EXIST. The preview race proves its InnerTube
        # answer before letting it win (`_preview_serves`) and then this block
        # probed the SAME url a second time: an extra googlevideo round-trip on
        # the click path, which measured 1-3 s on a cold video (2026-11-20,
        # owner's clicks 10.5/13.6/35.9 s to playable). Re-probing a URL the
        # race already fetched bytes from cannot learn anything new, so the
        # existing verdict is used when it is about THIS url.
        if prog_url and bool((info or {}).get("_preview_serves")):
            _proven = {
                str(f.get("url") or "")
                for f in ((info or {}).get("formats") or [])
            }
            if prog_url in _proven:
                prog_serves = True
        if prog_url and not prog_serves:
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
    from services.preview.hls import _playlist_raw_bytes

    if session.variant_entries:
        picked = _pick_variant_by_height(session.variant_entries, prefer_height)
        if picked:
            return picked

    # Cache-first: the live create runs this concurrently with a proxy warm of
    # the SAME master, and the warm's climb leg re-reads the media playlist the
    # create-time probe already fetched (PS08). `_playlist_raw_bytes` returns the
    # raw body, which is what the variant pick needs.
    data = _playlist_raw_bytes(session, entry_url)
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
    entry_is_playlist = ".m3u8" in session.entry_url
    text = ""
    if not entry_is_playlist:
        # A WARM session's entry is the VOD PAGE (session.entry_url = url, kept
        # for provenance), so the probe below was an HTTP GET of an HTML page on
        # every warm click — measured 2026-11-09 (gate --phase, 8 rows/platform):
        # session-create 181-236 ms on Twitch and 115-128 ms on Kick, against
        # 35-50 ms on YouTube, which never takes this branch. The page can never
        # sum to a duration, so the fetch bought nothing. What the probe wants is
        # the MEDIA PLAYLIST the warm pass already stored on disk, and the head
        # answers that with a read.
        try:
            from services.preview.vod_head import lookup_playlist, warmed_media_playlist

            warmed = warmed_media_playlist(
                getattr(session, "vod_url", "") or "", session.platform or ""
            )
            if warmed:
                body = lookup_playlist(session, warmed[0])
                if body:
                    text = body.decode("utf-8", errors="replace")
        except Exception:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if not text:
            return
    else:
        try:
            from services.preview.hls import _playlist_raw_bytes

            data = _playlist_raw_bytes(session, session.entry_url)
        except Exception:
            return
        text = data.decode("utf-8", errors="replace")
    total = _playlist_total_duration(text)
    # Only the RAW upstream branch can answer "is this still recording": a body
    # served from the head was stored by a resolve that already called the row a
    # VOD (`_store_playlist(..., allow_open=True)`), and Twitch ships a COMPLETED
    # VOD's media playlist in DVR shape (no ENDLIST). Re-deriving growth from the
    # text there would flip every finished Twitch VOD to `growing_vod=True` ->
    # `playlist_ttl_sec = 2.0` and the frontend's live knobs
    # (`liveSyncDuration: 3`, `previewIsLiveRef`) on a video that is not live.
    session.growing_vod = False if not entry_is_playlist else "#EXT-X-ENDLIST" not in text
    # Seed the proxy's rewritten-playlist cache from this probe — the browser's
    # first media-playlist request then hits the cache instead of re-fetching
    # the same upstream playlist through the proxy (the create-time probe was
    # previously thrown away). Completed VODs get a 30s TTL so the seed survives
    # until hls.js asks; growing VODs keep the short TTL so live knobs pick up
    # newly published segments.
    session.playlist_ttl_sec = 2.0 if session.growing_vod else 30.0
    if entry_is_playlist and text.lstrip().startswith("#EXTM3U"):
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
    """Keep the session cache under ``SESSION_CACHE_MAX_BYTES`` — 1 write in N.

    A full session cache paid an ``iterdir`` + ``stat`` + ``sort`` on EVERY
    segment write: measured 2026-11-05, 16.65 ms per write with 400 files in the
    directory, on a code path whose whole job is writing one fragment. The
    ceiling is reached by any preview watched for a few minutes, so this was not
    an edge case.

    The sweep itself is ONE ``os.scandir`` pass now, the shape
    ``window_hls._scan_segments`` measured (0.45 ms against ``glob`` + ``Path.stat``
    48.7 ms over 400 entries, 108x): the atime and the size come back from the
    directory entry Windows already read, so a sweep costs one directory read
    instead of an ``iterdir`` plus a ``Path.stat`` per file. WHEN it sweeps is
    unchanged — the counters and ``_EVICT_SLACK_BYTES`` below still decide that.

    Same shape as ``snapshot_store._prune_amortised``: a module counter and one
    full sweep every ``_EVICT_EVERY_WRITES`` writes. A counter alone is not
    enough here — that ceiling bounds DISK, not latency, so the directory may
    also not drift far past it: a write that takes the overshoot past
    ``_EVICT_SLACK_BYTES`` (about one large fragment) sweeps immediately.
    """
    global _writes_since_evict
    over = session.cache_bytes - SESSION_CACHE_MAX_BYTES
    if over <= 0:
        return
    _writes_since_evict += 1
    if over < _EVICT_SLACK_BYTES and _writes_since_evict % _EVICT_EVERY_WRITES:
        return
    files: list[tuple[float, str, int]] = []
    try:
        with os.scandir(session.cache_dir) as entries:
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                files.append((st.st_atime, entry.name, st.st_size))
    except OSError:
        return
    files.sort(key=lambda row: row[0])  # LRU by atime, as before
    for _atime, name, size in files:
        if session.cache_bytes <= SESSION_CACHE_MAX_BYTES:
            break
        try:
            (session.cache_dir / name).unlink()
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


def _playlist_says_live(text: str) -> bool:
    """Does this MEDIA playlist body belong to a broadcast?

    A playlist that has not ended is still growing, and that — not a clock, not
    a flag from another door — is the definition of a live stream. Two escapes
    keep a VOD from being mislabelled by the same rule:

    * `#EXT-X-ENDLIST` ends a VOD;
    * `#EXT-X-PLAYLIST-TYPE:VOD` declares one whose endlist has not landed yet
      (a finished Twitch DVR that is still being published, a growing upload).

    Each tag is read where it lives: `ENDLIST` is a TRAILING tag and
    `PLAYLIST-TYPE` is a HEADER tag, while bodies run to 992 KB (the 29 h Twitch
    DVR measured in `_prewarm_session`). Reading both off one end of such a body
    is how a growing VOD gets called a live stream.
    """
    if "#EXT-X-ENDLIST" in text[-4096:]:
        return False
    if "#EXT-X-PLAYLIST-TYPE:VOD" in text[:4096]:
        return False
    return True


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
        if session.is_live:
            # A broadcast's first frame blocks on the master, its rung and its
            # first fragments — the same three fetches `_prewarm_live_edge`
            # exists for, and the reason a resumed live session warms them
            # already. Without this branch the card's resolved live session took
            # the VOD prewarm, while the player waited on the CDN: measured
            # 2026-11-07, `upstream_playlist 468 ms` + `segment_serve ttfb
            # 453 ms` after `session_resolved 781 ms` (card total 3 388 ms).
            _prewarm_live_edge(session_id)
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
    from services.preview.hls import _playlist_raw_bytes, proxy_segment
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

        raw = _playlist_raw_bytes(session, warm_url)
        if not raw:
            return

        text = raw.decode("utf-8", errors="replace")
        # A MEDIA PLAYLIST WITHOUT `#EXT-X-ENDLIST` IS A BROADCAST, and this is
        # the only place that holds the bytes for free. The resolve's own
        # `live_status` never reaches a session rebuilt from a warm snapshot
        # (measured 2026-11-07: snapshot for `jiua2V9q9V0` carried
        # `explore_yt_info` as absent, so the click path had no live flag at
        # all), and a live session left at the 30 s playlist TTL re-serves a
        # frozen window to the player. The body is already here; read the flag
        # off it.
        if (
            not session.is_live
            # YOUTUBE ONLY, and never over a growing VOD: `create_live_session`
            # already sets the flag for Kick/Twitch, and `_apply_growing_vod_duration`
            # owns the in-progress-VOD case on those platforms (it derives
            # `growing_vod` from this same test). Claiming them here would put a
            # Twitch VOD in the live keepwarm and shrink its playlist budget
            # (review 2026-11-07).
            and (session.platform or "") == "YouTube"
            and not getattr(session, "growing_vod", False)
            and _playlist_says_live(text)
        ):
            session.is_live = True
            session.playlist_ttl_sec = LIVE_MEDIA_PLAYLIST_TTL_SEC
            logger.info(
                "session marked live from the playlist session=%s fp=%s — the "
                "LIVE warm takes over (this one was about to warm a DVR head "
                "nobody opens)",
                session_id[:8],
                _playlist_url_fp(warm_url),
            )
            # REROUTE, not just relabel. Measured 2026-11-07 (YouTube live
            # `54112f76`): the VOD warm ran first because the flag arrived from
            # this very body one second later, and it warmed segment 0 of the
            # DVR (75 KB) while the player opened three fragments back from the
            # edge — the gate was a 298 KB fragment at 1 030 ms TTFB that the
            # warm had never asked for. A broadcast's warm is the edge, so hand
            # the session to the warm that knows that.
            _prewarm_live_edge(session_id)
            return
        # ONE parse for the whole warm. This body used to be walked three times
        # - `_rewrite_playlist` (split + resolve + hash), `_parse_playlist_assets`
        # (split + `urljoin` every line again) and `_segment_index_for_time`
        # (split again) - measured 2026-11-05 at 48.5 + 144.3 + 1.1 ms on a 29 h
        # Twitch DVR body (992 179 B, 32 000 segments); the interleaved A/B went
        # from 253.0 ms to 118.4 ms. All three read the same bytes here, so they
        # now read the same parse.
        parsed = parse_playlist(text, warm_url)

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
            _seed_body = _rewrite_playlist(
                text, session, warm_url, parsed=parsed
            ).encode("utf-8")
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
        inits, segments = _parse_playlist_assets(text, warm_url, parsed=parsed)
        targets: list[str] = list(dict.fromkeys(inits))

        if segments:
            idx = _segment_index_for_time(text, max(0.0, crop_start), parsed=parsed)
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
                    # Read-through: on a Twitch VOD the create-time
                    # `_apply_growing_vod_duration` probe already fetched this
                    # exact media playlist (and seeded the rewritten body here),
                    # so re-fetching it is the second GET of the same URL in one
                    # warm — measured +5 953 ms after the +609 ms probe.
                    entry_raw = _playlist_raw_bytes(session, entry_rung)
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


def _lowest_master_rung(text: str, resolve: Callable[[str], str]) -> str:
    """Upstream URL of the variant hls.js OPENS ON, read from a master body.

    hls.js 1.6.2 sorts its levels ascending by BANDWIDTH and starts on index 0
    (`sortLevels`, pinned by `tests/test_master_lowest_first.py`), so the first
    fragment comes from the CHEAPEST variant line whatever order the body lists
    them in. A body whose lines declare no BANDWIDTH falls back to the lowest
    RESOLUTION height, then to listing order; a line that does not resolve to a
    playlist is skipped, never warmed.

    `resolve` maps one variant URI to its upstream URL — the two masters a live
    session can serve need different answers (relative CDN path vs our own
    `/resource?id=` proxy line), which is exactly what the old
    `_pick_preview_variant(text, master_url, 0)` got wrong.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    rungs: List[Tuple[int, int, int, str]] = []  # (bandwidth, height, order, uri)
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        if i + 1 >= len(lines):
            break
        uri = lines[i + 1]
        if not uri or uri.startswith("#"):
            continue
        bw_m = _BANDWIDTH_RE.search(line)
        res_m = _RESOLUTION_RE.search(line)
        rungs.append(
            (
                int(bw_m.group(1)) if bw_m else 0,
                int(res_m.group(2)) if res_m else 0,
                len(rungs),
                uri,
            )
        )
    if not rungs:
        return ""
    if any(bw for bw, _h, _o, _u in rungs):
        rungs.sort(key=lambda r: (r[0] or float("inf"), r[2]))
    else:
        rungs.sort(key=lambda r: (r[1] or float("inf"), r[2]))
    for _bw, _height, _order, uri in rungs:
        resolved = resolve(uri)
        if resolved and _is_playlist_url(resolved):
            return resolved
    return ""


def _resolve_master_variant_uri(session: PreviewSession, uri: str) -> str:
    """Upstream URL behind one master variant line, for either master shape.

    A synthetic master's variant lines are our own `/resource?id=<sha>` proxies,
    so the upstream comes from `resource_map` (rebuilt first when a rehydrated
    session lost it). A CDN master's lines are paths relative to `master_url`.
    """
    m = _RESOURCE_ID_RE.search(uri)
    if not m:
        return urljoin(session.master_url or "", uri)
    rid = m.group(1)
    upstream = session.resource_map.get(rid)
    if not upstream and session.custom_master:
        _rebuild_synthetic_resource_map(session)
        upstream = session.resource_map.get(rid)
    return upstream or ""


def _prewarm_open_rung(session: PreviewSession, master_text: str) -> str:
    """The upstream URL of the rung the LIVE player opens on; "" when unknown.

    Read from the body the player is SERVED, not from the CDN master:

    * a session with a `custom_master` is served that synthetic body
      (`hls.proxy_master` returns it verbatim), and its variant lines name the
      LADDER's signed URLs. `master_text` is the CDN master fetched at create —
      the SAME renditions under DIFFERENT signatures, i.e. cache keys the
      player never asks for. Measured 2026-11-26 on cold live opens: the
      prewarmed playlist answered in 6.3 ms, the rung the player opened read in
      109.7 ms, and the two segment sets shared 0 of 15 ids;
    * a session without one is served `master_url` itself, so its own text is
      the right body to read.

    The variant table is the fallback for a body that does not parse.
    """
    body = session.custom_master if session.custom_master else master_text
    if body and "#EXT-X-STREAM-INF" in body:
        rung = _lowest_master_rung(
            body, lambda uri: _resolve_master_variant_uri(session, uri)
        )
        if rung:
            return rung
    return _prewarm_open_rung_url(session)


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
        _playlist_raw_bytes,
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
        # The rung the player OPENS ON, from the body it is actually SERVED
        # (`_prewarm_open_rung`): the synthetic ladder master when the session
        # has one, the CDN master otherwise. Warming the CDN master's cheapest
        # variant looked identical on paper and was a different cache key on
        # the wire — measured 2026-11-26, 0 of 15 segment ids shared with the
        # rung hls.js opened, 6.3 ms for the warmed playlist vs 109.7 ms for the
        # one the player paid.
        rung = _prewarm_open_rung(session, text) or master
        if rung == master:
            # A YouTube live entry IS its own media playlist: the master body is
            # already the rung body, and fetching it a second time here was a
            # third duplicate of the same ~9 KB playlist per create.
            media_text = text
            media = text.encode("utf-8")
        else:
            # THROUGH THE RAW-PLAYLIST CACHE, not `_http_get_bytes`. The warm that
            # hands off here (`_prewarm_session`) has just fetched this very body
            # with `_playlist_raw_bytes`, which caches it AND is single-flight
            # per upstream key; `_http_get_bytes` consults neither, so the rung
            # was fetched a second time inside the thread that must finish before
            # the click (the same duplicate the `fetch_playlist_joining_inflight`
            # docstring records: two `upstream_playlist` lines for one body,
            # 672 ms then 500 ms).
            media = _playlist_raw_bytes(session, rung)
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
            # `.encode("utf-8")`: `_rewrite_playlist` returns TEXT. The cache
            # holds BYTES and its readers `.decode()` — seeding a `str` here is
            # what raised `AttributeError: 'str' object has no attribute
            # 'decode'` on the next `_live_stale_rung` and answered the player a
            # bare 502 (see `_cache_playlist`).
            _cache_playlist(
                session,
                rung,
                _rewrite_playlist(media_text, session, rung).encode("utf-8"),
                time.time(),
            )
        except Exception:  # noqa: BLE001 - a seed that fails is just a cache miss
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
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
        stored = 0
        warm_bytes = 0
        if targets:
            # The head of `targets` is the init + the ONE fragment the player
            # blocks on. It is fetched with no competitor, because a fetch that
            # shares the link with four other multi-MB GETs is what the click
            # ends up joining (measured: 2.5 s for 3.7 MB through this path vs
            # 234 ms for the same bytes alone).
            head, rest = targets[: head_len], targets[head_len:]
            for upstream in head:
                try:
                    body = proxy_segment(session_id, upstream, allow_refresh=False)[0]
                    stored += 1
                    warm_bytes += len(body or b"")
                except Exception as exc:  # noqa: BLE001 - one bad fragment skips itself
                    logger.debug("live edge prewarm skipped %s: %s", upstream[:80], exc)
            if rest:
                with ThreadPoolExecutor(
                    max_workers=min(len(rest), PREWARM_PARALLELISM),
                    thread_name_prefix=f"live-warm-{session_id[:6]}",
                ) as pool:
                    futures = [
                        (
                            upstream,
                            pool.submit(
                                proxy_segment,
                                session_id,
                                upstream,
                                allow_refresh=False,
                            ),
                        )
                        for upstream in rest
                    ]
                    for upstream, fut in futures:
                        try:
                            body = fut.result()[0]
                            stored += 1
                            warm_bytes += len(body or b"")
                        except Exception as exc:  # noqa: BLE001
                            logger.debug(
                                "live edge prewarm skipped %s: %s", upstream[:80], exc
                            )
        # THE COST OF A LIVE OPEN, DECLARED: the body of the warmed rung playlist
        # plus every fragment stored above. `key=` is the playlist cache key the
        # player's first rung request must hit (`_cache_playlist` keys on the
        # upstream URL, so the fingerprint and the served `fp=` are comparable);
        # `rid=` is that URL's resource id, i.e. the exact `/resource?id=` the
        # synthetic master hands the player. Together they make "the warm hit
        # the rung the player opens" provable from the log instead of inferred.
        logger.info(
            "live edge prewarm session=%s rung=%s segments=%d/%d wall=%dms "
            "bytes=%d playlist_bytes=%d sync_fp=%s first_fp=%s key=%s rid=%s",
            session_id[:8],
            rung.rsplit("/", 1)[-1][:40],
            stored,
            len(targets),
            int((time.monotonic() - t0) * 1000),
            warm_bytes,
            len(media),
            # WHICH fragment was warmed is the whole question when the player
            # still pays a full CDN fetch after a "5/5 stored" warm: the
            # fingerprint of the sync-point fragment lets the serve log's
            # `fp=` be compared instead of reasoned about.
            _segment_url_fp(targets[head_len - 1]) if len(targets) >= head_len else "-",
            _segment_url_fp(targets[0]) if targets else "-",
            _playlist_url_fp(rung),
            _resource_id(session, rung),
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


def _warm_head_rung(session: PreviewSession) -> int:
    """Height of the ONE rendition a warm-head session serves, else 0.

    A warm-head session has no ladder and no upstream entry URL — the master
    route serves the warmed media playlist itself, so the single rung on disk
    IS the session's whole quality surface. Reporting it is what lets the
    client label that level instead of inferring height 0 and POSTing
    `/quality` for a tier the session can never switch to.
    """
    if session.kind != "hls" or getattr(session, "is_live", False):
        return 0
    if getattr(session, "dash_window_hls", False) or session.custom_master:
        return 0
    if session.variant_entries or session.platform not in ("Twitch", "Kick"):
        return 0
    # `hls.proxy_master` serves the warm head for EXACTLY this shape: a local
    # master URL and no variant ladder. A resolved session carries an upstream
    # master URL and keeps its own ladder.
    if "://" in (session.master_url or ""):
        return 0
    if _session_not_playable(session):
        return 0
    # `warmed_head_height` reads `_warmed_head_record`, which requires the head's
    # media playlist ON DISK — the same predicate as `warmed_media_playlist`,
    # i.e. exactly the sessions `proxy_master` serves from the head.
    from services.preview.vod_head import warmed_head_height

    return warmed_head_height(session.vod_url or "", session.platform)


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
    # A WARM HEAD IS A ONE-RUNG LADDER (see `_warm_head_rung`). Answering []
    # here made the client infer height 0 on the single served level and POST
    # `/quality`, which 400'd and killed a playing preview.
    rung = _warm_head_rung(session)
    if rung:
        return [rung]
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
    # The warmed rung: the entry is the VOD PAGE, so the regex above cannot see
    # the rendition the head on disk actually holds.
    return _warm_head_rung(session)


def set_session_prefer_height(session_id: str, prefer_height: int) -> PreviewSession:
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.prefer_height == prefer_height:
        return session
    if session.platform == "YouTube":
        # A SESSION THAT ADVERTISES ONE RUNG HAS NOTHING TO RE-SIGN. The player
        # only POSTs here because its menu believes a different tier exists; the
        # honest answer is "the preference is recorded, the ladder did not
        # change". This branch used to pay `_refresh_youtube_preview_urls`
        # (force_fresh=True, a full network re-resolve) on a warm-head session
        # whose master holds exactly one variant — and when that re-resolve
        # failed it raised out of the route as a 500, so a label update killed a
        # PLAYING preview. MEASURED 2026-11-22 14:07:53Z:
        # `POST /api/preview/session/3ce12040f6bd8b2a/quality` -> 500
        # "YouTube preview unavailable for this video". The warm head is on disk
        # and the bytes never depended on this call.
        laddered = len(set(session_variant_heights(session))) > 1
        if not laddered and getattr(session, "dash_window_hls", False):
            laddered = True
        if not laddered:
            session.prefer_height = prefer_height
            session.touch()
            return session
        session.prefer_height = prefer_height
        if getattr(session, "dash_window_hls", False):
            _refresh_youtube_window_hls_urls(session, prefer_height=prefer_height)
            _clear_youtube_mux_cache(session)
            _clear_youtube_window_hls_cache(session)
            session.resource_map = {
                k: v
                for k, v in session.resource_map.items()
                if not k.startswith(WINDOW_HLS_MARKER)
            }
            session.custom_master = _build_youtube_window_hls_master(
                session, _pick_mux_height(session, fast=True)
            )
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
        # VALIDATE BEFORE MUTATING: `prefer_height` used to be assigned before
        # this branch ran, so a failed switch left the session claiming a tier
        # it never applied and the client's retry hit the early return above
        # (200) — a 400 answered by a 200 for the same state.
        picked = _pick_variant_by_height(session.variant_entries, prefer_height)
        if not picked:
            raise ValueError("No preview variant for requested height")
        session.prefer_height = prefer_height
        session.entry_url = picked
        session.allowed_hosts.update(_hosts_for_url(picked))
        session.touch()
        return session
    if _warm_head_rung(session):
        # A WARM HEAD HAS EXACTLY ONE RUNG and the master route serves it no
        # matter what tier is asked for. Accepting the preference keeps the
        # session state honest; refusing it was a 400 the player escalated into
        # a playback error on a preview that was already playing.
        session.prefer_height = prefer_height
        session.touch()
        return session
    raise ValueError("Preview session has no quality variants")


_manager = PreviewManager()
_cleanup_stale_sessions = _manager._cleanup_stale_sessions
delete_session = _manager.delete_session
get_session = _manager.get_session
create_session = _manager.create_session
create_live_session = _manager.create_live_session
peek_session = _manager.peek_session


def rebuild_session_master(session_id: str) -> bool:
    """Re-resolve a session that cannot serve a master; True when it can now.

    The master route calls this instead of answering 404. A preview whose
    playback state went missing — a warm head evicted after the resolve, a
    registry row restored with no entry URL — is rebuilt, not reported as a
    dead session: measured 2026-11-09, a registry-restored Twitch VOD held
    `master_url=""`, `/status` said playlist_ready=true, and master.m3u8
    answered 404 the moment the head aged out. Returns False when the session
    is gone or the resolve failed, and the route then answers a retryable 503.
    """
    session = _manager.peek_session(session_id)
    if session is None:
        return False
    if not _servability_error(session):
        return True
    with session.recovery_lock:
        if not _servability_error(session):
            return True
        try:
            raw_entry, headers, platform, variant_formats, kind, yt_info = (
                resolve_stream_info(
                    session.vod_url,
                    prefer_height=session.prefer_height or 360,
                    skip_warm_head=True,
                )
            )
        except Exception as exc:  # noqa: BLE001 - the route turns this into 503
            session.recovery_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "preview master rebuild failed id=%s: %s", session_id[:8], exc
            )
            return False
        if kind != "hls":
            session.recovery_error = "no longer resolves to HLS"
            return False
        _apply_resolved_stream(
            session, raw_entry, headers, platform, variant_formats, yt_info
        )
        session.needs_recovery = False
        session.recovery_error = None
        _manager._persist_sessions()
    return not _servability_error(session)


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
# The same wait when the VOD's playback resolve is ALREADY cached: the session's
# remaining work measured 140 ms on this box, so 0.5 s covers it with room for a
# loaded CPU while still being far below the 3 s budget. Only the cached case
# pays it — an uncached click keeps the 80 ms ceiling above.
_PREVIEW_PENDING_INLINE_WARM_WAIT_SEC = 0.5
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
        # A CAP NOBODY APPLIES ON THE WAY IN IS NOT A CAP. This path used to
        # skip it because the sweep also persists JSON; `_enforce` does neither
        # (it pops rows and reaps their directories on daemon threads), and the
        # lock is already held here. Measured 2026-11-15: warming two channels
        # at 8 slots each left `sessions 27 / max_sessions 12` for up to 60 s,
        # because the sweeper runs once a minute and this loop ran 16 inserts.
        _manager._enforce_session_lru_locked()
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
    # The shell may already have served a playlist from its own prewarm before
    # the deferred resolve lands with a DIFFERENT rung (top `chunked/` vs the
    # resolver's 360p30 entry). The player holds that body's ids and asks for
    # its segments immediately; dropping them here answers the first segment
    # 404 and only the client's retry succeeds. Measured 2026-11-26 on Twitch
    # VOD 2918670556: POST `resolving=true` +93 ms, media playlist 727 B, the
    # resolve adopted a 360p30-only map (2887 ids) before the segment request,
    # and `9f07c31246a88bc0` (chunked/0.ts) was no longer registered.
    shell_resource_map = dict(getattr(shell, "resource_map", None) or {})
    shell_bodies = {
        url: (set(cur), set(prev))
        for url, (cur, prev) in getattr(shell, "resource_map_bodies", {}).items()
    }
    with _PENDING_ADOPT_LOCK:
        state = {
            k: v for k, v in vars(resolved).items() if k not in keep
        }
        vars(shell).update(state)
        kept_map = shell.resource_map
        for rid, upstream in shell_resource_map.items():
            kept_map.setdefault(rid, upstream)
        bodies = getattr(shell, "resource_map_bodies", None)
        if bodies is None:
            bodies = {}
            shell.resource_map_bodies = bodies
        for url, (cur, prev) in shell_bodies.items():
            incoming = bodies.get(url, (set(), set()))
            merged = set(incoming[0]) | cur
            bodies[url] = (merged, (set(incoming[1]) | prev) - merged)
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
        # defer_warm: this id is about to be adopted away, and
        # `_adopt_resolved_session` re-arms the SAME warm under the shell's id.
        # Warming here as well fetched every playlist of the click twice.
        resolved = _manager.create_session(
            url,
            crop_start,
            crop_end,
            prefer_height=prefer_height,
            defer_warm=True,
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
        # THE VERDICT IS PERSISTED HERE, not in the route: a deferred resolve
        # fails on this thread AFTER the POST has answered, so the route's
        # exception handlers never see it (measured 2026-11-10: three POSTs on
        # the dead VOD 2883275549 answered 200 in ~100 ms each and the row was
        # still unmarked, because the failure only ever existed on the shell).
        # One writer for every resolve, inline or deferred.
        try:
            from services import vod_availability

            if vod_availability.is_terminal_gone(exc, url):
                vod_availability.remember_gone(url, shell.resolve_error)
            elif vod_availability.is_age_gated(exc, url):
                # NOT "gone": the video is public and playable with an
                # age-verified session. Remembered so the click stops paying a
                # 15 s resolve to relearn it (measured 2026-11-14: 9Lf_n7Lc5O8
                # answered `resolving=true` for the whole ceiling, then failed
                # generically, forever).
                from services.youtube_diag import age_gate_actionable_message

                vod_availability.remember_gone(
                    url, age_gate_actionable_message(preview=True)
                )
        except Exception:  # noqa: BLE001 - never let the marker break the failure path
            logger.debug("preview: vod marker write skipped url=%s", url[:100], exc_info=True)
        return
    try:
        _adopt_resolved_session(shell, resolved)
        # A resolve that DID produce a session proves any stored gone-verdict
        # wrong or stale. Same single writer as the failure branch above; the
        # statement is a no-op when the row carries no marker (the ordinary
        # click), so it costs one UPDATE and no WAL churn.
        try:
            from services import vod_availability

            vod_availability.forget(url)
        except Exception:  # noqa: BLE001 - never let the marker break a serve
            logger.debug("preview: vod marker clear skipped url=%s", url[:100], exc_info=True)
        # The player's FIRST read of a progressive session opens the upstream
        # connection itself (measured 2026-10-31: first range 3 058 ms, next
        # 64 KB 99 ms). That cost is the connection, so it belongs in the
        # background the moment the URL exists - `_kick_upstream_connection_warm`
        # was only reached from the mux->progressive switch, never from a
        # session that resolved straight to progressive (the card's path).
        if (getattr(shell, "kind", "") or "") == "progressive":
            _kick_upstream_connection_warm(shell)
        # THE OWNER OPENED THIS ROW. Recorded here because this is the ONE
        # place every resolve lands (inline and deferred alike), and the note
        # both warms the head now and keeps it exempt from the rank prune. The
        # click path used to call `kickoff_vod_head_warm` ZERO times, so an
        # opened row with no head on disk stayed cold on every later open.
        from services.preview.warm_refresher import note_preview_resolve

        note_preview_resolve(
            url, getattr(shell, "platform", "") or ""
        )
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


def _inline_wait_for(url: str, default_sec: float) -> float:
    """How long a create may hold the response for a resolve already under way.

    A CLICK WHOSE EXPENSIVE RESOLVE IS ALREADY DONE answers in one round trip.
    Measured 2026-11-07: with the VOD's playback in the process cache the session
    resolves in 141-172 ms (in-process, `create_session_pending` returning
    ``resolving=False``), while the default 80 ms inline wait still answered
    ``resolving: true`` and sent the client into its poll path for a body that
    was 60 ms away. Only the CACHED case waits: an uncached click keeps the
    80 ms ceiling that constant was tuned to, so nothing is added to the path a
    cold resolve (700-1500 ms) is on anyway.
    """
    if default_sec != _PREVIEW_PENDING_INLINE_WAIT_SEC:
        return default_sec  # an explicit caller value always wins
    if "twitch.tv" not in (url or "").lower():
        return default_sec
    try:
        from services.twitch_gql_service import vod_playback_is_cached
    except Exception:  # noqa: BLE001 - sizing must never break a create
        return default_sec
    return (
        _PREVIEW_PENDING_INLINE_WARM_WAIT_SEC
        if vod_playback_is_cached(url)
        else default_sec
    )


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
    inline_wait_sec = _inline_wait_for(url, inline_wait_sec)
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


def _warm_snapshot_for(url: str, prefer_height: int) -> Optional[dict]:
    """The snapshot `create_warm_session` would reuse for *url*, or None.

    Disk only (a stat + one JSON read through the snapshot store, which itself
    drops an entry whose signature expired) and it never raises: this is the
    PREDICATE callers ask before paying a round trip, so a broken store must
    read as "not available", not as a 500.

    A TWITCH/KICK ROW IS ANSWERED BY ITS WARM HEAD, not by a snapshot file: the
    head stores the media playlist URL it fetched plus that playlist's text, so
    `warmed_media_playlist` is the whole question ("is there a rendition with a
    servable playlist on disk right now"). Measured 2026-11-09 (`verify-warm-
    instant --phase`, 76.6% box load): 15 of 24 arms answered `ready=true` and
    still paid `POST /api/preview/session`; the gate's own split then showed the
    server answering that POST in 29-159 ms while the BROWSER queued it for
    240-3 996 ms — a request the click does not need at all.
    """
    from services.youtube_innertube import extract_video_id

    platform = detect_platform(url)
    if platform in ("Twitch", "Kick") and not is_clip_url(url):
        from services.preview.vod_head import warmed_media_playlist

        warmed = warmed_media_playlist(url, platform)
        if not warmed:
            return None
        return {"warm_head": warmed[0], "platform": platform}
    if platform != "YouTube":
        return None
    vid = extract_video_id((url or "").strip())
    if not vid:
        return None
    snapshot = _get_session_snapshot(vid, prefer_height)
    if snapshot is None:
        closest = _get_session_snapshot_closest(vid, prefer_height)
        if closest is not None:
            snapshot = closest[1]
    return snapshot or None


def warm_session_available(url: str, prefer_height: int = 0) -> bool:
    """Could `create_warm_session` serve *url* right now, from disk, for free?

    Measured 2026-11-09 (main seat, `warm-gate-after-clicklane.log`): the client
    asked `warm/status?...&session=1` on EVERY click and the route refused
    almost every row (`snapshot_store.load()` drops entries whose signature
    expired, and a reload empties the in-process map), so a warm click paid the
    status GET (50-130 ms) AND the unchanged POST — sessions went from 48-80 ms
    to 84-320 ms. A caller that can ask this question FIRST pays one request.

    True only when a snapshot exists that the store still trusts. It does not
    build a session and touches no network. `create_warm_session` can still
    refuse a snapshot it finds unservable; that refusal drops the snapshot, so
    the next ask is false and the caller is back to one request.
    """
    try:
        return bool(_warm_snapshot_for(url, prefer_height or 360))
    except Exception:  # noqa: BLE001 - a predicate must never fail the caller
        logger.debug("warm_session_available: swallowed", exc_info=True)
        return False


def _warm_head_session(url: str, platform: str, prefer_height: int) -> PreviewSession:
    """Register a Twitch/Kick session whose bytes are already on disk.

    The same session `create_session` builds through the warm-head shortcut in
    `resolve_stream_info` — master built by the route from the head, no ladder,
    duration summed from the warmed media playlist — WITHOUT the shell, the
    worker hop, the adoption, the manager sweep and the full session-JSON
    rewrite that `create_session_pending` pays. On 2026-11-09 that POST answered
    in 29-159 ms of server time on a 76.6%-busy box, so this route is not a
    rescue from a slow create: it is the removal of a request the click never
    needed (`GET warm/status?session=1` answers it from disk in single digits).
    """
    session_id = secrets.token_hex(8)
    cache_dir = preview_root() / session_id
    cache_dir.mkdir(parents=True, exist_ok=True)
    session = PreviewSession(
        session_id=session_id,
        vod_url=url,
        # The master route builds the manifest from the warm head (this is the
        # URL `create_session` returns for the same row).
        master_url=f"/api/preview/hls/{session_id}/master.m3u8",
        # Provenance, exactly like the warm-head branch of `create_session`:
        # the head answers the media playlist, the page is never fetched for it.
        entry_url=url,
        platform=platform,
        kind="hls",
        prefer_height=prefer_height,
        cache_dir=cache_dir,
    )
    with _manager._lock:
        _manager._sessions[session_id] = session
        session.timing_created_mono = time.monotonic()
        _manager._enforce_session_lru_locked()
    # Fills `growing_vod`, the playlist TTL and the duration from the WARMED
    # media playlist (disk read). Without it the rail reports 0 s and the
    # finalizer falls back to its 7200 s placeholder.
    _apply_growing_vod_duration(session)
    return _finalize_youtube_session(session, 0.0, disk_only=True)


def create_warm_session(url: str, prefer_height: int = 0) -> PreviewSession:
    """Register a preview session for a WARM row from DISK ONLY.

    The whole session a warm click needs — master URL, kind, variant ladder,
    trim window, mux bounds, duration — is already on disk: either in the warm
    snapshot (`services.preview.snapshot_store`), because the warm built a
    complete session shell and persisted it, or in the warm HEAD (Twitch/Kick),
    because the head holds the media playlist and the first segments. This
    rebuilds the LIVE session object from that disk state: a stat plus a small
    read, NO resolve and NO network, so the click can skip
    `POST /api/preview/session` entirely.

    Measured 2026-11-09 against the running server: that POST answered a warm
    row in 48-80 ms (of which `resolve_ms` was 31 ms of cached resolve), and it
    was the second-largest removable chunk of a click whose best arms finished
    in 322-330 ms.

    YOUTUBE COMES FROM THE SNAPSHOT; TWITCH/KICK FROM THE HEAD. A head holds
    ONE rendition and no ladder, so the session it produces pins the player to
    the warmed rung with no quality menu — that is what the warm actually is,
    and the alternative (the POST) resolves the same warm head to the same
    single rung. Clips stay on the real create: a clip has no head at all.

    Raises `UnservableSession` for anything that is not a warm row — the caller
    keeps its unchanged path.
    """
    prefer_height = prefer_height or 360
    # ONE PREDICATE: `warm_session_available` asks the same question for callers
    # that must decide before paying a round trip. They may not diverge.
    snapshot = _warm_snapshot_for(url, prefer_height)
    if not snapshot:
        raise UnservableSession("no warm snapshot on disk")
    if snapshot.get("warm_head"):
        return _warm_head_session(url, snapshot["platform"], prefer_height)
    session = _manager._reuse_youtube_snapshot(
        url,
        0.0,
        0.0,
        prefer_height,
        snapshot,
        anonymous=_youtube_preview_is_anonymous(),
        prove_muxed=False,
    )
    return _finalize_youtube_session(session, 0.0, disk_only=True)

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
    _pl = _build_youtube_window_hls_master(
        _window_sess, _pick_mux_height(_window_sess, fast=True)
    )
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
        assert b"#EXT-X-MAP:URI=\"" in _mp_body
        assert _mp_body.splitlines()[1].startswith(b"#EXT-X-VERSION:7")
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
