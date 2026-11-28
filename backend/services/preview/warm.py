from __future__ import annotations
import hashlib
import json
import logging
import math
import os
import random
import re
import socket
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

if TYPE_CHECKING:  # annotation-only; session imports warm, so never at runtime
    from services.preview.session import PreviewSession
from urllib.parse import urljoin, urlparse
logger = logging.getLogger(__name__)

from services.ytdlp_service import (
    MIN_VALID_OUTPUT_BYTES,
    _build_ydl_opts,
    _extract_hls_info,
    _find_hls_format,
    build_url,
    detect_platform,
    is_clip_url,
)
from services.ytdlp_hls import _youtube_soft_neg_error

from services.preview._state import (
    _ACTIVE_YOUTUBE_PREVIEW_KEY,
    _ACTIVE_YOUTUBE_PREVIEW_LOCK,
    _CHANNEL_WARM_SLOTS,
    _CHANNEL_WARM_SLOTS_LOCK,
    _CHANNEL_WARM_SLOTS_MAX,
    _full_warm_queued,
    _MAX_WARM_FAILURES,
    _PREFLIGHT_MUX_INFLIGHT,
    _PREFLIGHT_MUX_ABANDONED,
    _PREFLIGHT_MUX_STARTED,
    _PREFLIGHT_MUX_LOCK,
    _PRINTED_COOLDOWN,
    preview_root,
    _RESOLVED_STREAM_CACHE,
    _RESOLVED_STREAM_LOCK,
    _RESOLVED_STREAM_MAX,
    _RESOLVED_STREAM_TTL_SEC,
    _SESSION_SNAPSHOT,
    _SESSION_SNAPSHOT_LOCK,
    _SESSION_SNAPSHOT_MAX,
    _SESSION_SNAPSHOT_TTL_SEC,
    _WARM_COOLDOWN_SEC,
    _WARM_DEAD_VIDS,
    _WARM_DEAD_VIDS_LOCK,
    _WARM_DEAD_VID_TTL_SEC,
    _YOUTUBE_WARM_CACHE,
    _YOUTUBE_WARM_CACHE_LOCK,
    _YOUTUBE_WARM_CACHE_MAX,
    _YOUTUBE_WARM_CONSECUTIVE_FAILURES,
    _YOUTUBE_WARM_COOLDOWN_UNTIL,
    _YOUTUBE_WARM_INFLIGHT,
    _YOUTUBE_WARM_LOCK,
    _YOUTUBE_WARM_RATE_LIMIT_LOCK,
)


def _warm_rate_limit_check() -> bool:
    """Return True if YouTube warm requests should be skipped (in cooldown)."""
    return time.monotonic() < _YOUTUBE_WARM_COOLDOWN_UNTIL


# Track whether POT warm completed (resets circuit breaker)
_pot_ready: bool = False
# Once-per-process POT readiness wait for the first cold preview click.
_pot_wait_attempted: bool = False


def _await_pot_readiness_once(timeout_sec: float = 2.0) -> None:
    """Cold-start: wait briefly (once per process) for the bgutil POT server.

    The POT server warms async at startup; the first preview click often
    lands before it is ready, so WEB_SAFARI/WEB probes fail with
    gated-looking responses. A short one-time wait gives the first click
    POT-backed WEB probes; later clicks never pay it.
    2s cap — a slow node cold start just falls through to the
    mobile-client ladder (which needs no POT), so the wait never blocks a
    preview past its SLA.
    """
    global _pot_wait_attempted
    if _pot_wait_attempted:
        return
    try:
        from services.youtube_auth import pot_minting_enabled

        if not pot_minting_enabled():
            # No POT in this configuration: nothing will ever become ready, so
            # the once-per-process latch is correct here.
            _pot_wait_attempted = True
            return
        from services.youtube_pot_service import pot_service_is_ready, pot_service_ping

        if pot_service_is_ready() or pot_service_ping():
            _pot_wait_attempted = True
            return
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            time.sleep(0.1)
            if pot_service_ping():
                _pot_wait_attempted = True
                return
        # NOT READY INSIDE THE BUDGET: DO NOT LATCH. The old code set
        # `_pot_wait_attempted` BEFORE waiting, so the readiest moment of the
        # process lifetime - the very first warm, fired by the startup wave -
        # spent its 2 s, found the node POT server still cold, and latched
        # "already tried". Every warm after that ran WITHOUT a PO token.
        # MEASURED 2026-11-22 on this box, five consecutive reloads: the light
        # batch path reached `extract` while the log still said
        # `POT warm complete ready=False`, InnerTube answered LOGIN_REQUIRED,
        # and `bot-gate cooldown until +1800s` armed within ~150 ms of the
        # first extract - every reload. `extract ok video=` was 0 for the whole
        # window afterwards. Leaving the flag clear makes the NEXT warm wait
        # again, so a slow node cold start costs one warm instead of the
        # process's entire 30 min window.
    except Exception:
        logger.debug("warm: swallowed in a best-effort path", exc_info=True)


def _maybe_reset_circuit_breaker() -> None:
    """Once POT is ready, clear the circuit breaker so warm tries again."""
    from services.youtube_auth import pot_minting_enabled as _pot_minting_enabled

    global _YOUTUBE_WARM_CONSECUTIVE_FAILURES, _YOUTUBE_WARM_COOLDOWN_UNTIL, _PRINTED_COOLDOWN, _pot_ready
    if _pot_ready or not _pot_minting_enabled():
        return
    try:
        from services.youtube_pot_service import pot_service_ping
        if pot_service_ping():
            _pot_ready = True
            with _YOUTUBE_WARM_RATE_LIMIT_LOCK:
                if _YOUTUBE_WARM_COOLDOWN_UNTIL > 0:
                    _YOUTUBE_WARM_COOLDOWN_UNTIL = 0.0
                    _YOUTUBE_WARM_CONSECUTIVE_FAILURES = 0
                    logger.info("YouTube warm circuit breaker reset -- POT ready")
    except Exception:
        logger.debug("warm: swallowed in a best-effort path", exc_info=True)


def _record_warm_failure() -> None:
    """Record a consecutive warm failure. If threshold reached, start cooldown.

    Failures before POT ready are NOT counted — startup wave fires before POT
    warm completes, and bot-gate errors during that window are expected.
    Circuit breaker resets once POT becomes ready.
    """
    global _YOUTUBE_WARM_CONSECUTIVE_FAILURES, _YOUTUBE_WARM_COOLDOWN_UNTIL, _PRINTED_COOLDOWN
    from services.youtube_auth import pot_minting_enabled as _pot_minting_enabled

    _maybe_reset_circuit_breaker()
    if _YOUTUBE_WARM_COOLDOWN_UNTIL > 0:
        return  # already in cooldown — don't accumulate
    if _YOUTUBE_WARM_CONSECUTIVE_FAILURES == 0 and not _pot_ready and _pot_minting_enabled():
        return  # POT not ready yet — don't count startup failures
    with _YOUTUBE_WARM_RATE_LIMIT_LOCK:
        _YOUTUBE_WARM_CONSECUTIVE_FAILURES += 1
        if _YOUTUBE_WARM_CONSECUTIVE_FAILURES >= _MAX_WARM_FAILURES:
            _YOUTUBE_WARM_COOLDOWN_UNTIL = time.monotonic() + _WARM_COOLDOWN_SEC
            if not _PRINTED_COOLDOWN:
                logger.warning(
                    "YouTube warm rate-limit circuit breaker activated: %d consecutive failures, "
                    "pausing warm for %ds",
                    _MAX_WARM_FAILURES, _WARM_COOLDOWN_SEC)
                _PRINTED_COOLDOWN = True
            _YOUTUBE_WARM_CONSECUTIVE_FAILURES = 0
_PREFLIGHT_MUX_LOCK = threading.Lock()
def _preflight_mux_dir(video_id: str, prefer_height: int) -> Path:
    return preview_root() / "preflight" / f"{video_id}_{prefer_height}"
def _preflight_seg0_ready(out_dir: Path) -> bool:
    """seg_000 exists — .m4s when USE_FMP4 (default), else .ts."""
    from services.preview.window_hls import USE_FMP4

    exts = ("m4s", "ts") if USE_FMP4 else ("ts", "m4s")
    return any(
        (out_dir / f"seg_000.{ext}").is_file()
        and (out_dir / f"seg_000.{ext}").stat().st_size >= MIN_VALID_OUTPUT_BYTES
        for ext in exts
    )
def _try_adopt_preflight_mux(session: PreviewSession) -> bool:
    """Reuse paste-warm mux when crop starts at 0 and tier matches."""
    from services.preview.window_hls import _window_hls_dir, _window_hls_seg0_ready
    from services.youtube_innertube import extract_video_id

    if float(getattr(session, "window_hls_mux_start", 0.0)) > 0.01:
        return False
    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return False
    height = int(session.prefer_height or 360)
    src = _preflight_mux_dir(vid, height)
    if not _preflight_seg0_ready(src):
        # JOIN the paste-warm's mux instead of paying a second one. The card is
        # pasted and clicked inside a second, so the warm's preflight mux is
        # still RUNNING when the click lands - and the click used to start its
        # own, doubling the work and the wait. Bounded so a slow mux cannot hold
        # the click past its budget; on timeout the normal path proceeds.
        # 2.0 s: the paste warm starts the preflight mux ~1 s before the click,
        # so a healthy mux lands inside this window and the click copies its
        # output instead of remuxing. Past it the click muxes itself - waiting
        # longer than the budget it is trying to protect is not a trade.
        _PREFLIGHT_JOIN_WAIT = 2.0
        # JOIN ONLY WHAT IS ALREADY RUNNING. The preflight is registered at
        # enqueue time and runs on a 2-worker pool shared with the resolve wave,
        # so "in flight" can mean "six rows ahead of me in the queue". Waiting
        # that out costs the click the whole queue and then the mux anyway
        # (measured 2026-11-09: 4013 ms on the 8th warm row). If the worker has
        # not been picked up within this short probe, mux ourselves — the
        # preflight will find seg0 ready and return.
        _PREFLIGHT_JOIN_PROBE = 0.15
        with _PREFLIGHT_MUX_LOCK:
            pending = _PREFLIGHT_MUX_INFLIGHT.get(f"{vid}:{height}")
            started_ev = _PREFLIGHT_MUX_STARTED.get(f"{vid}:{height}")
        # No `started` event at all means no worker has picked the preflight up:
        # the registry entry was made at enqueue time and the job is still in the
        # pool's queue. Treat "missing" exactly like "not set" — joining then is
        # joining the queue, which is the whole defect.
        if pending is not None and (
            started_ev is None or not started_ev.wait(timeout=_PREFLIGHT_JOIN_PROBE)
        ):
            logger.info(
                "preflight mux not started vid=%s h=%d after %.2fs — muxing on the interactive lane",
                vid[:11], height, _PREFLIGHT_JOIN_PROBE,
            )
            # ... and tell the queued job not to run: this click is doing its mux,
            # and a second ffmpeg for the same row would add the very load the
            # short probe was meant to avoid.
            with _PREFLIGHT_MUX_LOCK:
                _PREFLIGHT_MUX_ABANDONED.add(f"{vid}:{height}")
            pending = None
        if pending is not None:
            joined = pending.wait(timeout=_PREFLIGHT_JOIN_WAIT)
            logger.info(
                "preflight mux join vid=%s h=%d completed=%s ready=%s",
                vid[:11], height, joined, _preflight_seg0_ready(src),
            )
        if not _preflight_seg0_ready(src):
            return False
    dst = _window_hls_dir(session)
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("seg_000.m4s", "seg_000.ts", "init.mp4", "window.m3u8", "_v.mp4", "_a.m4a"):
        src_file = src / name
        if src_file.is_file():
            shutil.copy2(src_file, dst / name)
    for seg in sorted(
        [*src.glob("seg_[0-9][0-9][0-9].m4s"), *src.glob("seg_[0-9][0-9][0-9].ts")]
    ):
        if seg.name in ("seg_000.m4s", "seg_000.ts"):
            continue
        shutil.copy2(seg, dst / seg.name)
    adopted = _window_hls_seg0_ready(session)
    logger.info("preflight mux adopted vid=%s h=%d ok=%s", vid[:11], height, adopted)
    return adopted
def kickoff_youtube_preflight_mux(
    url: str,
    prefer_height: int = 360,
) -> None:
    """Background mux of the initial window chunk — adopted on create_session."""
    from services.preview.window_hls import _window_hls_dir, _window_hls_seg0_ready
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id((url or "").strip())
    if not vid:
        return
    key = f"{vid}:{prefer_height}"
    with _PREFLIGHT_MUX_LOCK:
        if key in _PREFLIGHT_MUX_INFLIGHT:
            return
        out_dir = _preflight_mux_dir(vid, prefer_height)
        if _preflight_seg0_ready(out_dir):
            return
        done = threading.Event()
        _PREFLIGHT_MUX_INFLIGHT[key] = done
        _PREFLIGHT_MUX_STARTED[key] = threading.Event()

    def _run() -> None:
        from services.preview.session import MuxJob
        from deps import WARM_WORK_SEMAPHORE
        with _PREFLIGHT_MUX_LOCK:
            if key in _PREFLIGHT_MUX_ABANDONED:
                # An interactive click already took this row's mux.
                _PREFLIGHT_MUX_ABANDONED.discard(key)
                _PREFLIGHT_MUX_INFLIGHT.pop(key, None)
                _PREFLIGHT_MUX_STARTED.pop(key, None)
                done.set()
                return
        try:
            # PUBLISH "I have the worker" before the first byte of work: a click
            # that joins a preflight which has not started is waiting behind the
            # queue, not behind the mux.
            with _PREFLIGHT_MUX_LOCK:
                started = _PREFLIGHT_MUX_STARTED.get(key)
            if started is not None:
                started.set()
            with WARM_WORK_SEMAPHORE:
                _youtube_preflight_mux(url, prefer_height=prefer_height)
        finally:
            with _PREFLIGHT_MUX_LOCK:
                _PREFLIGHT_MUX_INFLIGHT.pop(key, None)
                _PREFLIGHT_MUX_STARTED.pop(key, None)
                _PREFLIGHT_MUX_ABANDONED.discard(key)
            done.set()

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)
# WHAT THIS ANSWERED — the vocabulary `kickoff_youtube_batch_warm` returns.
#
# Every one of these was a silent `return` before, and the caller that matters
# (the warm refresher's YouTube leg) has no other way to tell "the executor has
# it" from "nothing will ever happen": measured 2026-11-10, a pass reported
# `queued=6` and its log carries warm attempts for two of those six rows. The
# leg counts these answers now (services/preview/warm_refresher.py::
# YOUTUBE_QUEUE_OUTCOME_COUNTER), so a row that is dead, paused, rate-limited,
# already in flight, or running on the fast-only lane is reported as itself
# instead of as work in progress.
YOUTUBE_QUEUE_OUTCOME_COUNTER = {
    "queued": "queued",
    "dead": "dead",
    "paused": "skipped_paused",
    "rate_limited": "skipped_rate_limited",
    "inflight": "skipped_inflight",
    "fast_only": "skipped_fast_only",
    "no_key": "failed",
}


def kickoff_youtube_batch_warm(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 360,
    channel_key: str = "",
    source: str = "auto",
) -> str:
    """Lightweight warm for batch (startup) use — returns one of
    `YOUTUBE_QUEUE_OUTCOME_COUNTER`'s keys, so the caller can say WHY.

    - Deduped via the same _YOUTUBE_WARM_INFLIGHT set as kickoff_youtube_warm.
    - Skips the "active preview" bail so the user's first click doesn't
      cancel preloading.
    - Populates only the resolve cache (no preflight mux) so concurrent
      batch warm jobs don't fight over _PREFLIGHT_MUX_INFLIGHT.

    The refusal checks that used to live only inside `_run` are taken HERE too
    (`dead`, `paused`, `rate_limited`), because a caller that is told "queued"
    for a job whose first byte of work is `return` cannot report a truthful
    count. `_run` keeps them: the executor queue can be minutes deep, so the
    state at submit is not the state at run — and when a run is dropped there
    it now says so at INFO instead of vanishing at DEBUG.
    """
    from services.preview.session import create_session
    from services.ytdlp_hls import preview_fast_only_mode

    if preview_fast_only_mode():
        return "fast_only"
    key = _youtube_warm_inflight_key(url)
    if not key:
        return "no_key"
    if _warm_vid_dead(key):
        return "dead"
    if time.monotonic() < _warm_bot_gate_pause_until:
        return "paused"
    if _warm_rate_limit_check():
        return "rate_limited"
    # THE BUDGET IS THE INTAKE. `_warm_rate_limit_check` above is a 3-failure
    # circuit breaker - it only fires AFTER YouTube has already answered with
    # the bot gate. The learned ceiling (`services.rate_budget`, cold start
    # 20 rpm for YouTube) is the instrument that exists to be asked BEFORE, and
    # this path never asked it. MEASURED 2026-11-22: the client's own warm plan
    # is 59 channels x up to 3 platforms x 8 rows - ~1 400 URLs, pumped 8 per
    # POST with a 60-400 ms gap. Every one of them reached `extract`, the
    # governor logged `youtube limit event #1 ... ceiling held at 18.9 rpm
    # (trip 27.0 rpm)`, and `LOGIN_REQUIRED` armed the 30 min gate - so clicks
    # in that window answered `preview resolve skipped: YouTube gate armed`
    # and every YouTube preview in the sweep went cold (0 `session snapshot
    # ready` between 14:15 and 14:25 against 274 before it).
    #
    # AUTO-only, like every other scheduler leg: a hover/`wave` warm is a
    # gesture the person made, and it must still work when the sweep has spent
    # the background share. `auto_exhausted` reports exactly that pool.
    from services.rate_budget import auto_exhausted

    if (source or "auto") == "auto" and auto_exhausted("youtube"):
        return "rate_limited"
    # Register in-flight at ENQUEUE time (not run start) so create_session's
    # 1.5s + 3.0s wait can join a queued-but-not-running warm (startup storm
    # warms land within the wait window). Mirror kickoff_youtube_warm.
    with _YOUTUBE_WARM_LOCK:
        if key in _YOUTUBE_WARM_INFLIGHT:
            return "inflight"
        done = threading.Event()
        _YOUTUBE_WARM_INFLIGHT[key] = done

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE
        try:
            if _warm_vid_dead(key):
                logger.info("YouTube warm run dropped %s: dead mark armed", key[:11])
                return
            if time.monotonic() < _warm_bot_gate_pause_until:
                logger.info(
                    "YouTube warm run dropped %s: bot-gate pause %.0fs left",
                    key[:11], _warm_bot_gate_pause_until - time.monotonic(),
                )
                return
            # Rate-limit circuit breaker: skip if YouTube is rate-limiting us
            if _warm_rate_limit_check():
                logger.info(
                    "YouTube warm run dropped %s: rate-limit cooldown", key[:11]
                )
                return
            # warm_youtube_resolve_only itself builds + stashes the
            # session snapshot. Calling it twice would re-extract + re-build.
            with WARM_WORK_SEMAPHORE:
                warm_youtube_resolve_only(
                    url, prefer_height=prefer_height,
                    channel_key=channel_key,
                )
            with _YOUTUBE_WARM_RATE_LIMIT_LOCK:
                _YOUTUBE_WARM_CONSECUTIVE_FAILURES = 0
                _PRINTED_COOLDOWN = False
        except Exception as exc:
            # Not DEBUG: a row whose whole chain failed is the reason a click
            # stays cold, and "Warm failed" at DEBUG is a silence (report.md
            # #12's class). The vid is enough to find the row, the message is
            # what the resolve raised.
            logger.info("YouTube warm failed for %s: %s", key[:11], exc)
            _record_warm_failure()
            raise
        finally:
            with _YOUTUBE_WARM_LOCK:
                ev = _YOUTUBE_WARM_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()

    from deps import WARM_EXECUTOR

    WARM_EXECUTOR.submit(_run)
    return "queued"
def _youtube_preflight_mux(
    url: str,
    prefer_height: int = 360,
) -> bool:
    """Mux [0, INITIAL_CHUNK) to preflight cache — no session required."""
    # preflight/hover warm mux runs WITHOUT a per-session download
    # context, so its ffmpeg children land in the process-global set and are
    # only killed at shutdown or on natural exit (never on session cleanup).
    # These warm jobs are keyed by video_id, not session_id — migrate to
    # set_download_context(video_id) only if preflight pids ever need scoped
    # cancellation.
    from services.youtube_innertube import extract_video_id
    from services.ytdlp_hls import _mux_dash_window_to_hls
    from services.preview.session import _youtube_needs_dash_window_hls, _pick_variant_by_height, _merge_youtube_session_cookies
    from services.preview.window_hls import WINDOW_HLS_INITIAL_CHUNK_SEC

    vid = extract_video_id((url or "").strip())
    if not vid:
        return False
    out_dir = _preflight_mux_dir(vid, prefer_height)
    if _preflight_seg0_ready(out_dir):
        return True
    # This import used to live INSIDE the branch above, which returns before it
    # could matter, so the two calls below raised NameError, the except swallowed
    # it as "preflight mux resolve skipped" and the preflight warm never ran at
    # all. Keep these imports on the path that uses them.
    from services.preview.session import (
        _resolve_youtube_preview_audio,
        resolve_stream_info,
    )
    try:
        _raw, headers, platform, variant_formats, _kind, yt_info = resolve_stream_info(
            url,
            prefer_height=prefer_height,
            priority="background",
        )
    except Exception as exc:
        logger.debug("preflight mux resolve skipped %s: %s", vid, exc)
        return False
    if platform != "YouTube" or not _youtube_needs_dash_window_hls(
        variant_formats, yt_info
    ):
        return False
    _resolve_youtube_preview_audio(yt_info)
    audio_fmt = yt_info.get("_preview_audio_format") if yt_info else None
    audio_url = (audio_fmt or {}).get("url") or ""
    video_url = (
        _pick_variant_by_height(
            [(int(f.get("height") or 0), f.get("url") or "") for f in variant_formats],
            prefer_height=prefer_height,
        )
        or ""
    )
    if not video_url or not audio_url:
        return False
    video_fmt = next((f for f in variant_formats if f.get("url") == video_url), None)
    mux_hdrs = _merge_youtube_session_cookies(headers, url)
    end = WINDOW_HLS_INITIAL_CHUNK_SEC
    vod_dur = float((yt_info or {}).get("duration") or 0)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        _mux_dash_window_to_hls(
            video_url,
            audio_url,
            str(out_dir),
            start_sec=0.0,
            end_sec=end,
            headers=mux_hdrs,
            video_fmt=video_fmt,
            audio_fmt=audio_fmt if isinstance(audio_fmt, dict) else None,
            vod_duration=vod_dur,
        )
    except Exception as exc:
        logger.debug("preflight mux failed %s: %s", vid, exc)
        return False
    return _preflight_seg0_ready(out_dir)
def _put_resolved_stream_cache(key: str, value: Tuple) -> None:
    with _RESOLVED_STREAM_LOCK:
        if len(_RESOLVED_STREAM_CACHE) >= _RESOLVED_STREAM_MAX:
            oldest = min(_RESOLVED_STREAM_CACHE.items(), key=lambda item: item[1][0])
            _RESOLVED_STREAM_CACHE.pop(oldest[0], None)
        _RESOLVED_STREAM_CACHE[key] = (time.time(), value)
def _build_youtube_session_snapshot(
    url: str,
    crop_start: float,
    crop_end: float,
    prefer_height: int,
    resolve_result: Tuple,
) -> Optional[Tuple[str, int, dict]]:
    """prebuild a session snapshot during the warm.

    Runs the same YouTube session-construction work that ``create_session``
    performs after ``resolve_stream_info``, but writes the result into a
    plain dict instead of a live ``PreviewSession``. Returns ``(vid, height,
    snapshot)`` so the caller can stash it in ``_SESSION_SNAPSHOT``.

    Returns ``None`` when the resolve result is unusable (e.g. Twitch clip
    that took a different code path — caller's job to detect via platform).
    """
    from services.preview.session import _merge_youtube_session_cookies
    from services.preview.window_hls import WINDOW_HLS_INITIAL_CHUNK_SEC
    from services.preview.session import _apply_youtube_custom_master, _build_synthetic_master_playlist, _clamp_session_crop_to_vod_duration, _hosts_for_url, _pick_variant_by_height, create_session
    from services.preview.session import _resolve_preview_entry, _stash_youtube_preview_formats
    from services.preview.window_hls import _init_window_hls_mux_bounds
    from services.preview.session import _youtube_needs_dash_window_hls
    from services.preview.session import _resolve_youtube_preview_audio
    raw_entry, headers, platform, variant_formats, kind, yt_info = resolve_result
    if platform != "YouTube":
        return None
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(url or "")
    if not vid:
        return None

    session_id = secrets.token_hex(8)
    cache_dir = preview_root() / session_id
    cache_dir.mkdir(parents=True, exist_ok=True)

    preview_audio_url: Optional[str] = None
    variant_muxed: Dict[int, bool] = {}
    if yt_info:
        preview_audio_url = _resolve_youtube_preview_audio(yt_info)
    for fmt in variant_formats or []:
        h = int(fmt.get("height") or 0)
        if h > 0:
            variant_muxed[h] = fmt.get("acodec") not in ("none", None)

    proxy_master_url: Optional[str] = None
    if kind == "progressive":
        proxy_master_url = f"/api/preview/hls/{session_id}/master.m3u8"

    from services.preview.session import PreviewSession

    # Build a temporary PreviewSession so the existing helpers (which mutate
    # ``session.*``) can run unchanged. We pull the populated fields back out
    # into a dict at the end.
    tmp = PreviewSession(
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
    )
    _clamp_session_crop_to_vod_duration(tmp, yt_info)
    if preview_audio_url:
        tmp.allowed_hosts.update(_hosts_for_url(preview_audio_url))

    if variant_formats:
        tmp.variant_entries = [
            (int(fmt.get("height") or 0), fmt.get("url") or "")
            for fmt in variant_formats
            if int(fmt.get("height") or 0) > 0 and fmt.get("url")
        ]
        if kind == "hls":
            if platform == "YouTube":
                _apply_youtube_custom_master(tmp, variant_formats, yt_info)
            elif len(tmp.variant_entries) >= 2:
                tmp.custom_master = _build_synthetic_master_playlist(
                    tmp, variant_formats
                )
            for _height, upstream in tmp.variant_entries:
                tmp.allowed_hosts.update(_hosts_for_url(upstream))
    if kind == "progressive":
        tmp.allowed_hosts.update(_hosts_for_url(tmp.entry_url))
    elif tmp.custom_master:
        if tmp.variant_entries:
            tmp.entry_url = (
                _pick_variant_by_height(tmp.variant_entries, prefer_height)
                or tmp.variant_entries[0][1]
            )
        tmp.allowed_hosts.update(_hosts_for_url(tmp.entry_url))
    else:
        tmp.entry_url = _resolve_preview_entry(tmp, raw_entry, prefer_height)
        tmp.allowed_hosts.update(_hosts_for_url(tmp.entry_url))

    if variant_formats:
        _stash_youtube_preview_formats(
            tmp, variant_formats, yt_info, prefer_height, tmp.entry_url
        )
    if getattr(tmp, "dash_window_hls", False):
        _init_window_hls_mux_bounds(tmp)

    snapshot = {
        "session_id": session_id,
        "cache_dir": str(cache_dir),
        "master_url": tmp.master_url,
        "entry_url": tmp.entry_url,
        "platform": platform,
        "http_headers": dict(tmp.http_headers),
        "allowed_hosts": set(tmp.allowed_hosts),
        "kind": kind,
        "preview_audio_url": tmp.preview_audio_url,
        "variant_muxed": dict(tmp.variant_muxed),
        "variant_entries": list(tmp.variant_entries),
        "custom_master": tmp.custom_master,
        "dash_window_hls": getattr(tmp, "dash_window_hls", False),
        "preview_audio_fmt": tmp.preview_audio_fmt,
        "preview_video_fmt": getattr(tmp, "preview_video_fmt", None),
        "explore_yt_info": yt_info,
        "vod_duration": float(tmp.vod_duration or 0.0),
        "cached_progressive_path": tmp.cached_progressive_path,
        "mux_status": "pending",
    }
    return vid, int(prefer_height or 0), snapshot
def _get_resolved_stream_cached(key: str) -> Optional[Tuple]:
    now = time.time()
    with _RESOLVED_STREAM_LOCK:
        hit = _RESOLVED_STREAM_CACHE.get(key)
        if hit and (now - hit[0]) < _RESOLVED_STREAM_TTL_SEC:
            return hit[1]
        if hit:
            _RESOLVED_STREAM_CACHE.pop(key, None)
    return None
def _get_resolved_stream_cached_any_height(
    prefix: str, prefer_height: int
) -> Optional[Tuple]:
    """Reuse a cached resolve stored under a DIFFERENT height.

    ``get_vod_playback_sync`` returns the MASTER playlist plus the full variant
    list, so ``prefer_height`` only chooses the STARTING tier - the entry is the
    same stream for every height. Keying it per height made a quality change (or
    a click whose preference differs from the last one) pay a full re-resolve:
    measured 2026-10-11 on Twitch VOD 2535610650, 192 ms on the cached height vs
    4,667 ms at another height 15 s later.

    Ties prefer the lower stored height, then the higher one. Expired entries are
    dropped here as well as in the exact lookup.
    """
    want = int(prefer_height or 0)
    now = time.time()
    best: Optional[Tuple[Tuple[int, int, int], Tuple]] = None
    with _RESOLVED_STREAM_LOCK:
        for key, hit in list(_RESOLVED_STREAM_CACHE.items()):
            if not key.startswith(prefix):
                continue
            if not hit or (now - hit[0]) >= _RESOLVED_STREAM_TTL_SEC:
                _RESOLVED_STREAM_CACHE.pop(key, None)
                continue
            try:
                stored = int(str(key[len(prefix):]).split(":", 1)[0])
            except ValueError:
                continue
            # Second key IS the tie-break: see snapshot_store.load_closest.
            score = (abs(stored - want), 0 if stored <= want else 1)
            if best is None or score < best[0]:
                best = (score, hit[1])
    return best[1] if best else None

def _put_resolved_stream_cache(key: str, value: Tuple) -> None:
    with _RESOLVED_STREAM_LOCK:
        if len(_RESOLVED_STREAM_CACHE) >= _RESOLVED_STREAM_MAX:
            oldest = min(_RESOLVED_STREAM_CACHE.items(), key=lambda item: item[1][0])
            _RESOLVED_STREAM_CACHE.pop(oldest[0], None)
        _RESOLVED_STREAM_CACHE[key] = (time.time(), value)
def _get_session_snapshot(
    vid: str, height: int
) -> Optional[dict]:
    """Return prebuilt session fields for (vid, height) or None on miss/expire.

    Two tiers: RAM first, then the disk store written by the warm. The disk
    tier is what makes a click instant in a FRESH process — the warm shell used
    to die with the process while its muxed head chunk stayed on disk, so the
    first click of every restart paid the full resolve (1,639-2,402 ms measured
    2026-10-20 through browser + Vite proxy).
    """
    if not vid:
        return None
    key = (vid, int(height or 0))
    now = time.time()
    with _SESSION_SNAPSHOT_LOCK:
        hit = _SESSION_SNAPSHOT.get(key)
        if hit and (now - hit[0]) < _SESSION_SNAPSHOT_TTL_SEC:
            from services.preview import snapshot_store

            if not snapshot_store.signature_expired(hit[1]):
                return hit[1]
            # The fresh-by-TTL shell whose googlevideo signature is already
            # dead: reusing it costs a 403 cascade (measured 4 278 ms to
            # canplay on the URL card, 2026-10-31). Drop it and resolve - and
            # DROP it, not just hide it: `hit = None` alone disables the `pop`
            # below, leaving the dead shell to hold its LRU slot and to be
            # re-checked on every click at this height.
            _SESSION_SNAPSHOT.pop(key, None)
            hit = None
        if hit:
            _SESSION_SNAPSHOT.pop(key, None)
    from services.preview import snapshot_store

    snapshot = snapshot_store.load(vid, height, _SESSION_SNAPSHOT_TTL_SEC)
    if snapshot is not None and snapshot_store.signature_expired(snapshot):
        snapshot = None
    if snapshot is not None:
        _put_session_snapshot(vid, height, snapshot)  # promote into RAM
    return snapshot
def _get_session_snapshot_closest(vid: str, height: int) -> Optional[Tuple[int, dict]]:
    """Return ``(stored_height, snapshot)`` for *vid* at the closest live height.

    A click does not have to match the warm height: the snapshot carries the whole
    variant ladder and ``prefer_height`` only picks the STARTING tier, so a warm at
    360 must serve a click at 720 instead of paying a fresh cold resolve. Measured
    2026-10-11 on SrDoglol: 11 ms reuse at the matching height vs 6,342 ms on a
    mismatch for the same already-warmed video (the client warm uses
    ``PREVIEW_FAST_START_HEIGHT`` = 360 while the click sends its own preference, so
    the mismatch was the normal case, not the exception).

    Ties prefer the lower height (never upscale the first frame), then the higher
    one. Expired entries are dropped here as well as in the exact lookup.
    """
    if not vid:
        return None
    want = int(height or 0)
    now = time.time()
    best: Optional[Tuple[Tuple[int, int, int], int, dict]] = None
    with _SESSION_SNAPSHOT_LOCK:
        for key in list(_SESSION_SNAPSHOT.keys()):
            if key[0] != vid:
                continue
            ts, snap = _SESSION_SNAPSHOT[key]
            if (now - ts) >= _SESSION_SNAPSHOT_TTL_SEC:
                _SESSION_SNAPSHOT.pop(key, None)
                continue
            from services.preview import snapshot_store

            if snapshot_store.signature_expired(snap):
                _SESSION_SNAPSHOT.pop(key, None)
                continue
            stored = int(key[1] or 0)
            # Second key IS the tie-break: see snapshot_store.load_closest.
            score = (abs(stored - want), 0 if stored <= want else 1)
            if best is None or score < best[0]:
                best = (score, stored, snap)
    if best is None:
        from services.preview import snapshot_store

        # The disk tier prunes what it cannot serve (`snapshot_store.load_closest`
        # drops TTL-expired files and signature-dead shells while it scores), so a
        # live 360 shell is still found when the closer 720 one has died. The
        # post-filter this replaced answered None for the WHOLE lookup as soon as
        # the single closest pick was dead, which threw away the instant session.
        return snapshot_store.load_closest(vid, want, _SESSION_SNAPSHOT_TTL_SEC)
    return best[1], best[2]


def _put_session_snapshot(vid: str, height: int, snapshot: dict) -> None:
    """Stash session fields for click-time reuse."""
    if not vid:
        return
    key = (vid, int(height or 0))
    with _SESSION_SNAPSHOT_LOCK:
        if len(_SESSION_SNAPSHOT) >= _SESSION_SNAPSHOT_MAX:
            oldest = min(_SESSION_SNAPSHOT.items(), key=lambda item: item[1][0])
            _SESSION_SNAPSHOT.pop(oldest[0], None)
        _SESSION_SNAPSHOT[key] = (time.time(), snapshot)
    # Disk tier: survives a restart. Only the newest few per channel are kept
    # there — archive_retention.prune() enforces that window, so this write
    # stays bounded instead of growing with every video ever previewed.
    from services.preview import snapshot_store

    snapshot_store.save(vid, height, snapshot)
def invalidate_session_snapshot(vid: str, height: Optional[int] = None) -> None:
    """Drop snapshot(s) for *vid* — used when refresh forces a fresh resolve."""
    with _SESSION_SNAPSHOT_LOCK:
        if height is None:
            for k in list(_SESSION_SNAPSHOT.keys()):
                if k[0] == vid:
                    _SESSION_SNAPSHOT.pop(k, None)
        else:
            _SESSION_SNAPSHOT.pop((vid, int(height)), None)
def invalidate_resolved_stream_cache(
    url: str,
    prefer_height: int = 360,
) -> None:
    """Drop cached resolve for *url* — refresh must not recycle expired googlevideo URLs."""
    from services.youtube_innertube import extract_video_id

    raw = (url or "").strip()
    vid = extract_video_id(raw)
    if not vid:
        # Mirrors twitch_gql_service._extract_video_id (both VOD URL forms).
        m = re.search(r"twitch\.tv/(?:[^/]+/)?videos/(\d+)", raw, re.I)
        vid = m.group(1) if m else None
    if not vid:
        return
    with _RESOLVED_STREAM_LOCK:
        _RESOLVED_STREAM_CACHE.pop(f"{vid}:{prefer_height}:v2", None)
        _RESOLVED_STREAM_CACHE.pop(f"twvod:{vid}:{prefer_height}", None)
def _build_and_cache_youtube_snapshot(
    url: str,
    prefer_height: int,
    resolve_result,
) -> Optional[Tuple[str, int, dict]]:
    """Build and cache a session snapshot from an already-resolved result.

    Called by both warm (which resolves via warm_light) and create_session
    (via _resolve_and_cache_youtube_snapshot below).  Ensures the snapshot
    goes under the exact key that create_session will look up:
    (vid, int(prefer_height or 0)).

    Returns (vid, height, snapshot_dict) for immediate session reuse, or
    None if snapshot-building fails.
    """
    from services.preview.session import create_session
    snap = _build_youtube_session_snapshot(
        url, 0.0, 0.0, prefer_height, resolve_result,
    )
    if snap:
        _put_session_snapshot(snap[0], snap[1], snap[2])
    return snap
def _resolve_and_cache_youtube_snapshot(
    url: str,
    prefer_height: int = 360,
    **resolve_kwargs,
) -> Optional[Tuple[str, int, dict]]:
    """Resolve + cache — full self-contained path for create_session fallback.

    Calls resolve_stream_info, then _build_and_cache_youtube_snapshot so
    the snapshot is stored under the exact key create_session looks up.
    ``resolve_kwargs`` carries the yt-dlp priority class: the click path in
    ``create_session`` leaves it interactive (the default), while
    ``prefetch_cache`` passes ``priority="background"``.
    Returns (vid, height, snapshot_dict) or None on failure.
    """
    _await_pot_readiness_once()
    from services.preview.session import create_session
    from services.preview.session import resolve_stream_info
    t0 = time.monotonic()
    try:
        resolve_result = resolve_stream_info(
            url, prefer_height=prefer_height, **resolve_kwargs,
        )
    except Exception as exc:
        # this failure used to vanish — a cold click then burned ~27s
        # in silence before the fallthrough re-raised. One line keeps the
        # console honest without leaking per-retry noise (those stay debug).
        logger.warning(
            "cold preview resolve failed for %s after %.1fs: %s",
            url[:80], time.monotonic() - t0, exc,
        )
        return None
    return _build_and_cache_youtube_snapshot(url, prefer_height, resolve_result)
def _invalidate_youtube_resolve_caches(
    url: str,
    prefer_height: int = 360,
) -> None:
    from services.ytdlp_hls import invalidate_youtube_extract_cache

    invalidate_youtube_extract_cache(url)
    invalidate_resolved_stream_cache(url, prefer_height)
def invalidate_youtube_preview_caches(url: str) -> None:
    """Drop EVERY in-memory preview cache layer for *url* (cold-reset for tests).

    Covers all height-keyed variants, unlike invalidate_resolved_stream_cache
    which drops a single {vid}:{height}:v2 key. Disk caches (prog head, yt-dlp
    cachedir) are intentionally kept — they don't affect session-create time.
    """
    from services.youtube_innertube import extract_video_id
    from services.ytdlp_hls import invalidate_youtube_extract_cache

    vid = extract_video_id((url or "").strip())
    if not vid:
        return
    invalidate_youtube_extract_cache(url)
    invalidate_session_snapshot(vid)
    with _RESOLVED_STREAM_LOCK:
        for k in [k for k in _RESOLVED_STREAM_CACHE if k.startswith(f"{vid}:")]:
            _RESOLVED_STREAM_CACHE.pop(k, None)
def _youtube_warm_inflight_key(url: str) -> str:
    """Dedup paste warm + create_session await on video id, not shorts vs watch URL."""
    from services.youtube_innertube import extract_video_id

    raw = (url or "").strip()
    return extract_video_id(raw) or raw
def kickoff_youtube_warm(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 360,
    *,
    force: bool = False,
) -> None:
    """Fire-and-forget warm on URL paste — deduped per canonical URL.

    ``prefer_height`` is forwarded so the warmed resolved-stream cache is keyed
    by the same ``{vid}:{prefer_height}:v2`` key that ``create_session`` will
    later read. It defaults to 360 (the YouTube fast-start height that
    ``create_session`` uses for progressive previews) so a plain hover warm
    actually lands in the cache the preview open will read. The full-mux warm
    path passes its own (typically 720) height explicitly.

    ``force=True`` skips the "active preview" bail check. Use for batch
    warm on startup so preloading doesn't get cancelled the moment the
    user clicks their first video.
    """
    from services.preview.session import create_session
    from services.ytdlp_hls import preview_fast_only_mode

    if preview_fast_only_mode():
        return
    key = _youtube_warm_inflight_key(url)
    if not key or _warm_vid_dead(key):
        return
    # Register in-flight at ENQUEUE time (not run start) so create_session's
    # 1.5s + 3.0s wait can join a warm that is queued but not yet running
    # (hover warm fired within the wait window). Mirror kickoff_youtube_preflight_mux.
    with _YOUTUBE_WARM_LOCK:
        if key in _YOUTUBE_WARM_INFLIGHT:
            return
        done = threading.Event()
        _YOUTUBE_WARM_INFLIGHT[key] = done

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE
        try:
            if _warm_vid_dead(key):
                return
            if time.monotonic() < _warm_bot_gate_pause_until:
                return
            if not force:
                # Bail out cheaply if the user has moved on to a different VOD.
                # This keeps stale warm jobs from hogging INFO_EXECUTOR workers.
                with _ACTIVE_YOUTUBE_PREVIEW_LOCK:
                    active = _ACTIVE_YOUTUBE_PREVIEW_KEY
                if active is not None and active != key:
                    logger.debug("YouTube warm bailing — active preview is %s", active[:80])
                    return
            logger.info("YouTube gesture warm start: %s", key[:24])
            # warm_youtube_extract -> warm_youtube_preview_resolve
            # now builds + stashes the session snapshot itself.
            from services.ytdlp_hls import warm_youtube_extract

            with WARM_WORK_SEMAPHORE:
                warm_youtube_extract(
                    url, cookies_file=cookies_file, prefer_height=prefer_height
                )
        finally:
            # failed warm on slow VOD must not nuke session before create_session runs
            with _YOUTUBE_WARM_LOCK:
                ev = _YOUTUBE_WARM_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)
def kickoff_youtube_full_mux_warm(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 720,
) -> None:
    """hover-triggered full-VOD mux. Resolves the URL's variants and
    muxes the full VOD to the persistent cache in a daemon thread. If the user
    opens the preview before the mux finishes, the session falls back to
    window-HLS and the cache lands for next time.

    Respects the active-preview marker so we don't steal workers when the user
    has already opened a different VOD.
    """
    from services.preview.session import _full_mux_cache_path
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(url or "")
    if not vid:
        return
    cache_path = _full_mux_cache_path(vid, prefer_height, 0.0, 0.0)
    if cache_path.is_file() and cache_path.stat().st_size >= MIN_VALID_OUTPUT_BYTES:
        return
    key = _youtube_warm_inflight_key(url)
    if not key:
        return

    def _run() -> None:
        from services.preview.session import _resolve_youtube_preview_audio
        from deps import FULL_MUX_SEMAPHORE, WARM_WORK_SEMAPHORE
        global _warm_bot_gate_pause_until
        if time.monotonic() < _warm_bot_gate_pause_until:
            return
        logger.info("YouTube full-mux warm start: %s h=%d", vid, prefer_height)
        with _ACTIVE_YOUTUBE_PREVIEW_LOCK:
            active = _ACTIVE_YOUTUBE_PREVIEW_KEY
        # full-mux is a background task — let it run even when the user
        # has another preview open. It must not race the click's session create for
        # the same URL (they'd both download the same upstream) so we still bail
        # when the active marker equals this key. Different URLs don't compete.
        if active is not None and active == key:
            logger.info("full-mux warm bailing — user already previewing %s", key[:24])
            return
        try:
            with WARM_WORK_SEMAPHORE:
                # Local imports: services.preview.session imports this module,
                # so a module-level import here would be circular. Every name this
                # function uses must be imported HERE - the resolve/audio/MuxJob
                # calls below raised NameError, the handler marked the video
                # warm-dead for 6h, and the full-mux warm never once ran.
                from services.ytdlp_hls import warm_youtube_extract
                from services.preview.session import (
                    MuxJob,
                    _resolve_youtube_preview_audio,
                    resolve_stream_info,
                )

                if not warm_youtube_extract(url, cookies_file=cookies_file):
                    return

                try:
                    _entry, headers, _platform, variant_formats, _kind, yt_info = (
                        resolve_stream_info(
                            url, prefer_height=prefer_height, priority="background"
                        )
                    )
                except Exception as exc:
                    from services.youtube_innertube import extract_video_id as _fevid

                    if _note_soft_neg_failure(exc) == "other":
                        _mark_vid_warm_dead(_fevid(url) or "")
                    logger.warning("full-mux warm resolve failed for %s: %s", url[:80], exc, exc_info=True)
                    return
                _warm_note_success()
                audio_url = _resolve_youtube_preview_audio(yt_info) if yt_info else None
                vod_dur = 0.0
                if yt_info:
                    try:
                        vod_dur = float(yt_info.get("duration") or 0)
                    except (TypeError, ValueError):
                        vod_dur = 0.0
                logger.info("full-mux warm resolved %s h=%d dur=%.1fs audio=%s", vid, prefer_height, vod_dur, bool(audio_url))
                variant_url = None
                for f in variant_formats or []:
                    if int(f.get("height") or 0) == prefer_height and f.get("url"):
                        variant_url = f["url"]
                        break
                if not variant_url:
                    logger.info("full-mux warm no variant for h=%d (have %s)", prefer_height, [int(f.get("height") or 0) for f in (variant_formats or [])])
                    return
                logger.info("full-mux warm starting MuxJob %s -> %s", variant_url[:80], cache_path)
        except Exception as exc:
            logger.warning("full-mux warm failed for %s: %s", url[:80], exc, exc_info=True)
            return
        # THE MUX DOES NOT HOLD A WARM PERMIT — the resolve above does.
        #
        # MEASURED 2026-11-15: `WARM_WORK_SEMAPHORE` (8 permits) was taken
        # around the resolve AND the blocking `FULL_MUX_SEMAPHORE.acquire()`,
        # so eight full-VOD mux jobs whose first seven waited on the disk lane
        # held ALL EIGHT permits while doing nothing. Driven directly:
        #
        #   after 80 ms with 8 mux jobs launched:
        #     a useful resolve-only warm can acquire = False
        #     all 8 mux jobs finished in 2.02s (they ran ONE at a time)
        #
        # That is the whole warm lane spent by the lane that writes the most,
        # and it is why the persistent mux cache measured EMPTY on this box
        # while 639 transcribe rows and every hover warm queued behind it.
        #
        # The permit exists to bound CONCURRENT EXTRACT/MUX WORK, and the disk
        # lane already serialises the writes on its own (`FULL_MUX_SEMAPHORE`,
        # 1 permit). Waiting for the disk is not work, so waiting for it must
        # not spend the budget of the work that is.
        try:
            with FULL_MUX_SEMAPHORE:
                MuxJob(
                    video_url=variant_url,
                    audio_url=audio_url,
                    output_path=cache_path,
                    start_sec=0.0,
                    end_sec=max(0.5, vod_dur),
                    headers=headers or {},
                    prefer_height=prefer_height,
                    vod_url=url,
                    job_kind="full",
                    vod_duration=vod_dur,
                ).run()
        except Exception as exc:
            logger.warning("full-mux warm failed for %s: %s", url[:80], exc, exc_info=True)

    threading.Thread(target=_run, daemon=True, name=f"yt-hover-mux-{vid}").start()
def set_active_youtube_preview(url: Optional[str]) -> None:
    """Mark which URL the user is actively previewing. Warm jobs for other URLs
    will skip their yt-dlp probe when they wake up."""
    try:
        key = _youtube_warm_inflight_key(url) if url else None
        from services.preview import _state as _pv_state

        with _pv_state._ACTIVE_YOUTUBE_PREVIEW_LOCK:
            _pv_state._ACTIVE_YOUTUBE_PREVIEW_KEY = key
    except Exception:
        logger.debug("warm: swallowed in a best-effort path", exc_info=True)
def youtube_warm_is_pending(url: str) -> bool:
    """True while a warm for this video is ACTUALLY running.

    _youtube_warm_inflight_key() is not this predicate and must never be read
    as one: it returns "extract_video_id(raw) or raw" - a KEY, which is
    non-empty for any non-empty URL. Reading it as a boolean is why the preview
    miss log said pending_warm=True on every click, including clicks with no
    warm at all, and it is the same defect class as the rest of this session:
    the correct guard was never written and the wrong one answers every time.
    """
    key = _youtube_warm_inflight_key(url)
    if not key:
        return False
    with _YOUTUBE_WARM_LOCK:
        ev = _YOUTUBE_WARM_INFLIGHT.get(key)
    return ev is not None and not ev.is_set()


def await_youtube_warm_if_pending(url: str, timeout_sec: float = 1.0) -> None:
    """Briefly reuse paste warm; never let warm make preview feel stuck."""
    key = _youtube_warm_inflight_key(url)
    if not key:
        return
    with _YOUTUBE_WARM_LOCK:
        ev = _YOUTUBE_WARM_INFLIGHT.get(key)
    if ev is not None and not ev.wait(timeout_sec):
        logger.debug("YouTube warm wait timed out for %s", key[:80])
def _await_youtube_warm_catchup(url: str, timeout_sec: float = 3.0) -> None:
    """If the warm is still running after the initial brief wait, give it
    more time before falling through to a fresh resolve."""
    key = _youtube_warm_inflight_key(url)
    if not key:
        return
    with _YOUTUBE_WARM_LOCK:
        ev = _YOUTUBE_WARM_INFLIGHT.get(key)
    if ev is not None and not ev.wait(timeout_sec):
        logger.debug("YouTube warm catchup wait timed out for %s", key[:80])
from concurrent.futures import ThreadPoolExecutor as _TPE
from concurrent.futures import TimeoutError as FuturesTimeoutError
_FULL_WARM_EXECUTOR = _TPE(max_workers=1, thread_name_prefix="yt-full-warm")
_ANON_PROBE_EXECUTOR = _TPE(max_workers=6, thread_name_prefix="yt-anon")
# 2 workers serialized a 3+ video burst: the 3rd anonymous probe queued past
# _ANON_PROBE_HEAD_START_SEC, the click fell through to the yt-dlp chain, and
# _YTDLP_EXTRACT_LOCK (2-3s per extract, held globally) serialized the rest -
# measured 2026-10-11 on a 9-way parallel multi-platform burst: 3 concurrent
# YouTube clicks took 6.7s / 10.8s / 11.0s while 3 Twitch VODs and 3 Kick VODs
# answered in 1.5-1.9s. These probes are pure HTTP InnerTube calls with no lock
# and no subprocess, so 6 workers let a burst stay on the lock-free path.
# Solo window for the anonymous probe before the yt-dlp chain starts beside it.
#
# It was 2.0 s, and that wait was SERIAL: the click sat for the full 2.0 s, then
# paid the chain. Measured on this box 2026-11-01 with the anonymous probe run
# alone: 2 688 ms for an answer that was USABLE (one muxed 360 rung), so the
# 2.0 s expired on every cold click and bought nothing - `_extract_youtube_
# preview_info` then added 5 125-9 172 ms of chain on top, and a cold resolve
# measured 9 172 ms in process / 6 921-10 906 ms against the live API.
#
# 0.35 s still covers the documented healthy path (~150 ms) with room to spare,
# so a fast anonymous answer still starts no chain and burns no cookie quota.
# `_ANON_PROBE_EARLY_ACCEPT_SEC` (session.py) is what now bounds the click: the
# two answers RACE and the first one that can play wins.
_ANON_PROBE_HEAD_START_SEC = 0.35
_full_warm_backoff_until = 0.0
# Research (2026-08): YouTube's "sign in to confirm you're not a bot" check has
# no official duration; community reports say it clears in hours (IP-level 403
# blocks: 12-24h). 10min was too short — the warm kept re-hitting the gate and
# re-triggering. 2h covers the mild gate while a false positive recovers
# within a session. Only prefetch warm paths consult this pause; interactive
# previews (create_session -> resolve_stream_info) resolve directly.
_FULL_WARM_BACKOFF_SEC = 7200.0
_warm_bot_gate_pause_until = 0.0   # monotonic clock, checked by all warm _run to fast-skip on YouTube bot-gate
# Bot-gate pause requires 2+ CONSECUTIVE soft-negative failures. A single
# soft-neg (e.g. the innertube race exhausting under degraded network) is a
# transient error, not a bot-gate — pausing every warm for 10 min on one of
# them is what made startup warm crawl. Any successful resolve resets the
# streak (it proves the IP is not gated).
_warm_soft_neg_streak = 0
# 3+ consecutive soft-negs = likely real bot-gate. 2 was still tripping on
# transient innertube races during cold-network startup (observed on the
# user's machine: extracts succeeded right after the pause fired).
_SOFT_NEG_PAUSE_THRESHOLD = 3


def _warm_note_soft_neg() -> bool:
    """Count a soft-negative warm failure; True only on the 2nd+ consecutive."""
    global _warm_soft_neg_streak
    _warm_soft_neg_streak += 1
    return _warm_soft_neg_streak >= _SOFT_NEG_PAUSE_THRESHOLD


def _note_soft_neg_failure(exc: BaseException) -> str:
    """Classify a resolve failure and feed the ONE bot-gate policy.

    Returns "gate" (soft-negative that looks like the bot gate: counted toward
    the pause streak, and the pause is armed on the 3rd consecutive one),
    "soft" (soft-negative about THIS video - members-only/age-gated/region:
    callers dead-skip or retry the video and never touch the pause) or "other"
    (not a soft-negative at all).

    MEASURED 2026-11-12: `prog_head` carried its own copy of the pause - the
    flag imported BY VALUE and armed on ONE row's soft-negative - so a leg with
    24 planned rows read `gate` on every one of them while the pool itself
    answered `paused=0` and captured normally. One policy, one flag, one place
    that arms it.
    """
    global _warm_bot_gate_pause_until
    from services.ytdlp_hls import _youtube_soft_neg_error

    if not _youtube_soft_neg_error(exc):
        return "other"
    if not _warm_gate_signal(exc):
        return "soft"
    if _warm_note_soft_neg() and time.monotonic() >= _warm_bot_gate_pause_until:
        _warm_bot_gate_pause_until = time.monotonic() + _FULL_WARM_BACKOFF_SEC
        logger.warning(
            "YouTube bot-gate detected (%d consecutive soft-negatives); warm paused %dh",
            _SOFT_NEG_PAUSE_THRESHOLD,
            int(_FULL_WARM_BACKOFF_SEC // 3600),
        )
    return "gate"


def _warm_note_success() -> None:
    """A successful warm resolve proves we are not bot-gated — reset the streak."""
    global _warm_soft_neg_streak
    _warm_soft_neg_streak = 0


def _warm_vid_dead(vid: str) -> bool:
    """True when warm passes must skip *vid* (its full chain already failed).

    Per-video, not global: one unplayable row in a channel's recent list must
    not starve warm for the other 200 videos.
    """
    if not vid:
        return False
    with _WARM_DEAD_VIDS_LOCK:
        until = _WARM_DEAD_VIDS.get(vid, 0.0)
        if until and time.monotonic() >= until:
            _WARM_DEAD_VIDS.pop(vid, None)
            until = 0.0
    return until > 0.0


def _mark_vid_warm_dead(vid: str, ttl_sec: Optional[float] = None) -> None:
    """Record *vid* as unwarmable for the TTL (default 6h).

    The video is NOT globally banned: interactive create_session still
    resolves it (the user may have cookies that unlock it later); only warm
    passes skip it, and the TTL lets warm re-validate once the membership/
    age/region state changes.
    """
    if not vid:
        return
    with _WARM_DEAD_VIDS_LOCK:
        _WARM_DEAD_VIDS[vid] = time.monotonic() + (ttl_sec or _WARM_DEAD_VID_TTL_SEC)


def _warm_gate_signal(exc: BaseException) -> bool:
    """True only for genuine YouTube bot-gate signals.

    "preview unavailable for this video" (all fallbacks exhausted) is a
    PER-VIDEO outcome — members-only/age-gated/deleted rows produce it every
    attempt while the IP is healthy. Counting it toward the global streak
    made one dead VOD arm the 2h all-warm pause repeatedly (observed: 14
    pauses / 12h; warm was dead the whole session). Only IP-level challenge
    markers may arm the global pause.
    """
    msg = (str(exc) or "").lower()
    return "sign in to confirm" in msg or "not a bot" in msg


def _youtube_row_is_short(v: dict) -> bool:
    """True for a YouTube Short, by the SAME rule the client uses.

    `content_kind == 'short'` (current backend) or a `/shorts/` path (rows that
    came through the archive sweep, and rows persisted before the kind existed).
    Host-anchored, so a non-YouTube row can never be read as a Short.
    """
    if str((v or {}).get("content_kind") or "").strip().lower() == "short":
        return True
    url = str((v or {}).get("url") or "").strip().lower()
    return ("youtube.com" in url or "youtu.be" in url) and "/shorts/" in url


def _newest_with_shorts(ordered: list[dict], limit: int) -> list[dict]:
    """The newest `limit` rows of a channel, with Shorts admitted but never able
    to starve the long-form rows.

    Shorts are half the slots at most, and the long-form rows keep the larger
    share for the same reason the clips have their own budget
    (`CLIP_WARM_PER_CHANNEL`): a channel that posts mostly Shorts (`whindersson`
    holds 932 in this box's archive) would otherwise take every slot and leave
    its videos cold. MEASURED 2026-11-15 (`tmp/probe_shorts_vs_watch.py`, 5 runs
    per shape): a Short and the same id as `/watch?v=` cost the SAME cold
    (p50 17 625 ms vs 20 726 ms), so this is a fairness rule, not a price one.

    `ordered` MUST be newest-first; each group keeps that order.
    """
    if limit <= 0:
        return []
    shorts = [v for v in ordered if _youtube_row_is_short(v)]
    long_form = [v for v in ordered if not _youtube_row_is_short(v)]
    if not shorts:
        return long_form[:limit]
    short_slots = min(len(shorts), limit // 2)
    kept_shorts = shorts[:short_slots]
    return long_form[: limit - len(kept_shorts)] + kept_shorts


def select_youtube_warm_urls(
    saved_channels: list,
    per_channel: int = 5,
    *,
    skip_fresh: bool = False,
) -> list[tuple[str, str]]:
    """Recent-first YouTube VOD URLs to warm, per-channel capped, deduped.

    Mirrors the frontend channel listing the user actually sees (settings
    saved_channels vodVideos/clipVideos, newest first by date). SHORTS ARE
    SELECTABLE, measured 2026-11-15: `POST /api/preview/session` for
    `youtube.com/shorts/<id>` answered in p50 17 625 ms cold and ~100 ms with a
    head on disk, while the same id as `/watch?v=` cost 20 726 ms cold — so the
    URL shape costs nothing and being cold costs everything, and this exclusion
    was one of the reasons the Shorts tab was guaranteed cold. They are capped
    at half of `per_channel` so a shorts-heavy channel cannot starve its videos
    (`_newest_with_shorts`). Per-channel cap = ``per_channel``; videos on the
    warm dead-skip list are never selected. ``skip_fresh=True`` also drops
    videos whose session snapshot is still fresh (periodic refresh must not
    re-extract what the click path can already reuse).

    Returns [(url, channel_key)].
    """
    from services.youtube_innertube import extract_video_id

    out: list[tuple[str, str]] = []
    seen_vids: set[str] = set()
    for ch in saved_channels or []:
        if not isinstance(ch, dict):
            continue
        videos: list[dict] = []
        for key in ("vodVideos", "clipVideos"):
            for v in ch.get(key) or []:
                if not isinstance(v, dict):
                    continue
                url = (v.get("url") or "").strip()
                if "youtube.com" not in url and "youtu.be" not in url:
                    continue
                videos.append(v)
        if not videos:
            continue
        videos.sort(
            key=lambda v: (
                v.get("created_at") or v.get("published_at") or v.get("upload_date") or ""
            ),
            reverse=True,
        )
        ch_key = str(ch.get("id") or "")
        for v in _newest_with_shorts(videos, per_channel):
            url = (v.get("url") or "").strip()
            vid = extract_video_id(url)
            if not vid or vid in seen_vids:
                continue
            if _warm_vid_dead(vid):
                continue
            if skip_fresh:
                if _get_session_snapshot(vid, 360) is not None:
                    continue
            seen_vids.add(vid)
            out.append((url, ch_key))
    return out


def warm_youtube_recent_channels(
    saved_channels: list,
    per_channel: int = 5,
    *,
    skip_fresh: bool = False,
) -> int:
    """Fire-and-forget warm for the recent YouTube videos of *saved_channels*.

    Bounded: selection is per-channel capped, dead vids are skipped, in-flight
    dedup lives inside kickoff_youtube_batch_warm, and the executors pace the
    actual extract work. Returns the number of URLs submitted.
    """
    n = 0
    for url, ch_key in select_youtube_warm_urls(
        saved_channels, per_channel=per_channel, skip_fresh=skip_fresh
    ):
        try:
            kickoff_youtube_batch_warm(url, prefer_height=360, channel_key=ch_key)
            n += 1
        except Exception as exc:
            logger.debug("prewarm submit failed for %s: %s", url[:60], exc)
    return n


def _enqueue_full_warm(
    url: str, cookies_file: Optional[str], prefer_height: int
) -> None:
    global _full_warm_backoff_until
    if time.monotonic() < _full_warm_backoff_until:
        return
    if url in _full_warm_queued:
        return
    _full_warm_queued.add(url)

    def _run() -> None:
        from services.youtube_innertube import extract_video_id
        from deps import WARM_WORK_SEMAPHORE

        if _warm_vid_dead(extract_video_id(url)):
            return
        if time.monotonic() < _warm_bot_gate_pause_until:
            return
        try:
            with WARM_WORK_SEMAPHORE:
                # warm_youtube_preview_resolve owns the failure classification:
                # genuine gate signals arm the global pause there; per-video
                # exhaustion marks the vid dead there. This wrapper must NOT
                # re-count the streak (it used to — one failure double-incremented,
                # arming the 2h pause after just 2 attempts instead of 3).
                warm_youtube_preview_resolve(
                    url, cookies_file=cookies_file, prefer_height=prefer_height,
                    reraise=True,
                )
        except Exception:
            logger.debug("warm: swallowed in a best-effort path", exc_info=True)
        finally:
            _full_warm_queued.discard(url)

    _FULL_WARM_EXECUTOR.submit(_run)
def warm_youtube_preview_resolve(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 360,
    *,
    reraise: bool = False,
) -> bool:
    """Populate resolved-stream cache on hover — same path as create_session.

    Uses the full extract race (InnerTube + yt-dlp fallback): gesture warms are
    few (hover/scroll-visible rows) and must survive InnerTube bot-gating that
    kills the light-only pass. The bulk startup storm uses warm_youtube_resolve_only.

    Also prebuilds the session snapshot so the click path skips the ~5s
    extract + variant-build work on a warm hit.
    """
    from services.preview.session import create_session
    from services.preview.session import kickoff_youtube_prog_head_warm
    from services.preview.session import resolve_stream_info
    from services.youtube_innertube import extract_video_id

    vid0 = extract_video_id((url or "").strip())
    if _warm_vid_dead(vid0 or ""):
        return False
    try:
        resolve_result = resolve_stream_info(
            url, prefer_height=prefer_height, priority="background"
        )
        kickoff_youtube_preflight_mux(url, prefer_height=prefer_height)
        kickoff_youtube_prog_head_warm(url, prefer_height=prefer_height)
    except Exception as exc:
        if _note_soft_neg_failure(exc) == "soft":
            # FULL chain exhausted on THIS video (members-only/age-gated/
            # region-blocked/deleted-but-listed): dead-skip warm for it
            # instead of re-grinding ~20s every pass — and never touch the
            # global pause. Interactive create_session still resolves it.
            _mark_vid_warm_dead(vid0 or "")
            logger.info(
                "YouTube warm dead-skip %s for %dh: %s",
                (vid0 or "?")[:11],
                (_WARM_DEAD_VID_TTL_SEC // 3600),
                exc,
            )

        logger.info("YouTube warm resolve skipped for %s: %s", url[:80], exc)
        # THE LONG-LIVED VERDICT ON EVERY ROAD. `_youtube_fatal_extract_error` is
        # the ONE taxonomy, but only the full-chain path below persisted it - this
        # light path merely dead-marked for 6 h, so a deleted row came back as
        # "cold with no reason" on every pass forever. MEASURED 2026-11-11:
        # `GrRGS8d_gPU` / `A2A6Kk5hrR0` re-burned a 24 s four-lane race per pass and
        # `/api/preview/warm/status` still answered `head_mode: unknown`, while the
        # 107 verdicts already on disk showed the store works.
        if vid0:
            from services.ytdlp_hls import _youtube_fatal_extract_error

            if _youtube_fatal_extract_error(exc):
                _mark_vid_warm_dead(vid0)
                from services.preview import upstream as _upstream

                _upstream.note_unavailable(
                    "YouTube", vid0, _upstream.terminal_reason(exc)
                )
                logger.info(
                    "YouTube warm verdict persisted %s: %s",
                    vid0[:11],
                    _upstream.terminal_reason(exc),
                )
        if reraise:
            raise
        return False
    try:
        snap = _build_youtube_session_snapshot(
            url, 0.0, 0.0, prefer_height, resolve_result
        )
        if snap:
            _put_session_snapshot(snap[0], snap[1], snap[2])
            logger.info(
                "YouTube session snapshot ready: %s h=%d sid=%s",
                snap[0][:11], snap[1], snap[2]["session_id"][:8],
            )
    except Exception as exc:
        logger.warning(
            "session snapshot failed for %s: %s", url[:80], exc, exc_info=True
        )
    _warm_note_success()
    return True
def _remember_warm_snapshot(key: str, snap: Any) -> None:
    """Store a YouTube warm snapshot under a GLOBAL cap, not only per channel.

    The per-channel slot list (`_CHANNEL_WARM_SLOTS`) is what evicts today, and
    it only runs when a `channel_key` is present. A warm without one inserted
    into `_YOUTUBE_WARM_CACHE` and stayed forever. This is the backstop for that
    shape: re-inserting an existing key refreshes its position, and past
    `_YOUTUBE_WARM_CACHE_MAX` the oldest insert is dropped.
    """
    with _YOUTUBE_WARM_CACHE_LOCK:
        _YOUTUBE_WARM_CACHE.pop(key, None)
        _YOUTUBE_WARM_CACHE[key] = snap
        while len(_YOUTUBE_WARM_CACHE) > _YOUTUBE_WARM_CACHE_MAX:
            _YOUTUBE_WARM_CACHE.pop(next(iter(_YOUTUBE_WARM_CACHE)))


def warm_youtube_resolve_only(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 360,
    channel_key: str = "",
) -> bool:
    """Populate resolved-stream cache + preflight the head so the click can play
    from services.preview.session import resolve_stream_info
    immediately. Uses the light extract so concurrent warm jobs don't fight for
    yt-dlp locks during a startup storm. The full InnerTube race path runs on
    the user's first preview click.

    Also prebuilds the session snapshot so the click path skips the ~5s
    extract + variant-build work on a warm hit. Every warm path that lands
    a resolve must produce a snapshot — otherwise the user's first click
    waits the full SLA.

    When ``channel_key`` is set, the warmed URL is tracked in a per-channel
    slot list. The oldest entry is evicted when the channel exceeds the max
    of `_CHANNEL_WARM_SLOTS_MAX` (8) slots, so the frontend's YOUTUBE_WARM_VOD_LIMIT is respected
    on the backend side too.
    """
    from services.preview.prog_head import _prog_head_paths
    from services.preview.session import resolve_stream_info
    from services.preview.session import kickoff_youtube_prog_head_warm
    from services.youtube_innertube import extract_video_id as _warm_evid

    if _warm_vid_dead(_warm_evid((url or "").strip()) or ""):
        return False
    # POT BEFORE THE FIRST EXTRACT. Only the FULL resolve path
    # (`_resolve_and_cache_youtube_snapshot`) waited for the POT server; the
    # light batch path below never did, and every batch warm is this path.
    # MEASURED 2026-11-22: right after `API reloaded (warm.py)` the startup
    # wave reached `extract` while `POT warm complete ready=False` was still
    # pending, InnerTube answered `LOGIN_REQUIRED`, and
    # `rate_budget: youtube limit event #4 - ceiling held at 6.9 rpm
    # (trip 19.4 rpm)` armed a 1 794 s backoff. That one ordering burned the
    # IP's whole window at boot, so nothing a person clicked afterwards could
    # ever be warmed. The wait is the same once-per-process 2 s cap the full
    # path uses, so it costs at most 2 s on the very first warm of a process
    # and nothing at all afterwards.
    # BACKGROUND warm: POT's own spawn budget (`_POT_STARTUP_TIMEOUT_S`, 8 s),
    # not the 2 s click cap. This runs on WARM_EXECUTOR behind
    # WARM_WORK_SEMAPHORE, so the wait costs a background slot, never a click.
    from services.youtube_pot_service import _POT_STARTUP_TIMEOUT_S as _pot_budget

    _await_pot_readiness_once(timeout_sec=_pot_budget)
    try:
        resolve_result = resolve_stream_info(
            url, prefer_height=prefer_height, warm_light=True, priority="background"
        )
    except Exception as exc:
        # light pass failed — usually anon-bot-gated videos the full
        # chain resolves in ~3s. Falling back inline here saturated
        # WARM_EXECUTOR + the yt-dlp lock and starved real clicks (measured:
        # 90s+ create timeouts during a warm storm), so the full-chain retry
        # runs on a dedicated single worker with a bot-gate backoff instead.
        # Fatal failures (members-only/unavailable) are never re-tried.
        # One shared classifier decides the pause ("gate") and leaves a
        # per-video soft-negative ("soft") untouched: members-only, age-gated or
        # deleted rows — those NEVER count toward the global bot-gate streak; the
        # full-chain warm decides whether the video is dead and dead-skips it
        # alone.
        _note_soft_neg_failure(exc)
        from services.ytdlp_hls import _youtube_fatal_extract_error

        if not _youtube_fatal_extract_error(exc):
            _enqueue_full_warm(url, cookies_file, prefer_height)
        else:
            # MEMBERS-ONLY / age-gated / deleted: the full chain would fail the
            # same way, so nothing is enqueued — and until this mark existed
            # nothing recorded it either, so EVERY leg pass re-extracted the row
            # and its warm status stayed cold with no reason attached. Measured
            # 2026-11-10 on this box's own settings: `Mandiocaa` 1/8 warm with
            # seven cold rows, each `join this channel from your cookies`
            # (runs 16 000-20 000 s), and the same shape on `seeelbr` and
            # `surtepi`. The TTL keeps the mark honest: an interactive click
            # still resolves the row, and warm re-validates when it expires.
            _mark_vid_warm_dead(_warm_evid((url or "").strip()) or "")
            # THE LONG-LIVED VERDICT, beside the 6 h dead mark: the dead mark is
            # forgotten, so the leg and the gate used to read the same members-only
            # row as "cold with no reason" on every pass and re-resolve it forever
            # (MEASURED 2026-11-11: 6 members-only + 3 removed rows in one gate
            # table). `upstream` is the ONE taxonomy (`terminal_reason` is this same
            # `_youtube_fatal_extract_error`), read by `build_plan`'s skip_keys, the
            # YouTube leg and `/api/preview/warm/status`.
            from services.preview import upstream as _upstream

            _upstream.note_unavailable(
                "YouTube",
                _warm_evid((url or "").strip()) or "",
                _upstream.terminal_reason(exc),
            )
            logger.info(
                "YouTube warm: %s is not warmable (members-only/unavailable), "
                "dead-marked for %.0fs: %s",
                url[:70], _WARM_DEAD_VID_TTL_SEC, exc,
            )
        logger.debug("YouTube batch warm resolve skipped for %s: %s", url[:80], exc)
        return False
    # preflight the head + mux so the first 5s of playable bytes are
    # on disk before the user clicks. 360p muxed progressive is unauthenticated
    # and survives without cookies/POT/visitor_data.
    # A RESOLVE THAT SUCCEEDED REFUTES A TERMINAL VERDICT: membership lapsed,
    # the VOD was unprivted, or a re-upload landed. Dropped here so the row goes
    # back to being planned instead of waiting out the week-long TTL.
    try:
        from services.preview import upstream as _upstream

        _up_vid = _warm_evid((url or "").strip()) or ""
        if _up_vid and _upstream.unavailable_reason("YouTube", _up_vid):
            _upstream.forget("YouTube", _up_vid)
    except Exception:  # noqa: BLE001 - best effort, never blocks a warm
        logger.debug("YouTube warm: verdict forget failed for %s", url[:60], exc_info=True)
    try:
        kickoff_youtube_prog_head_warm(url, prefer_height=prefer_height)
    except Exception as exc:
        logger.debug("YouTube batch warm head skipped for %s: %s", url[:80], exc)
    # build the session shell through the shared _build_and_cache
    # helper so warm and create_session produce identical keys + payloads.
    snap = _build_and_cache_youtube_snapshot(
        url, prefer_height, resolve_result,
    )
    if snap:
        logger.info(
            "YouTube session snapshot ready: %s h=%d sid=%s",
            snap[0][:11], snap[1], snap[2]["session_id"][:8],
        )
    else:
        logger.debug("session snapshot skipped for %s (unsupported type)", url[:80])
    # Track in warm cache + per-channel slot eviction so the backend doesn't
    # hold more warmed entries than the frontend YOUTUBE_WARM_VOD_LIMIT of 8.
    if snap:
        from services.youtube_innertube import youtube_watch_url_to_key

        inflight_key = youtube_watch_url_to_key(url)
        if inflight_key:
            _remember_warm_snapshot(inflight_key, snap)
        if channel_key:
            with _CHANNEL_WARM_SLOTS_LOCK:
                slots = _CHANNEL_WARM_SLOTS.setdefault(channel_key, [])
                slots.append(url[:200])
                # THE OWNER ASKED FOR THE TOP 8 PER CHANNEL, not 5. Eight is
                # what the frontend warms (`YOUTUBE_WARM_VOD_LIMIT`); the two
                # numbers must agree or the backend evicts an entry the
                # frontend believes is warm, and that click pays a cold
                # extract - the exact stall the warm tier exists to remove.
                while len(slots) > _CHANNEL_WARM_SLOTS_MAX:
                    evicted = slots.pop(0)
                    evicted_key = youtube_watch_url_to_key(evicted)
                    if evicted_key:
                        with _YOUTUBE_WARM_CACHE_LOCK:
                            _YOUTUBE_WARM_CACHE.pop(evicted_key, None)
    _warm_note_success()
    return True
