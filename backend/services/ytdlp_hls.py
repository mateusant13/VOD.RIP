"""
HLS playlist parsing, segment downloading, and clip assembly ÔÇö the segment-level
HLS downloader that avoids yt-dlp for Twitch/Kick VODs.
"""

import contextlib
import errno
import functools
import io
import logging
import os
import re
import shutil
import subprocess as sp
import sys
import tempfile
from typing import Any, Optional


# All throwaway scratch (fragments, mux staging) must land on the same drive
# cache_root() picks - the drive with the most free space. Using the system
# temp instead broke downloads on this box: G:\Temp is on a full drive, so
# yt-dlp died with [Errno 28] No space left on device mid-download.
def _tmpdir(prefix: str, dir: Optional[str] = None) -> str:
    """mkdtemp pinned to ``dir`` (when given) or cache_root() so scratch never
    lands on a full drive. The ``dir`` argument lets a caller pin scratch next
    to its output folder — the HLS clip path needs the temp dir observable to
    the download manager so a cancel can wipe it, which the cache root is not."""
    try:
        from services.settings import cache_root

        if dir:
            os.makedirs(dir, exist_ok=True)
            return tempfile.mkdtemp(prefix=prefix, dir=dir)
        root = cache_root()
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
            return tempfile.mkdtemp(prefix=prefix, dir=str(root))
    except Exception:
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    try:
        return tempfile.mkdtemp(prefix=prefix, dir=dir)
    except Exception:
        # A caller-supplied dir that vanished must not turn staging into a
        # hard failure — the system temp is still better than no scratch.
        return tempfile.mkdtemp(prefix=prefix)
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

import requests
from services import rl_counter
from services import ytdlp_env  # noqa: F401 ÔÇö YTDLP_NO_PLUGINS before yt-dlp import
from services import ytdlp_guard
from services.http_body import body_text
from services.audio_format import AUDIO_ONLY_FORMAT_SPEC, audio_postprocessor
from services import hidden_spawn
from services.ytdlp_ffmpeg import (
    MIN_VALID_OUTPUT_BYTES,
    CancelledError,
    PausedError,  # noqa: F401 — re-exported for download_manager
    _apply_mp4_faststart,
    _atomic_replace,
    _check_pause_cancel,
    _codecs_from_stream_inf,
    _phase_id,
    _resolve_ffmpeg_exe,
    _run_ffmpeg,
    _terminate_ffmpeg_proc,
    _track_ffmpeg_proc,
    _untrack_ffmpeg_proc,
    _verify_output_file,
    ffmpeg_h264_encode_args,
    probe_segment_codec,
    resolve_concat_encoder,
    resolve_video_encoder,
)
from services.ytdlp_guard import (
    YTDLP_EXTRACT_LOCK as _YTDLP_EXTRACT_LOCK,
)
from services.ytdlp_guard import ytdlp_console_logger, ytdlp_js_runtimes

logger = logging.getLogger(__name__)
HLS_SEGMENT_READY_CEILING_SEC = 120.0  # segment stall budget is 90s; 120s means the worker is wedged
HLS_MUX_PROC_CEILING_SEC = 60.0  # all segments fed and stdin closed; ffmpeg must exit inside a minute
HLS_MUX_KILL_REAP_SEC = 5.0  # reap a killed child with a ceiling, never an unbounded wait


class HlsMuxWaitRefused(RuntimeError):
    """A bounded mux wait expired; the mux must fail instead of hanging."""


def _wait_segment_ready(ready: threading.Event, index: int) -> None:
    started = time.monotonic()
    if not ready.wait(HLS_SEGMENT_READY_CEILING_SEC):
        elapsed = time.monotonic() - started
        logger.error(
            "wait_refused: waiter=hls-segment/%s holder=segment-worker "
            "elapsed=%.1fs ceiling=%.1fs",
            index, elapsed, HLS_SEGMENT_READY_CEILING_SEC,
        )
        raise HlsMuxWaitRefused(f"segment {index} never signalled ready after {elapsed:.1f}s")


def _wait_mux_proc(proc) -> int:
    started = time.monotonic()
    try:
        return proc.wait(timeout=HLS_MUX_PROC_CEILING_SEC)
    except sp.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        logger.error(
            "wait_refused: waiter=hls-mux-proc holder=ffmpeg/%s "
            "elapsed=%.1fs ceiling=%.1fs",
            getattr(proc, "pid", "?"), elapsed, HLS_MUX_PROC_CEILING_SEC,
        )
        proc.kill()
        try:
            proc.wait(timeout=HLS_MUX_KILL_REAP_SEC)
        except sp.TimeoutExpired:
            logger.error("hls mux: child %s did not reap after kill", getattr(proc, "pid", "?"))
        raise HlsMuxWaitRefused(f"ffmpeg mux never exited after {elapsed:.1f}s") from exc


# ONE bounded pool per extract race, never a pool PER CALL.
#
# MEASURED 2026-11-10 03:00Z on the live API (pid 57124, py-spy dump): 23 + 22
# + 18 = 63 idle "yt-preview"/"yt-fallback" threads, all `wait (threading.py)`,
# out of 232 total. A per-call ThreadPoolExecutor cannot be reaped by
# `shutdown(wait=False, cancel_futures=True)` once a leg is already RUNNING, and
# a yt-dlp extract can run for minutes after the race deadline - so every
# preview click that lost its race left up to three threads behind. Those
# threads are non-daemon, so they also keep the interpreter (and its :7897
# listener) alive after /api/exit: the process that would not die and made every
# relaunch fail with WinError 10048 for 1932 s.
#
# Sized 2x the legs so one stuck generation cannot starve the next race while
# the ceiling stays a number: 6 + 4 + 4 = 14 threads, whatever the click rate.
_PREVIEW_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="yt-preview")
_EXTRACT_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="yt-extract")
_FALLBACK_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="yt-fallback")


class StaleGooglevideoUrl(RuntimeError):
    """Signed googlevideo URL expired (403/404/410) — re-resolve before retry."""


class GooglevideoTruncatedBody(StaleGooglevideoUrl):
    """googlevideo closed the body early (throttled) — the URL may still be usable.

    Distinct from a genuinely expired URL: ffmpeg's reconnect/bounded-range
    fetch can still recover a throttled URL, but it can never recover an
    expired one. Kept a subclass so session-level fallback logic that matches
    ``StaleGooglevideoUrl`` keeps matching it.
    """


# These constants are also used by ytdlp_ffmpeg and will be kept there
# while re-exported via the shim.

_SEGMENT_CONNECT_TIMEOUT = 15
_SEGMENT_READ_TIMEOUT = 60
_SEGMENT_STALL_SECONDS = 90

_HLS_FORWARD_KEYS = frozenset(
    {
        "format",
        "username",
        "password",
        "cachedir",
        "quiet",
        "no_warnings",
        "cookiefile",
    }
)


class _YtdlpQuietLogger:
    """Capture yt-dlp chatter; surface only at DEBUG.

    One exception, monitoring-only: the subtitles PO-Token policy line. For
    non-default clients yt-dlp reports it via report_warning (→ warning());
    for the default clients it goes through write_debug, which reaches a logger
    only when yt-dlp runs verbose — hence the debug() hook too. Without either,
    a caption regression is invisible: the tracks are discarded and the extract
    still succeeds. Nothing branches on the line.
    """

    def __init__(self) -> None:
        self.lines: list[str] = []

    def debug(self, msg: object) -> None:
        # Default clients get the policy line via write_debug, not warning.
        self._note_policy(msg)

    def info(self, msg: object) -> None:
        pass

    def warning(self, msg: object) -> None:
        self.lines.append(str(msg))
        self._note_policy(msg)

    def error(self, msg: object) -> None:
        self.lines.append(str(msg))
        self._note_policy(msg)

    @staticmethod
    def _note_policy(msg: object) -> None:
        from services.youtube_diag import is_subs_pot_policy_error, record_subs_pot_event

        if is_subs_pot_policy_error(msg):
            logger.warning("SUBS_PO_TOKEN_POLICY observed: %s", msg)
            # Monitor-only: no video-id context exists at this hook (the
            # logger is shared per extract call), so the event records the
            # line itself. record_* never raises.
            record_subs_pot_event("", str(msg), "ytdlp_logger")


# fd-2 redirect is process-wide; concurrent extracts (warm storm + fallback
# race) interleave enter/exit. Without a refcount, a thread that ENTERED while
# another held the redirect saves devnull as its "original" fd and restores
# devnull on exit — permanently poisoning stderr for the whole process (every
# warning/traceback silently vanishes from that point on).
_SILENCE_LOCK = threading.Lock()
_SILENCE_DEPTH = 0
_SILENCE_SAVED_FD: Optional[int] = None


@contextlib.contextmanager
def _silence_stderr():
    """Redirect fd 2 ÔÇö yt-dlp writes ERROR lines past logging hooks."""
    global _SILENCE_DEPTH, _SILENCE_SAVED_FD
    buf = io.StringIO()
    with _SILENCE_LOCK:
        if _SILENCE_DEPTH == 0:
            _SILENCE_SAVED_FD = os.dup(2)
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, 2)
            finally:
                os.close(devnull)
        _SILENCE_DEPTH += 1
    try:
        with contextlib.redirect_stderr(buf):
            old_sys = sys.stderr
            sys.stderr = buf
            try:
                yield buf
            finally:
                sys.stderr = old_sys
    finally:
        with _SILENCE_LOCK:
            _SILENCE_DEPTH -= 1
            if _SILENCE_DEPTH == 0 and _SILENCE_SAVED_FD is not None:
                os.dup2(_SILENCE_SAVED_FD, 2)
                os.close(_SILENCE_SAVED_FD)
                _SILENCE_SAVED_FD = None


# Per-download parallel segment fetchers. 12 saturates consumer lines when
# the CDN throttles per connection (8 was the old floor; >16 rarely helps).
# VODRIP_HLS_SEGMENT_WORKERS overrides for constrained machines.
SEGMENT_DOWNLOAD_WORKERS = int(os.environ.get("VODRIP_HLS_SEGMENT_WORKERS", "12"))

HLS_DOWNLOAD_AHEAD = SEGMENT_DOWNLOAD_WORKERS + 2

HLS_MUX_STALL_SECONDS = 120

HLS_DOWNLOAD_PROGRESS_CAP = 90.0

_EXTRACT_INFO_CACHE: dict[str, tuple[float, dict]] = {}
_EXTRACT_INFLIGHT: dict[str, tuple[threading.Event, dict]] = {}
_EXTRACT_CACHE_LOCK = threading.Lock()
# yt-dlp getpot_wpc registers globally ÔÇö guarded_youtube_dl serializes all YoutubeDL().
_EXTRACT_CACHE_TTL_SEC = 6 * 3600
# Startup warms ~40 VODs; a 32-slot cache evicted those entries mid-wave and
# forced a re-extract on every 2-min channel-rail re-warm (observed storm).
_EXTRACT_CACHE_MAX = 128
# 128 ENTRIES is not a memory bound: a YouTube info dict is ~6 MB (tracemalloc
# on this app, 2026-11-27: two live `yt_dlp/extractor/common.py:1032` objects
# totalled 11.8 MB), so the entry cap alone permits ~768 MB of retained parse
# trees. The live-status poll writes these at ~2/min on a 66-channel app, which
# is why private commit kept climbing. Bound by retained bytes as well:
# oldest-first eviction drops a stale resolve, not work, and live entries inside
# the budget still answer without a re-extract.
_EXTRACT_CACHE_MAX_BYTES = 320 * 1024 * 1024
_EXTRACT_WAIT_SEC = 120
# Stale-while-revalidate window for the extract cache (routers/live.py's
# _LIVE_STATUS_MAX_STALE_SEC pattern, applied to VOD metadata).
#
# The 6h TTL is not a metadata staleness bound — it is the googlevideo
# signature lifetime. Title/duration/publish-date/quality-ladder do not go
# stale at 6h, so a click on a video watched this morning used to pay the full
# InnerTube race again for no reason. Inside TTL..TTL+24h a metadata caller is
# served the cached resolve immediately while ONE shared background re-extract
# refreshes it.
#
# Stream-URL consumers (preview, download) are excluded by construction: only
# callers that opt in with opts["_stale_metadata_ok"] take the stale branch,
# and that flag is set solely by get_video_info, whose VideoInfo payload
# carries no stream URL. Handing a 7h-old googlevideo signature to a player is
# how you get a 403 where a 6h TTL promised freshness.
_EXTRACT_SWR_WINDOW_SEC = 24 * 3600
# key -> the one background re-extract currently covering that key's stale
# serve. _SWR_CLAIMED marks the window between claiming under the lock and the
# actual submit, so two clicks on the same stale entry never stack refreshes.
_EXTRACT_SWR_INFLIGHT: dict[str, Any] = {}
_SWR_CLAIMED = object()

_YOUTUBE_EXTRACT_PARALLEL_SEC = 4.5
_PREVIEW_EXTRACT_RACE_SEC = 5.5  # wall clock — innertube + yt-dlp paths race together
_YOUTUBE_PREVIEW_SOCKET_SEC = 3
_PREVIEW_EXTRACT_WAIT_SEC = 24.0
_PREVIEW_EXTRACT_MAX_WALL_SEC = 8.0
_PREVIEW_EXTRACT_FALLBACK_SEC = (
    24.0  # total wall incl. full yt-dlp retries on cache miss
)
# Delay before a race's yt-dlp branch may enter the process-wide
# guarded_youtube_dl lock. InnerTube wins the race in ~2s in the common case;
# without this gate every extract spawns yt-dlp branches that can't be
# cancelled (threads already inside the lock) and a bulk warm queues hundreds
# of them, stalling the user's preview click for minutes behind the lock.
_PREVIEW_YTDLP_GATE_SEC = 2.5
# Solo window for the slow InnerTube merge in the fallback race before the
# yt-dlp retry chain may join — yt-dlp×2 is the heaviest rate-limit consumer,
# so it only runs when InnerTube clearly isn't landing (long VODs need ~3-6s).
_FALLBACK_YTDLP_GATE_SEC = 6.0

# Definitive unplayable markers (yt-dlp DownloadError text) — retrying these
# just burns the global yt-dlp lock. Fail fast instead of grinding 6+ retries.
_YT_FATAL_MARKERS = (
    "members-only content",
    "join this channel",  # members-only variant: "Join this channel ... to get access"
    "private video",
    "this video has been removed",
    "this video is not available",
    "this video is unavailable",
    "video is unavailable",  # InnerTube playability: deleted/private/geo/members-converted
    "video unavailable",  # WEB client's terse variant of the above
    # LOCALIZED variants. yt-dlp prints its DownloadError in the LOCALE OF THIS
    # MACHINE, and every marker above is English. MEASURED 2026-11-11 on this
    # box: a genuinely deleted video answered
    # `ytdlp:ERROR: [youtube] GrRGS8d_gPU: Este vídeo não está disponível`
    # (24.0 s, four lanes), which matched NO marker - so the row was never
    # dead-marked, stayed `head_mode: unknown` in the warm status forever, and
    # every warm pass and every click re-burned the whole 15-24 s chain.
    # Compared ACCENT-FOLDED (`_fold_error_text`), so "vídeo"/"video" and
    # "disponível"/"disponivel" are one string.
    "este video nao esta disponivel",  # pt-BR / pt-PT
    "este video nao se encontra disponivel",
    "este video no esta disponible",  # es
    "el video no esta disponible",
    "video no disponible",
    "cette video n'est pas disponible",  # fr
    "dieses video ist nicht verfugbar",  # de
)


def _fold_error_text(text: str) -> str:
    """Lowercase + strip accents, so a localized marker matches once."""
    folded = (text or "").lower()
    try:
        import unicodedata

        folded = "".join(
            ch for ch in unicodedata.normalize("NFKD", folded)
            if not unicodedata.combining(ch)
        )
    except Exception as _swallowed:  # noqa: BLE001 - a classifier must never raise
        logger.debug("fold classifier raised, keeping original: %s", _swallowed)
    return folded
# Negative cache for fatal extracts — a members-only row in a channel list gets
# warmed, clicked, and re-clicked; don't re-run the whole chain every time.
_EXTRACT_FATAL_CACHE: dict[str, tuple[float, str]] = {}
_EXTRACT_FATAL_TTL_SEC = 300

# Soft negative cache for bot-gate exhaustion ("Sign in to confirm you're not a
# bot" / race exhausted). During an IP-level challenge every fresh extract
# grinds ~33s and the extra traffic prolongs the gate — fail fast instead.
# keyed like the fatal cache; TTL deliberately short so a lifted gate
# recovers within 2 min without a process restart.
_YT_SOFT_NEG_MARKERS = (
    "sign in to confirm",
    "not a bot",
    # NOT "preview unavailable for this video". That string is VOD.RIP's OWN
    # wrapper for a single failed extract (see `services/yt_gate.py`), not a
    # yt-dlp gate: treating it as a soft negative made the warm dead-skip the
    # video for SIX HOURS and, once imported by `preview/warm.py`, armed the
    # bot-gate pause from ordinary per-video failures. MEASURED 2026-11-22 during
    # the owner's five-channel sweep: 0 "YouTube session snapshot ready" in a
    # 10-minute window while the wave log read
    # `YouTube warm dead-skip <vid> for 6h: YouTube preview unavailable for this
    # video`, so every YouTube click paid the full cold resolve and
    # `session_ready` reached 9 112 ms. A per-video failure is not a gate.
)
_EXTRACT_NEG_CACHE: dict[str, tuple[float, str]] = {}
# Short TTL: transient YouTube bot-gates/rate-limits clear in seconds, but a 120s
# negative hit made healthy videos return instant 404s for two minutes.
_EXTRACT_NEG_TTL_SEC = 30
# A REPEAT exhaustion on the same id is a dead row, not a race. MEASURED
# 2026-11-08 on this box: the warm refresher kept picking three unavailable
# YouTube ids (xcU-KZFptYQ, XH_jXJ4vVKc, -vkmsrFwK4w) and each pass re-burned
# the whole chain — `/api/info/video` answered 404 after 25 385 / 25 616 /
# 25 410 ms, and the log carried `preview_race_exhausted` + then
# `all_fallbacks_exhausted` per id. The 30 s soft TTL only covers back-to-back
# retries; a warm pass is spaced wider than that, so the cost repeated forever.
# So the TTL escalates with strikes — gated ids are excluded from this by the
# same `_pb_kind != "retry"` guard the fatal cache uses, because a bot-gate
# lifts on its own schedule and must not inherit a long stamp.
_EXTRACT_NEG_TTL_OVERRIDE: dict[str, float] = {}
_EXTRACT_NEG_STRIKES: dict[str, int] = {}
_EXTRACT_NEG_STRIKE_TTL_SEC = 180.0
_EXTRACT_NEG_STRIKE_MAX_TTL_SEC = 900.0


def _youtube_soft_neg_error(exc: BaseException) -> bool:
    msg = (str(exc) or "").lower()
    return any(m in msg for m in _YT_SOFT_NEG_MARKERS)


def _should_neg_cache_youtube(exc: BaseException, opts: dict, pb_kind: str) -> bool:
    """Soft-negative cache only for genuinely blocked videos.

    ``pb_kind == "ok"`` means InnerTube's last player probe played the video, so
    the chain collapse was transient (network / IP rate-limit / bot-gate on
    non-InnerTube clients) — stamping "unavailable" would serve 404s for a
    healthy video until the TTL expires.
    """
    return (
        not opts.get("_warm_light")
        and pb_kind != "ok"
        and _youtube_soft_neg_error(exc)
    )


def _escalate_neg_cache(key: str, pb_kind: str) -> None:
    """Lengthen the soft negative TTL when an id exhausts AGAIN.

    Guarded the same way the fatal cache is: `pb_kind == "retry"` IS the
    bot-gate, and a gate lifts on its own schedule — a gated id keeps the 30 s
    TTL. Anything else that exhausts twice on the same id is not made to prove
    itself again on every warm pass: strike 2 → 180 s, doubling to 900 s.

    CALLER MUST HOLD `_EXTRACT_CACHE_LOCK`: the only call site writes the
    negative cache under it, and `threading.Lock` is not reentrant (a nested
    acquisition deadlocked the worker on the first escalated id — 2026-11-08).
    """
    if pb_kind == "retry":
        return
    strikes = _EXTRACT_NEG_STRIKES.get(key, 0) + 1
    _EXTRACT_NEG_STRIKES[key] = strikes
    if strikes >= 2:
        _EXTRACT_NEG_TTL_OVERRIDE[key] = min(
            _EXTRACT_NEG_STRIKE_TTL_SEC * (2 ** (strikes - 2)),
            _EXTRACT_NEG_STRIKE_MAX_TTL_SEC,
        )
    # Bounded: the strike map must not outgrow the negative cache it serves.
    if len(_EXTRACT_NEG_STRIKES) > 512:
        for stale in [k for k in _EXTRACT_NEG_STRIKES if k not in _EXTRACT_NEG_CACHE]:
            _EXTRACT_NEG_STRIKES.pop(stale, None)
            _EXTRACT_NEG_TTL_OVERRIDE.pop(stale, None)


def _neg_cache_ttl(key: str) -> float:
    """Soft-cache TTL for one key: the default, or the escalated strike value."""
    return _EXTRACT_NEG_TTL_OVERRIDE.get(key, _EXTRACT_NEG_TTL_SEC)


def _youtube_fatal_extract_error(exc: BaseException) -> bool:
    msg = _fold_error_text(str(exc) or "")
    return any(m in msg for m in _YT_FATAL_MARKERS)


_PREVIEW_MUX_FAST_SEC = (
    10.0  # unused teaser cap ÔÇö mux uses session trim window
)
_PREVIEW_MUX_FAST_HEIGHT = 480


def preview_fast_only_mode() -> bool:
    """dev:2 — innertube race only; no cookies, POT, browser, or slow extract fallback."""
    return os.environ.get("VODRIP_PREVIEW_FAST_ONLY", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _youtube_manual_auth_configured() -> bool:
    """True when user set cookies file, browser, po_token, or tokens file in Settings."""
    if preview_fast_only_mode():
        return False
    try:
        from deps import settings_mgr

        s = settings_mgr.get()
        path = (getattr(s, "youtube_cookies_file", "") or "").strip()
        if path and Path(path).is_file() and not Path(path).name.startswith("yt_anon_"):
            return True
        if (getattr(s, "youtube_cookies_browser", "") or "").strip():
            return True
        if (getattr(s, "youtube_po_token", "") or "").strip():
            return True
        if (getattr(s, "youtube_tokens_file", "") or "").strip():
            return True
    except Exception:
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    return False


def _youtube_has_user_auth(opts: dict) -> bool:
    """True only for user-configured auth — anonymous bootstrap cookie jar is not manual auth."""
    session = opts.get("_youtube_session")
    if session and getattr(session, "anonymous", False):
        return False
    if opts.get("cookiesfrombrowser"):
        return True
    if _youtube_manual_auth_configured():
        return True
    cookie_path = _youtube_cookie_path(opts)
    if cookie_path and not Path(cookie_path).name.startswith("yt_anon_"):
        return True
    return False


def invalidate_youtube_extract_cache(url: str) -> None:
    """Drop cached extract for *url* so the next resolve can try other clients."""
    from services.youtube_innertube import canonical_youtube_watch_url, extract_video_id

    keys = {(canonical_youtube_watch_url(url) or url)}
    vid = extract_video_id(url)
    if vid:
        keys.add(f"https://www.youtube.com/watch?v={vid}")
    prefixes = tuple(f"{k}|" for k in keys)
    with _EXTRACT_CACHE_LOCK:
        for key in list(_EXTRACT_INFO_CACHE):
            if key.startswith(prefixes):
                _EXTRACT_INFO_CACHE.pop(key, None)


assert invalidate_youtube_extract_cache.__name__ == "invalidate_youtube_extract_cache"


def _extract_cache_key(url: str, opts: dict) -> str:
    from services.youtube_innertube import canonical_youtube_watch_url

    cache_url = canonical_youtube_watch_url(url) or url
    clients = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
    cookie = opts.get("cookiefile") or ""
    if Path(cookie).name.startswith("yt_anon_"):
        # Anonymous bootstrap jars are volatile — every re-bootstrap mints a new
        # tempfile, which would bust both the extract cache and the fatal
        # negative cache. The session bools below already capture anon state.
        cookie = ""
    browser = opts.get("cookiesfrombrowser") or ""
    session = opts.get("_youtube_session")
    sess_key = ""
    if session is not None:
        sess_key = f"{bool(session.visitor_data)}|{bool(session.po_token)}|{bool(session.cookie_header)}"
    return f"{cache_url}|{clients}|{cookie}|{browser}|{sess_key}"


def _youtube_url_from_opts(url: str, opts: dict) -> bool:
    from services.youtube_innertube import extract_video_id

    return extract_video_id(url) is not None


def _youtube_cookie_path(opts: dict) -> Optional[str]:
    path = (opts.get("cookiefile") or "").strip()
    if path and Path(path).is_file():
        return path
    return None


def _try_innertube_info(
    url: str,
    session=None,
    *,
    allow_session_refresh: bool = True,
    preview_fast: bool = False,
) -> Optional[dict]:
    from services.youtube_innertube import innertube_extract_info

    try:
        return innertube_extract_info(
            url,
            session=session,
            allow_session_refresh=allow_session_refresh,
            preview_fast=preview_fast,
        )
    except Exception as exc:
        logger.debug("InnerTube extract error for %s: %s", url, exc)
        return None


# Least bot-gated YouTube player-client ladder, shared by preview and full
# downloads. android is the head: no POT needed, and it exposes a muxed 360p +
# adaptive ladder (measured live on 21.26.364). web_safari is the POT last
# resort for HLS. android_vr is demoted to LEGACY-FALLBACK position — yt-dlp
# dropped it from its default clients in 2026.08.19 and 403s every format at
# 1.65.10 since 2026.08.17, so it must never be the first thing tried; it stays
# last because it still resolves videos the other two cannot.
# (visionos is deliberately absent: it is yt-dlp's new anonymous default, but
# an unsupported name in extractor_args is a hard ExtractorError, and
# requirements.txt only floors yt-dlp at 2025.5.22.)
# yt-dlp queries every listed client sequentially and merges, so a
# hard-walled video pays per-client time before failing (3 clients ~= 14s).
YOUTUBE_LEAST_GATED_PLAYER_CLIENTS = ["android", "web_safari", "android_vr"]


def youtube_preview_ytdl_opts(
    full_url: str,
    cachedir: Optional[Path] = None,
    cookies_file: Optional[str] = None,
    session=None,
) -> dict:
    """Fast YouTube extract profile for preview (HLS ladder, disk cache)."""
    from services.youtube_innertube import extract_video_id
    from services.youtube_session import (
        youtube_session_bootstrap_only,
        youtube_session_from_settings,
        youtube_session_from_values,
        ytdlp_extractor_args,
    )
    from services.ytdlp_cache import _get_cache_dir
    from services.ytdlp_ffmpeg import _find_ffmpeg

    vid = extract_video_id(full_url)
    fast_only = preview_fast_only_mode()
    auto_auth = not fast_only
    if session is None:
        if fast_only:
            session = youtube_session_bootstrap_only(video_id=vid, force=False)
        else:
            try:
                from deps import settings_mgr

                s = settings_mgr.get()
                auto_auth = getattr(s, "youtube_auto_auth", True)
                session = youtube_session_from_values(
                    visitor_data=getattr(s, "youtube_visitor_data", "") or None,
                    po_token=getattr(s, "youtube_po_token", "") or None,
                    cookies_file=cookies_file
                    or getattr(s, "youtube_cookies_file", "")
                    or None,
                    tokens_file=getattr(s, "youtube_tokens_file", "") or None,
                    cookies_from_browser=getattr(s, "youtube_cookies_browser", "")
                    or None,
                    video_id=vid,
                    auto_auth=auto_auth,
                )
            except Exception:
                session = youtube_session_from_settings(video_id=vid)
                auto_auth = True

    extractor_args = ytdlp_extractor_args(session, auto_auth=auto_auth)
    # Preview needs ONE working client fast; full downloads mirror this exact
    # ladder (YOUTUBE_LEAST_GATED_PLAYER_CLIENTS) so a video that previews on
    # this network can also download without the android/web DASH throttle.
    yt_args = dict((extractor_args.get("youtube") or {}))
    yt_args["player_client"] = list(YOUTUBE_LEAST_GATED_PLAYER_CLIENTS)
    extractor_args = dict(extractor_args)
    extractor_args["youtube"] = yt_args
    if fast_only:
        extractor_args = dict(extractor_args)
        yt_args = dict(extractor_args.get("youtube") or {})
        yt_args["fetch_pot"] = ["never"]
        extractor_args["youtube"] = yt_args

    opts: dict = {
        "extractor_args": extractor_args,
        # Sleep between requests to YouTube to avoid burst detection / rate limits.
        "sleep_interval": 0.5,  # base seconds
        "sleep_interval_requests": 1,  # sleep every 1 request
        "extractor_retries": 5,  # retry 5x on extractor errors with backoff
        "cachedir": str(cachedir or _get_cache_dir()),
        "_youtube_session": session,
        "socket_timeout": _YOUTUBE_PREVIEW_SOCKET_SEC,
        "_preview_fast": True,
    }
    if fast_only:
        opts["_preview_fast_only"] = True
    from services.youtube_session import apply_ytdlp_cookie_opts

    apply_ytdlp_cookie_opts(
        opts, session, auto_auth=auto_auth, cookies_file=cookies_file
    )
    found = _find_ffmpeg()
    if found:
        opts["ffmpeg_location"] = found
    opts["js_runtimes"] = ytdlp_js_runtimes()
    return opts


def _youtube_info_has_hls(info: dict) -> bool:
    """Preview needs m3u8 ladder ÔÇö progressive-only yt-dlp hits must not be cached."""
    for fmt in info.get("formats") or []:
        if not fmt.get("url"):
            continue
        fid = (fmt.get("format_id") or "").lower()
        if fid == "hls-master":
            return True
        if fmt.get("protocol") in ("m3u8", "m3u8_native", "m3u8_ffmpeg"):
            return True
    return False


def _youtube_info_use_clip_path(info: dict) -> bool:
    """Route YouTube through clip downloader (HLS or InnerTube direct googlevideo URLs)."""
    if _youtube_info_has_hls(info):
        return True
    return any(
        int(f.get("height") or 0) > 0
        and (f.get("protocol") or "").lower() in ("https", "http")
        for f in info.get("formats") or []
        if f.get("url")
    )


def _is_webm_video_format(fmt: dict) -> bool:
    url = (fmt.get("url") or "").lower()
    if "mime=video%2fwebm" in url or "mime=video/webm" in url:
        return True
    vc = (fmt.get("vcodec") or "").lower()
    return vc.startswith("vp9") or vc.startswith("av01")


def _pick_format_by_height(formats: list, prefer_height: int) -> dict:
    with_h = [f for f in formats if int(f.get("height") or 0) > 0]
    if not with_h:
        raise RuntimeError("No video formats with height")
    exact = [f for f in with_h if int(f["height"]) == prefer_height]
    if exact:
        return max(exact, key=lambda f: f.get("tbr") or 0)
    at_or_below = [f for f in with_h if int(f["height"]) <= prefer_height]
    if at_or_below:
        return max(at_or_below, key=lambda f: int(f["height"]))
    return min(with_h, key=lambda f: int(f["height"]))


def _pick_youtube_clip_video_format(formats: list, prefer_height: int) -> dict:
    """Pick video for trimmed download ÔÇö prefer muxed MP4, then h264 DASH at height."""
    candidates = [f for f in formats if f.get("url") and int(f.get("height") or 0) > 0]
    if not candidates:
        raise RuntimeError("No video formats with height")
    at_height = [f for f in candidates if int(f["height"]) == prefer_height]
    if at_height:
        muxed = [f for f in at_height if _is_muxed_progressive(f)]
        if muxed:
            return max(muxed, key=lambda f: f.get("tbr") or 0)
        mp4 = [f for f in at_height if not _is_webm_video_format(f)]
        if mp4:
            return max(mp4, key=lambda f: f.get("tbr") or 0)
        return max(at_height, key=lambda f: f.get("tbr") or 0)
    return _pick_format_by_height(candidates, prefer_height)


def _youtube_format_playable(fmt: dict) -> bool:
    if not fmt.get("url"):
        return False
    fid = (fmt.get("format_id") or "").lower()
    if fid == "hls-master":
        return True
    if fid == "abr-muxed":
        return False
    proto = (fmt.get("protocol") or "").lower()
    if proto in ("m3u8", "m3u8_native", "m3u8_ffmpeg"):
        return True
    if proto not in ("https", "http"):
        return False
    if int(fmt.get("height") or 0) > 0:
        return True
    return fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") not in (
        None,
        "none",
    )


def _youtube_info_playable(info: dict) -> bool:
    """HLS, muxed ABR, or direct progressive URL."""
    if _youtube_info_has_hls(info):
        return True
    return any(_youtube_format_playable(f) for f in info.get("formats") or [])


def _youtube_cache_ok(url: str, opts: dict, info: dict) -> bool:
    if not _youtube_url_from_opts(url, opts):
        return True
    return _youtube_info_playable(info)


def _try_innertube_info_retry(
    url: str,
    attempts: int = 1,
    session=None,
    *,
    allow_session_refresh: bool = True,
) -> Optional[dict]:
    """InnerTube multi-client chain ÔÇö one pass; outer extract loop handles retries."""
    for i in range(attempts):
        info = _try_innertube_info(
            url,
            session=session,
            allow_session_refresh=allow_session_refresh,
        )
        if info and _youtube_info_playable(info):
            return info
        if i + 1 < attempts:
            time.sleep(0.12 * (i + 1))
    return None


def _bare_ytdlp_opts(opts: dict) -> dict:
    """Strip all cookie/session auth ÔÇö last-resort yt-dlp pass."""
    return {
        k: v
        for k, v in opts.items()
        if k not in ("cookiefile", "cookiesfrombrowser", "_youtube_session")
    }


def _merge_fresh_youtube_session(opts: dict, url: str) -> dict:
    """Soft anonymous refresh — bootstrap new visitor cookies, no settings cookies_file."""
    from services.youtube_innertube import extract_video_id
    from services.youtube_session import (
        apply_ytdlp_cookie_opts,
        youtube_session_bootstrap_only,
        ytdlp_extractor_args,
    )

    vid = extract_video_id(url)
    fresh = youtube_session_bootstrap_only(video_id=vid, force=True)
    merged = dict(opts)
    merged["_youtube_session"] = fresh
    merged["extractor_args"] = ytdlp_extractor_args(fresh, auto_auth=False)
    merged.pop("cookiefile", None)
    merged.pop("cookiesfrombrowser", None)
    apply_ytdlp_cookie_opts(merged, fresh, auto_auth=False, cookies_file=None)
    return merged


def _reasons_detail(reasons: Optional[list[str]]) -> str:
    """One log-safe line naming WHY each lane lost (deduped, capped).

    `preview_race_exhausted` and `all_fallbacks_exhausted` used to carry a wall
    time only, so a removed video and a bot gate read the same. Measured
    2026-11-10 on GrRGS8d_gPU (oEmbed 404, nine InnerTube clients answering
    "This video is unavailable"): the cause was invisible until a DEBUG capture,
    and yt-dlp answers in the box's locale, so the reason text is the evidence.
    """
    if not reasons:
        return "lanes=none-recorded"
    seen: list[str] = []
    for r in reasons:
        if r not in seen:
            seen.append(r)
    return "lanes=" + " | ".join(seen[:6])


def _youtube_extract_preview_race(
    url: str,
    opts: dict,
    reasons: Optional[list[str]] = None,
    *,
    interactive: bool = True,
    # MEASURED 2026-11-20: the ladder this holds for lands at 10-14 s, so a
    # longer grace buys the click nothing and costs it the frame. 0.8 s still
    # lets a genuinely fast ladder win.
    single_rung_grace_sec: float = 0.5,
) -> Optional[dict]:
    """Preview SLA: race InnerTube + yt-dlp (cookies + bare) — first playable wins.

    ``reasons`` is an OUT list: every lane that lost appends one short line
    (`lane:text`). It exists because `preview_race_exhausted` used to end with
    only a wall time, so a genuinely removed video and a bot gate were the same
    log line — measured 2026-11-10, GrRGS8d_gPU (oEmbed 404, nine InnerTube
    clients answering "This video is unavailable") cost 24 031 ms per attempt
    and was retried seven times in seven hours because nothing recorded WHY.
    """
    from services.youtube_diag import log_extract_ok
    from services.youtube_innertube import extract_video_id

    if reasons is None:
        reasons = []
    vid = extract_video_id(url) or url[:32]
    yt_session = opts.get("_youtube_session")
    sock = min(int(opts.get("socket_timeout") or 10), _YOUTUBE_PREVIEW_SOCKET_SEC)
    cookie_opts = {**opts, "socket_timeout": sock}
    bare_opts = {**_bare_ytdlp_opts(opts), "socket_timeout": sock}

    # A bare (cookie-less) extract answers the bot-gated ladder: it is usually
    # the FASTEST lane and it returns ONE muxed 360 rung. Letting it win while
    # the authenticated lanes are still working is why a signed-in jar still
    # produced 360p-only YouTube previews — measured 2026-10-21 through the Vite
    # proxy: extract_source=ytdlp_bare, kind=progressive, variant_heights=[360],
    # while the same cookies produced a 2160p, 4-audio-only ladder through the
    # guarded seam. "First playable wins" is the right SLA, but a single-rung
    # bare answer is not "better" than an authenticated one still in flight, so
    # with cookies present it is kept as a FALLBACK: returned when every other
    # lane fails or the race runs out, never as an early winner.
    has_cookies = bool(opts.get("cookiefile") or opts.get("cookiesfrombrowser"))
    bare_fallback: Optional[dict] = None
    # When the single-rung answer arrived. A person's click may hold it for
    # `single_rung_grace_sec` and no longer (see `_grace_release`).
    held_at: Optional[float] = None

    def _distinct_heights(info: dict) -> int:
        try:
            return len({int(f.get("height") or 0) for f in (info.get("formats") or [])} - {0})
        except Exception:  # noqa: BLE001 - an odd format list is not a failure
            return 0

    def _wins(info: dict, src: str, *, last_lane: bool) -> bool:
        """Would this result win, or is it only the fallback for now?"""
        nonlocal bare_fallback
        # An InnerTube answer is built HERE: no PO token, no `n=` signature. The
        # yt-dlp lane mints `c=WEB&n=...` and serves 206; the unsigned one 403s
        # for the same video (measured 2026-10-31 - and a 403 winner CANCELS the
        # yt-dlp lane through `pending.clear()`, so the click resolves in ~600 ms
        # and then never paints: NO MEDIA, one 403 in the log). So the answer is
        # PROVEN before it is allowed to win, and a REFUSED one is dropped: it
        # is not held as a fallback, because handing it back after the race
        # spent its whole budget trades "no preview" for a spinner that never
        # paints, and the caller cannot tell the two apart.
        #
        # The proof runs INSIDE the lane (`_inn`), never here: this function is
        # called from the single loop that consumes the finish order, and a
        # 1.5 s probe here would delay a yt-dlp winner that had already landed.
        if src.startswith("innertube") and info.get("_preview_serves") is False:
            logger.info(
                "preview race %s/%s: unsigned URL was REFUSED by the CDN - discarded",
                vid,
                src,
            )
            return False
        if not has_cookies or _distinct_heights(info) >= 2:
            return True
        if last_lane:
            return True
        # A single-rung answer from ANY lane is the gated ladder, not a
        # quality choice. InnerTube answers it too: measured 2026-10-21 a cold
        # click won with extract_source=innertube_slow and variant_heights=[360]
        # while the authenticated lanes were still working. The same rule as
        # the bare lane applies — hold it, keep waiting, return it only if
        # nothing better lands.
        nonlocal held_at
        bare_fallback = info
        if held_at is None:
            held_at = time.monotonic()
        return False

    def _grace_release() -> bool:
        """Should a held single-rung answer win NOW?

        MEASURED 2026-11-20 on the owner's larokashi clicks: a proven muxed 360
        answer was in hand at 2.0 s and the session was created in 372 ms, yet
        the picture only came at 35.9 s - the click was paying for a quality
        ladder the person had not asked for yet. The first frame is the
        preview's job (this file's own measurement: a muxed 360 answers in
        1.4-1.5 s); the ladder stays reachable through the quality menu. So an
        INTERACTIVE click holds a single-rung answer only for a short grace and
        then paints. A background warm keeps the old rule (hold until the race
        ends) - nothing is waiting on it, and the ladder is what it is for.
        """
        if not interactive or bare_fallback is None or held_at is None:
            return False
        if not bool((bare_fallback or {}).get("_preview_serves")):
            # An UNPROVEN URL is how a 403 winner cancels the lane and the
            # player never paints: only a proven answer may be released.
            return False
        return (time.monotonic() - held_at) >= single_rung_grace_sec

    def _inn() -> Optional[dict]:
        info = _try_innertube_info(
            url,
            session=yt_session,
            allow_session_refresh=False,
            preview_fast=True,
        )
        if info:
            # The proof belongs to the LANE: it runs here, in parallel with the
            # yt-dlp lanes, and the verdict travels with the answer.
            from services.youtube_innertube import anon_answer_serves_bytes

            info["_preview_serves"] = anon_answer_serves_bytes(info)
        return info

    # Set once the race has a winner (or ends) — gated yt-dlp branches bail out
    # before taking the global lock instead of running orphaned for minutes.
    settled = threading.Event()

    def _ydl(ytdl_opts: dict) -> Optional[dict]:
        if settled.wait(_PREVIEW_YTDLP_GATE_SEC):
            return None
        return _extract_hls_info_quiet(url, ytdl_opts, reasons)

    tasks: list[tuple[object, str]] = [
        (_inn, "innertube_race"),
        (lambda: _ydl(cookie_opts), "ytdlp_cookies"),
        (lambda: _ydl(bare_opts), "ytdlp_bare"),
    ]

    winner: Optional[dict] = None
    source = ""
    fatal: Optional[BaseException] = None
    pool = _PREVIEW_POOL
    pending: set = set()
    try:
        futures = {pool.submit(fn): src for fn, src in tasks}
        deadline = time.monotonic() + _PREVIEW_EXTRACT_RACE_SEC
        pending = set(futures.keys())
        while pending and time.monotonic() < deadline:
            done, pending = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for fut in done:
                try:
                    info = fut.result()
                except Exception as exc:
                    if _youtube_fatal_extract_error(exc):
                        fatal = exc
                        pending.clear()
                        break
                    reasons.append(f"{futures[fut]}:{str(exc)[:120]}")
                    logger.debug("preview race %s %s: %s", vid, futures[fut], exc)
                    continue
                if info and _youtube_info_playable(info):
                    if not _wins(info, futures[fut], last_lane=not pending):
                        reasons.append(f"{futures[fut]}:single-rung-held")
                        logger.debug(
                            "preview race %s/%s: single-rung held as fallback (cookies present)", vid, futures[fut]
                        )
                        continue
                    winner = info
                    source = futures[fut]
                    pending.clear()
                    break
                reasons.append(f"{futures[fut]}:{'unplayable' if info else 'no-info'}")
            if winner or fatal:
                break
            if _grace_release():
                winner = bare_fallback
                winner["_preview_partial"] = True
                source = "single_rung_grace"
                break
        # long VOD yt-dlp often lands just after race deadline — brief grace
        if not winner and not fatal and pending:
            grace_deadline = time.monotonic() + min(
                6.0,
                max(0.0, _PREVIEW_EXTRACT_MAX_WALL_SEC - _PREVIEW_EXTRACT_RACE_SEC)
                + 2.0,
            )
            while pending and time.monotonic() < grace_deadline:
                done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in done:
                    try:
                        info = fut.result()
                    except Exception as exc:
                        if _youtube_fatal_extract_error(exc):
                            fatal = exc
                            pending.clear()
                            break
                        reasons.append(f"{futures[fut]}:{str(exc)[:120]}")
                        logger.debug(
                            "preview race grace %s %s: %s", vid, futures[fut], exc
                        )
                        continue
                    if info and _youtube_info_playable(info):
                        if not _wins(info, futures[fut], last_lane=not pending):
                            reasons.append(f"{futures[fut]}:single-rung-held")
                            logger.debug(
                                "preview race grace %s/%s: single-rung held as fallback (cookies present)", vid, futures[fut],
                            )
                            continue
                        winner = info
                        source = futures[fut]
                        pending.clear()
                        break
                if winner or fatal:
                    break
                if _grace_release():
                    winner = bare_fallback
                    winner["_preview_partial"] = True
                    source = "single_rung_grace"
                    break
    finally:
        settled.set()
    if not winner and fatal is None:
        # A lane still in flight at the deadline is NOT a lane that answered
        # nothing: it is the difference between "yt-dlp said the video is gone"
        # and "yt-dlp never finished", and the two need different fixes.
        for fut in pending:
            reasons.append(f"{futures.get(fut, 'lane')}:pending")
        # The locale-independent half of the answer: our InnerTube probes speak
        # English while yt-dlp answers in the box's locale ("Este vídeo não está
        # disponível", measured 2026-11-10), so the verdict kind is the only
        # field that compares across lanes.
        from services.youtube_innertube import innertube_playability_verdict

        _kd, _st, _rs = innertube_playability_verdict(vid) or ("", "", "")
        if _kd:
            reasons.append(f"innertube:{_kd}:{_st}:{(_rs or '')[:80]}")
    if winner:
        log_extract_ok(vid, source, winner, yt_session)
        return winner
    if bare_fallback is not None:
        # Nothing authenticated landed inside the race budget. The bare ladder
        # is still playable (one 360 rung), so a click gets a picture rather
        # than a spinner — the same answer the race used to give instantly.
        log_extract_ok(vid, "ytdlp_bare_fallback", bare_fallback, yt_session)
        return bare_fallback
    if fatal is not None:
        raise fatal
    return None


def _youtube_extract_parallel_fast(
    url: str,
    opts: dict,
    yt_session,
    vid: str,
    reasons: Optional[list[str]] = None,
) -> Optional[dict]:
    """Race InnerTube vs yt-dlp+cookies ÔÇö first playable within ~4.5s wins (preview SLA)."""
    from services.youtube_diag import log_extract_ok

    cookie_opts = dict(opts)
    cookie_opts["socket_timeout"] = min(
        int(cookie_opts.get("socket_timeout") or 10),
        _YOUTUBE_PREVIEW_SOCKET_SEC,
    )

    def _inn() -> Optional[dict]:
        info = _try_innertube_info_retry(
            url,
            session=yt_session,
            allow_session_refresh=False,
        )
        if info:
            # Same rule as `_youtube_extract_preview_race`: an unsigned
            # InnerTube answer must be PROVEN before it can pre-empt the yt-dlp
            # lane, and the proof is paid in this lane, not in the loop.
            from services.youtube_innertube import anon_answer_serves_bytes

            info["_preview_serves"] = anon_answer_serves_bytes(info)
        return info

    # See _youtube_extract_preview_race — gated so an InnerTube win cancels the
    # yt-dlp branch before it takes the process-wide guarded_youtube_dl lock.
    settled = threading.Event()

    def _ydl() -> Optional[dict]:
        if settled.wait(_PREVIEW_YTDLP_GATE_SEC):
            return None
        return _extract_hls_info_quiet(url, cookie_opts, reasons)

    winner: Optional[dict] = None
    source = ""
    fatal: Optional[BaseException] = None
    pool = _EXTRACT_POOL
    try:
        futures = {
            pool.submit(_inn): "innertube_pass",
            pool.submit(_ydl): "ytdlp_cookies",
        }
        deadline = time.monotonic() + _YOUTUBE_EXTRACT_PARALLEL_SEC
        pending = set(futures.keys())
        while pending and time.monotonic() < deadline:
            done, pending = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for fut in done:
                try:
                    info = fut.result()
                except Exception as exc:
                    if _youtube_fatal_extract_error(exc):
                        fatal = exc
                        pending.clear()
                        break
                    reasons.append(f"{futures[fut]}:{str(exc)[:120]}")
                    logger.debug(
                        "parallel extract %s failed %s: %s", vid, futures[fut], exc
                    )
                    continue
                if info and _youtube_info_playable(info):
                    if futures[fut].startswith("innertube") and not info.get("_preview_serves"):
                        reasons.append(f"{futures[fut]}:unsigned-refused")
                        logger.info(
                            "parallel extract %s/%s: unsigned URL does not serve - ignored",
                            vid,
                            futures[fut],
                        )
                        continue
                    winner = info
                    source = futures[fut]
                    break
                reasons.append(f"{futures[fut]}:{'unplayable' if info else 'no-info'}")
            if winner or fatal:
                break
    finally:
        settled.set()
    if not winner and fatal is None and reasons is not None:
        for fut in pending:
            reasons.append(f"{futures.get(fut, 'lane')}:pending")
    if winner:
        log_extract_ok(vid, source, winner, yt_session)
        return winner
    if fatal is not None:
        raise fatal
    return None


def _youtube_extract_pass(
    url: str, opts: dict, reasons: Optional[list[str]] = None
) -> Optional[dict]:
    from services.youtube_diag import log_extract_ok
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(url) or url[:32]
    if opts.get("_preview_fast"):
        started = time.monotonic()
        info = _youtube_extract_preview_race(
            url,
            opts,
            reasons,
            interactive=bool(opts.get("_interactive_click", True)),
        )
        if info:
            return info
        # ONE race per click, not two. The anon re-race below used to run
        # unconditionally, so a click that met the bot wall paid the full race
        # budget TWICE - measured 2026-10-20 on the live app: a YouTube click
        # answered 503 after 28.4 s, which is 5.5 s race + grace, twice. If the
        # first race already spent its whole budget the network/YouTube is the
        # problem and a second identical race only makes the owner wait longer
        # for the same answer. A race that failed FAST (a definitive answer, or
        # a wall it hit immediately) still gets the anon retry, which is what it
        # is for.
        spent = time.monotonic() - started
        if spent >= _PREVIEW_EXTRACT_RACE_SEC and _youtube_manual_auth_configured():
            return None
        if _youtube_manual_auth_configured():
            anon_opts = _merge_fresh_youtube_session(_bare_ytdlp_opts(opts), url)
            info = _youtube_extract_preview_race(
                url,
                anon_opts,
                reasons,
                interactive=bool(opts.get("_interactive_click", True)),
            )
            if info:
                return info
        return None

    yt_session = opts.get("_youtube_session")
    has_auth = _youtube_has_user_auth(opts)
    bare_opts = _bare_ytdlp_opts(opts)

    # Anonymous: race InnerTube vs yt-dlp+cookies (~4.5s), then bare last resort.
    if not has_auth:
        info = _youtube_extract_parallel_fast(url, opts, yt_session, vid, reasons)
        if info:
            return info
        if opts.get("_preview_fast"):
            return None
        info = _extract_hls_info_quiet(url, bare_opts, reasons)
        if info and _youtube_info_playable(info):
            log_extract_ok(vid, "ytdlp_bare", info, yt_session)
        return info

    if _youtube_cookie_path(opts) or opts.get("cookiesfrombrowser"):
        info = _extract_hls_info_quiet(url, opts, reasons)
        if info and _youtube_info_playable(info):
            log_extract_ok(vid, "ytdlp_cookies", info, yt_session)
            return info
    info = _try_innertube_info_retry(url, session=yt_session)
    if info and _youtube_info_playable(info):
        log_extract_ok(vid, "innertube_pass", info, yt_session)
        return info
    # stale youtube_cookies_file blocks all clients — retry anon fast path once
    if has_auth and _youtube_manual_auth_configured():
        from services.youtube_diag import log_extract_fail

        log_extract_fail(
            vid, "auth_fallback_anon", yt_session, detail="manual cookies exhausted"
        )
        anon_opts = _merge_fresh_youtube_session(_bare_ytdlp_opts(opts), url)
        anon_session = anon_opts.get("_youtube_session")
        info = _youtube_extract_parallel_fast(url, anon_opts, anon_session, vid, reasons)
        if info:
            return info
    info = _extract_hls_info_quiet(url, bare_opts, reasons)
    if info and _youtube_info_playable(info):
        log_extract_ok(vid, "ytdlp_bare", info, yt_session)
    return info


def _youtube_extract_with_retries(
    url: str, opts: dict, attempts: int = 3, reasons: Optional[list[str]] = None
) -> dict:
    if reasons is None:
        reasons = []
    working = dict(opts)
    has_auth = _youtube_has_user_auth(working)
    max_attempts = attempts if has_auth else 2
    last_err: Optional[BaseException] = None
    refreshed = False
    for i in range(max_attempts):
        try:
            info = _youtube_extract_pass(url, working, reasons)
            if info and _youtube_info_playable(info):
                return info
        except Exception as exc:
            if _youtube_fatal_extract_error(exc):
                raise
            last_err = exc
        if i + 1 < max_attempts:
            if not has_auth and not refreshed:
                from services.youtube_session import invalidate_anonymous_session

                invalidate_anonymous_session()
                working = _merge_fresh_youtube_session(working, url)
                refreshed = True
            else:
                time.sleep(0.2 * (i + 1))
    if last_err is not None:
        raise last_err
    from services.youtube_diag import log_extract_fail
    from services.youtube_innertube import extract_video_id

    log_extract_fail(
        extract_video_id(url) or "?",
        "all_fallbacks_exhausted",
        working.get("_youtube_session"),
        final=True,
        detail=_reasons_detail(reasons),
    )
    # Same contract as the race raise below: the lanes are the only place the
    # cause exists, and every classifier downstream reads the exception TEXT.
    raise RuntimeError(
        "YouTube preview unavailable for this video: " + _reasons_detail(reasons)
    )


def _youtube_extract_preview_with_retries(url: str, opts: dict) -> dict:
    """Preview SLA: parallel race, one fresh-session retry, then full extract fallback."""
    t0 = time.monotonic()
    reasons: list[str] = []
    attempts: list[dict] = [opts]
    from services.youtube_innertube import (
        extract_video_id as _evid,
        innertube_playability_verdict,
    )

    vid0 = _evid(url)
    if _youtube_manual_auth_configured():
        attempts.append(_merge_fresh_youtube_session(_bare_ytdlp_opts(opts), url))
    elif not _youtube_has_user_auth(opts):
        from services.youtube_session import invalidate_anonymous_session

        invalidate_anonymous_session()
        attempts.append(_merge_fresh_youtube_session(dict(opts), url))

    for i, attempt_opts in enumerate(attempts):
        if time.monotonic() - t0 > _PREVIEW_EXTRACT_MAX_WALL_SEC:
            break
        info = _youtube_extract_pass(url, attempt_opts, reasons)
        if info and _youtube_info_playable(info):
            return info
        # InnerTube's definitive verdict (deleted/private/members/age/region)
        # — skip the remaining passes and the 30s yt-dlp fallback grind.
        # Soft verdicts (bot/consent gates) fall through to the ladder.
        #
        # Use the FRESH, kind-validated reader -- never
        # innertube_last_playability. That one has no age limit and
        # _record_playability never downgrades a stored fatal, so ONE transient
        # bot-gated probe ("a bot-gated WEB probe reports 'Video unavailable'
        # while ANDROID plays the same video") branded the video for the life of
        # the process. Measured 2026-10-12: jNQXAC9IVRw -- on YouTube since 2005
        # -- returned 404 "This video is unavailable." after 27,499 ms, and the
        # client treats "unavailable" as permanent, so it never retried.
        # innertube_playability_verdict exists for exactly this ("A caller that
        # turns this into a user-facing status code must not be handed a guess").
        # NOTE: its tuple order is (kind, status, reason), not the unsafe
        # reader's (status, reason, kind).
        _kd, _st, _rs = innertube_playability_verdict(vid0) or ("", "", "")
        if _kd == "fatal":
            raise RuntimeError(_rs or "This video is unavailable")
        if i + 1 < len(attempts):
            remaining = _PREVIEW_EXTRACT_MAX_WALL_SEC - (time.monotonic() - t0)
            if remaining < 1.0:
                break

    # long VODs miss the 8s fast race — fall back to full InnerTube merge + yt-dlp
    if not preview_fast_only_mode():
        deadline = t0 + _PREVIEW_EXTRACT_FALLBACK_SEC
        if time.monotonic() < deadline:
            slow_opts = dict(opts)
            slow_opts.pop("_preview_fast", None)
            slow_opts["socket_timeout"] = max(
                int(slow_opts.get("socket_timeout") or _YOUTUBE_PREVIEW_SOCKET_SEC),
                10,
            )
            yt_session = slow_opts.get("_youtube_session")
            from services.youtube_innertube import extract_video_id

            vid = extract_video_id(url)
            if (
                vid
                and yt_session is not None
                and not getattr(yt_session, "po_token", None)
            ):
                from services.youtube_session import resolve_video_po_token

                auto_po = resolve_video_po_token(vid)
                if auto_po:
                    from services.youtube_session import YouTubeSession

                    yt_session = YouTubeSession(
                        visitor_data=yt_session.visitor_data,
                        po_token=auto_po,
                        cookie_header=yt_session.cookie_header,
                        cookies_from_browser=yt_session.cookies_from_browser,
                        anonymous=yt_session.anonymous,
                        cookie_file=yt_session.cookie_file,
                        http_session=yt_session.http_session,
                    )
                    slow_opts["_youtube_session"] = yt_session
            if not _youtube_cookie_path(slow_opts) and not slow_opts.get(
                "cookiesfrombrowser"
            ):
                from services.youtube_auth import find_fresh_cookie_cache

                cached_cookie = find_fresh_cookie_cache()
                if cached_cookie:
                    slow_opts["cookiefile"] = cached_cookie
            # Staggered race: slow InnerTube merge runs solo first; the yt-dlp
            # retry chain (heaviest on YouTube rate limits) only joins if
            # InnerTube hasn't won within the gate window. First playable
            # result wins; the loser is settled/cancelled.
            from services.youtube_diag import log_extract_ok

            settled = threading.Event()

            def _slow_inn() -> Optional[dict]:
                return _try_innertube_info(
                    url,
                    session=yt_session,
                    allow_session_refresh=True,
                    preview_fast=False,
                )

            def _slow_ydl() -> Optional[dict]:
                if settled.wait(_FALLBACK_YTDLP_GATE_SEC):
                    return None
                return _youtube_extract_with_retries(
                    url, slow_opts, attempts=2, reasons=reasons
                )

            pool = _FALLBACK_POOL
            try:
                futures = {
                    pool.submit(_slow_inn): "innertube_slow",
                    pool.submit(_slow_ydl): "ytdlp_slow",
                }
                pending = set(futures.keys())
                while pending and time.monotonic() < deadline:
                    done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for fut in done:
                        try:
                            info = fut.result()
                        except Exception as exc:
                            if _youtube_fatal_extract_error(exc):
                                raise
                            logger.debug(
                                "preview fallback %s %s: %s",
                                futures[fut],
                                url[:60],
                                exc,
                            )
                            continue
                        if info and _youtube_info_playable(info):
                            log_extract_ok(
                                extract_video_id(url) or "?",
                                futures[fut],
                                info,
                                yt_session,
                            )
                            return info
            finally:
                settled.set()

    from services.youtube_diag import log_extract_fail
    from services.youtube_innertube import extract_video_id

    log_extract_fail(
        extract_video_id(url) or "?",
        "preview_race_exhausted",
        opts.get("_youtube_session"),
        final=True,
        detail=f"wall_ms={int((time.monotonic() - t0) * 1000)} {_reasons_detail(reasons)}",
    )
    # THE LANES ARE THE ONLY PLACE THE CAUSE EXISTS. A BARE message made every
    # refusal look like a transient ("Preview failed - try again"), and the
    # resolver's single writer therefore could not tell an age gate from a bot
    # gate from a removed row. MEASURED 2026-11-14 on 9Lf_n7Lc5O8: yt-dlp
    # answered `Sign in to confirm your age` and InnerTube `LOGIN_REQUIRED`, yet
    # the only text that reached `vod_availability.is_terminal_gone` was
    # "YouTube preview unavailable for this video" -> not terminal -> the row
    # re-resolved for 15-25 s on every click, forever. Carrying the lanes keeps
    # the same exception type for every existing caller while letting the
    # classifiers (which read the TEXT) see what actually refused.
    raise RuntimeError(
        "YouTube preview unavailable for this video: " + _reasons_detail(reasons)
    )


assert (
    _youtube_format_playable(
        {
            "format_id": "hls-master",
            "url": "https://x/master.m3u8",
            "protocol": "m3u8_native",
        }
    )
    is True
)
assert _PREVIEW_EXTRACT_RACE_SEC <= _PREVIEW_EXTRACT_MAX_WALL_SEC
assert _FALLBACK_YTDLP_GATE_SEC >= _PREVIEW_YTDLP_GATE_SEC  # yt-dlp joins slower in the fallback race
assert _PREVIEW_EXTRACT_FALLBACK_SEC >= _PREVIEW_EXTRACT_WAIT_SEC
assert preview_fast_only_mode.__name__ == "preview_fast_only_mode"
assert _youtube_extract_preview_race.__name__ == "_youtube_extract_preview_race"


def _extract_swr_refresh(key: str, url: str, opts: dict) -> None:
    """Background re-extract behind a stale metadata serve.

    Re-enters ``cached_extract_info`` WITHOUT the stale opt-in, so the refresh
    goes through the normal single-flight leader path: a click that arrived
    meanwhile and is already re-extracting becomes this refresh's leader, and
    the entry is written once by whoever wins. Failures are logged only — the
    stale entry stays and the next caller retries (or pays the cold path).
    """
    fresh_opts = {k: v for k, v in opts.items() if k != "_stale_metadata_ok"}
    try:
        cached_extract_info(url, fresh_opts)
    except Exception as exc:
        logger.debug("extract SWR refresh failed for %s: %s", url[:60], exc)
    finally:
        with _EXTRACT_CACHE_LOCK:
            _EXTRACT_SWR_INFLIGHT.pop(key, None)


def _submit_extract_swr_refresh(key: str, url: str, opts: dict) -> None:
    """Hand the claimed refresh to INFO_EXECUTOR (caller released the lock).

    The claim is taken by the serving caller under ``_EXTRACT_CACHE_LOCK``, so
    concurrent clicks on the same stale entry cannot stack refreshes. A submit
    rejection releases the claim and leaves the caller with its stale payload —
    a lost refresh costs one more cold click, never a wrong answer.
    """
    from deps import INFO_EXECUTOR

    try:
        INFO_EXECUTOR.submit(_extract_swr_refresh, key, url, opts)
    except Exception:
        with _EXTRACT_CACHE_LOCK:
            _EXTRACT_SWR_INFLIGHT.pop(key, None)
        logger.debug("extract SWR submit rejected for %s", url[:60], exc_info=True)


def _cache_prune_bounded(cache: dict, *, now: float, ttl: float) -> None:
    """Drop expired keys, then oldest-first until below the shared cap.

    The fatal/negative caches below are keyed per failing URL and their ONLY
    eviction was a lazy pop when the SAME key was looked up again — a video
    that failed once and was never retried stayed for the process lifetime
    (audit 2026-11-01, P2). Caller holds ``_EXTRACT_CACHE_LOCK``.
    """
    for k, (t, _v) in list(cache.items()):
        if now - t >= ttl:
            cache.pop(k, None)
    while len(cache) >= _EXTRACT_CACHE_MAX:
        cache.pop(min(cache, key=lambda k: cache[k][0]), None)


def _extract_info_retained_bytes(info: dict) -> int:
    """Shallow-but-dominant byte estimate of a cached yt-dlp info dict.

    `formats` and their long signed URLs are nearly all of the retained size;
    walking the top level plus one level of formats costs a few thousand
    `getsizeof` calls per write (writes are ~2/min), far less than one extract.
    """
    total = sys.getsizeof(info)
    for value in info.values():
        total += sys.getsizeof(value)
    for fmt in info.get("formats") or ():
        if isinstance(fmt, dict):
            total += sys.getsizeof(fmt)
            for value in fmt.values():
                total += sys.getsizeof(value)
    return total


def _enforce_extract_cache_bytes() -> None:
    """Oldest-first eviction until the cache fits its byte budget.

    Caller holds ``_EXTRACT_CACHE_LOCK``. Recomputing from the live cache (not
    a running total) keeps the other direct ``pop`` sites correct for free.
    """
    total = sum(
        _extract_info_retained_bytes(info)
        for _ts, info in _EXTRACT_INFO_CACHE.values()
    )
    while (
        len(_EXTRACT_INFO_CACHE) > 1
        and total > _EXTRACT_CACHE_MAX_BYTES
    ):
        oldest = min(_EXTRACT_INFO_CACHE.items(), key=lambda item: item[1][0])
        total -= _extract_info_retained_bytes(oldest[1][1])
        _EXTRACT_INFO_CACHE.pop(oldest[0], None)


def _cache_extract_result(key: str, info: dict) -> None:
    now = time.time()
    # Degenerate YouTube extracts (bot-wall with ≤1 format) get 60s TTL
    # so the next attempt re-extracts and recovers the full ladder.
    if len(info.get("formats", [])) <= 1:
        now -= (_EXTRACT_CACHE_TTL_SEC - 60.0)
    with _EXTRACT_CACHE_LOCK:
        if len(_EXTRACT_INFO_CACHE) >= _EXTRACT_CACHE_MAX:
            oldest = min(_EXTRACT_INFO_CACHE.items(), key=lambda item: item[1][0])
            _EXTRACT_INFO_CACHE.pop(oldest[0], None)
        _EXTRACT_INFO_CACHE[key] = (now, info)
        _enforce_extract_cache_bytes()
        # A resolve that WORKED ends the strike history: leaving it behind made
        # a recovered video inherit up to 900 s of stale "unavailable" on its
        # next transient failure (review 2026-11-08).
        _EXTRACT_NEG_STRIKES.pop(key, None)
        _EXTRACT_NEG_TTL_OVERRIDE.pop(key, None)


def peek_cached_extract_info(url: str, opts: dict) -> Optional[dict]:
    """The cached extract for ``(url, opts)`` if one is live, WITHOUT extracting.

    Used by the preview resolve: the extract race usually lands a yt-dlp answer
    moments after InnerTube wins, so by the time the resolve reads the cache the
    SIGNED muxed tier is already there for free. A miss must stay free too - the
    click cannot pay a second extract - so this never calls out.
    """
    key = _extract_cache_key(url, opts)
    now = time.time()
    with _EXTRACT_CACHE_LOCK:
        hit = _EXTRACT_INFO_CACHE.get(key)
        if not hit:
            return None
        if (now - hit[0]) >= _EXTRACT_CACHE_TTL_SEC:
            return None
        if not _youtube_cache_ok(url, opts, hit[1]):
            return None
        return hit[1]


def wait_cached_extract_info(url: str, opts: dict, timeout: float = 0.6) -> Optional[dict]:
    """Join an extract ALREADY IN FLIGHT for ``(url, opts)``; never start one.

    The preview race, the paste warm and the click all resolve the same URL, so
    the yt-dlp answer is usually being fetched by someone else when a click
    needs it. Joining costs the remainder of that extract (0 when it has just
    landed) and nothing when nobody is running it - which is why this cannot be
    allowed to start one of its own: a click must never pay a second extract.
    The default budget is deliberately under the window remux it replaces
    (~2.7 s measured): giving up on the join must always be the cheaper branch.
    It is also SHORT because a governed yt-dlp extract measured 10.5 s on this
    box (2026-10-31, 20 rpm ceiling already spent), so the join catches an
    answer that is about to land, not one that has just started.
    """
    key = _extract_cache_key(url, opts)
    deadline = time.time() + max(0.0, timeout)
    while True:
        hit = peek_cached_extract_info(url, opts)
        if hit is not None:
            return hit
        with _EXTRACT_CACHE_LOCK:
            inflight = _EXTRACT_INFLIGHT.get(key)
        if inflight is None:
            return None
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        # ONE wait for the whole remaining budget. The event is the leader's
        # completion signal (``cached_extract_info`` pops the inflight entry and
        # then sets it in its ``finally``), so a 200 ms poll only re-read the
        # same answer. Measured 2026-11-05 on a 1.5 s leader with a 2.5 s
        # budget: 8 wakeups before, 1 after.
        #
        # The ``is_set`` branch is not decoration: ``Event.wait`` returns
        # INSTANTLY on a set event, so a set event with no cached answer used to
        # spin the loop at 100% CPU for the rest of the budget (measured 117 230
        # iterations in 0.5 s). A set event means the leader has already
        # finished -- it caches BEFORE setting, and it pops the entry first --
        # so there is nothing left to join and waiting again cannot produce an
        # answer.
        event = inflight[0]
        if event.is_set():
            return None
        event.wait(remaining)


def _run_own_extract_outside_inflight(url: str, opts: dict) -> dict:
    """Run this caller's OWN extract while another thread holds the inflight slot.

    The inflight slot exists so N concurrent callers share ONE extract. It must
    never become a lock that makes a person wait on the app's background work —
    and that is what it was: a boot warm holds the slot for its whole extract
    (measured up to 250 s), while a click waited 4 s and then got a 503.

    Deliberately does NOT touch ``_EXTRACT_INFLIGHT``: the warm stays the leader
    for its own callers, and this call's answer is cached separately. A second
    extract of the same URL is the price of not making the user wait, and it is
    the cheap half (InnerTube fast path) rather than the yt-dlp chain.
    """
    key = _extract_cache_key(url, opts)
    if opts.get("_preview_fast") and _youtube_url_from_opts(url, opts):
        info = _youtube_extract_preview_with_retries(url, opts)
    elif _youtube_url_from_opts(url, opts):
        info = _youtube_extract_with_retries(url, opts)
    else:
        info = _extract_hls_info(url, opts)
    if info is None:
        raise RuntimeError("Preview unavailable for this video — try again in a moment.")
    if _youtube_url_from_opts(url, opts) and not _youtube_info_playable(info):
        raise RuntimeError("YouTube extract returned no playable formats")
    if _youtube_cache_ok(url, opts, info):
        _cache_extract_result(key, info)
    return info


def cached_extract_info(url: str, opts: dict, *, priority: Optional[str] = None) -> dict:
    """yt-dlp extract_info with in-memory TTL cache (preview + /api/info share hits).

    ``priority`` is the yt-dlp admission class this resolve draws from
    (``"interactive"`` = a person is waiting, ``"background"`` = bulk warm).
    It rides on the opts dict, which every downstream path — the race lanes,
    the retry chains, the inflight recursion below — already forwards untouched,
    so the class cannot be lost in a branch. Omitted means interactive: an
    unknown caller is never demoted to bulk priority.
    """
    if priority:
        opts = {**opts, "_priority": priority}
    key = _extract_cache_key(url, opts)
    now = time.time()
    stale_payload = None
    with _EXTRACT_CACHE_LOCK:
        hit = _EXTRACT_INFO_CACHE.get(key)
        if (
            hit
            and (now - hit[0]) < _EXTRACT_CACHE_TTL_SEC
            and _youtube_cache_ok(url, opts, hit[1])
        ):
            return hit[1]
        if hit and not _youtube_cache_ok(url, opts, hit[1]):
            _EXTRACT_INFO_CACHE.pop(key, None)
            hit = None
        fatal_hit = _EXTRACT_FATAL_CACHE.get(key)
        if fatal_hit and (now - fatal_hit[0]) < _EXTRACT_FATAL_TTL_SEC:
            raise RuntimeError(fatal_hit[1])
        if fatal_hit:
            _EXTRACT_FATAL_CACHE.pop(key, None)
        neg_hit = _EXTRACT_NEG_CACHE.get(key)
        if neg_hit and (now - neg_hit[0]) < _neg_cache_ttl(key):
            raise RuntimeError(neg_hit[1])
        if neg_hit:
            _EXTRACT_NEG_CACHE.pop(key, None)
        # Stale-while-revalidate: past TTL but inside the SWR window, a metadata
        # caller gets the cached resolve now and the refresh happens behind it.
        # Checked after the fatal/negative stamps on purpose — a video that
        # hard-failed 3 minutes out is not "stale metadata", it is gone, and
        # serving the old title would hide the error.
        #
        # len(formats) > 1 excludes degenerate bot-wall entries: those are
        # deliberately back-dated to a 60s TTL by _cache_extract_result, so
        # without the guard a bot-wall page would be re-served for 24h.
        # An already-running re-extract also counts as the refresh (no second
        # submit — the leader writes the entry).
        if (
            hit
            and opts.get("_stale_metadata_ok")
            and (now - hit[0]) < _EXTRACT_CACHE_TTL_SEC + _EXTRACT_SWR_WINDOW_SEC
            and len(hit[1].get("formats") or []) > 1
            and _EXTRACT_INFLIGHT.get(key) is None
        ):
            if _EXTRACT_SWR_INFLIGHT.get(key) is None:
                _EXTRACT_SWR_INFLIGHT[key] = _SWR_CLAIMED
                stale_payload = hit[1]
            else:
                return hit[1]
        if stale_payload is None:
            inflight = _EXTRACT_INFLIGHT.get(key)
            if inflight is not None:
                leader = False
            else:
                box: dict = {"result": None, "error": None}
                inflight = (threading.Event(), box)
                _EXTRACT_INFLIGHT[key] = inflight
                leader = True

    if stale_payload is not None:
        # Claimed under the lock, submitted outside it (a pool submit can
        # block, and _EXTRACT_CACHE_LOCK guards the click path).
        _submit_extract_swr_refresh(key, url, opts)
        return stale_payload

    if not leader:
        event, box = inflight
        # A CLICK must not queue behind a bulk warm. Measured 2026-10-20: this
        # branch waited `_PREVIEW_EXTRACT_WAIT_SEC` (24 s) TWICE for a leader that
        # was a boot warm inside a ~250 s extract, so a YouTube click answered
        # 503 after 28 s having done no work of its own. The click's own race is
        # bounded (`_PREVIEW_EXTRACT_RACE_SEC` + grace), so after a short join it
        # is better to fail with the real reason than to keep waiting on someone
        # else's extract. Non-preview callers keep the long wait: they have no
        # click to protect.
        _click_join = bool(opts.get("_preview_fast"))
        wait_sec = 4.0 if _click_join else _PREVIEW_EXTRACT_WAIT_SEC
        if preview_fast_only_mode():
            wait_sec = min(wait_sec, _PREVIEW_EXTRACT_MAX_WALL_SEC + 2.0)
        # Wait up to 2 rounds: a slow leader (4h VOD under load) often lands a
        # few seconds past the first timeout — failing the click then is the
        # worst outcome. On the second timeout give up for real.
        for attempt in range(1 if _click_join else 2):
            if event.wait(timeout=wait_sec):
                break
            if attempt == 1:
                raise TimeoutError("YouTube metadata extract timed out")
            logger.info("extract inflight wait %ds elapsed for %s — waiting once more", int(wait_sec), url[:60])
        if _click_join and not event.is_set():
            # A CLICK MUST NEVER LOSE TO A WARM. This used to raise, and the
            # measured consequence was the exact opposite of the product goal:
            # a boot warm holds `_EXTRACT_INFLIGHT` for its own long extract, a
            # click that lands meanwhile waited 4 s and then got a 503 -
            # "YouTube extract still running after 4s — not queueing a click
            # behind a bulk warm" (measured 2026-11-15 against this box's own
            # server: POST /api/preview/session answered 89 ms, then
            # master.m3u8 answered 503 and the popup spun forever).
            #
            # Failing fast is not the goal; being FAST is. The click now runs
            # its own extract BESIDE the warm's instead of waiting for it. The
            # cost is one extra InnerTube call, which is exactly what the fast
            # path is for, and the alternative is a user staring at a spinner
            # because the app was busy warming the thing they did not click.
            #
            # The leader's result is still preferred when it is already there:
            # the check below the join re-reads the cache, so a warm that
            # landed during the race is used without a second extract.
            with _EXTRACT_CACHE_LOCK:
                hit = _EXTRACT_INFO_CACHE.get(key)
            if hit and _youtube_cache_ok(url, opts, hit[1]):
                return hit[1]
            logger.info(
                "click ran its own extract: a warm held the inflight slot for %ds url=%s",
                int(wait_sec), url[:60],
            )
            return _run_own_extract_outside_inflight(url, opts)
        with _EXTRACT_CACHE_LOCK:
            hit = _EXTRACT_INFO_CACHE.get(key)
            if hit and _youtube_cache_ok(url, opts, hit[1]):
                return hit[1]
        err = box.get("error")
        if err is not None:
            if box.get("warm_light") and not opts.get("_warm_light"):
                # Leader was a light bulk warm (InnerTube only); the click's
                # full chain may still succeed — become the new leader.
                return cached_extract_info(url, opts)
            raise err
        result = box.get("result")
        if result is not None:
            if box.get("warm_light") and not opts.get("_warm_light"):
                # Accept the light warm's result when it is playable AND not
                # degenerate.
                #
                # The light warm runs _try_innertube_info(preview_fast=True) —
                # the SAME race the click's first branch runs — so a playable
                # result is usually what the click would have produced on its
                # own first attempt. Re-extracting unconditionally doubled the
                # work and burned a second InnerTube hash/quota grant for
                # identical bytes (measured 2026-10-19: one cold click logged
                # two identical `extract ok` lines in the same millisecond).
                #
                # BUT a <=1-format result is what this module already classifies
                # as a degenerate/bot-wall extract (:1184, :1234). Accepting
                # that would hand a concurrent click a 360p-only ladder and
                # give up its own yt-dlp leg, so the thin case still re-extracts.
                formats = result.get("formats") or []
                if _youtube_info_playable(result) and len(formats) > 1:
                    return result
                return cached_extract_info(url, opts)
            return result
        return cached_extract_info(url, opts)

    event, box = inflight
    try:
        info = None
        if opts.get("_warm_light") and _youtube_url_from_opts(url, opts):
            box["warm_light"] = True
            info = _try_innertube_info(
                url,
                session=opts.get("_youtube_session"),
                allow_session_refresh=False,
                preview_fast=True,
            )
            # ❌ intentionally no yt-dlp fallback — warm is best-effort
            # innertube-only to avoid lock contention with user previews.
            # _YTDLP_LOCK is held 2-3s per extract; 3 warm threads would
            # serialize for 6-9s, blocking concurrent user clicks.
        elif _youtube_url_from_opts(url, opts):
            if opts.get("_preview_fast"):
                info = _youtube_extract_preview_with_retries(url, opts)
            else:
                info = _youtube_extract_with_retries(url, opts)
        else:
            info = _extract_hls_info(url, opts)
        if info is None:
            from services.youtube_diag import log_extract_fail
            from services.youtube_innertube import extract_video_id

            log_extract_fail(
                extract_video_id(url) or "?",
                "extract_returned_none",
                opts.get("_youtube_session"),
            )
            raise RuntimeError(
                "Preview unavailable for this video — try again in a moment."
            )
        if _youtube_url_from_opts(url, opts) and not _youtube_info_playable(info):
            from services.youtube_diag import format_summary, log_extract_fail
            from services.youtube_innertube import extract_video_id

            log_extract_fail(
                extract_video_id(url) or "?",
                "not_playable",
                opts.get("_youtube_session"),
                detail=format_summary(info),
            )
            raise RuntimeError("YouTube extract returned no playable formats")
        box["result"] = info
        if _youtube_cache_ok(url, opts, info):
            _cache_extract_result(key, info)
        return info
    except BaseException as exc:
        if _youtube_url_from_opts(url, opts):
            from services.youtube_diag import log_extract_fail
            from services.youtube_innertube import extract_video_id

            log_extract_fail(
                extract_video_id(url) or "?",
                "extract_exception",
                opts.get("_youtube_session"),
                exc=exc if isinstance(exc, Exception) else None,
                detail=str(exc)[:200],
            )
        box["error"] = exc
        _pb_kind = ""
        if isinstance(exc, Exception) and _youtube_url_from_opts(url, opts):
            # The chain collapsed into a generic "unavailable" — prefer InnerTube's
            # real playability reason as the raised message. Fatal reasons (deleted,
            # private, members-converted) match the fatal markers below (cached, no
            # 30s re-grind); transient ones (bot-gate LOGIN_REQUIRED) map to the
            # honest "try again in a moment" user message via youtube_user_message.
            from services.youtube_innertube import (
                extract_video_id as _evid,
                innertube_playability_verdict,
            )

            # Same rule as the preview ladder: only a FRESH, kind-validated
            # verdict may replace the message or stamp the 300s fatal cache --
            # the unsafe reader answers forever, so one transient bot-gated
            # probe would make a healthy video permanently "fatal". Tuple order
            # is (kind, status, reason). A missing or stale record degrades to
            # blanks, which is the previous behaviour, never to a guess.
            _pb_kind, _pb_status, _pb_reason = innertube_playability_verdict(
                _evid(url)
            ) or ("", "", "")
            # Only a DEFINITIVE verdict may replace the exception message. A
            # soft verdict (bot/consent/age gate) must not — its reason text
            # ("Video unavailable") matches the fatal markers below and would
            # stamp a 300s fatal cache for a healthy, gated video.
            if _pb_kind == "fatal" and _pb_reason:
                exc = RuntimeError(_pb_reason)
                box["error"] = exc
        if isinstance(exc, Exception) and _youtube_fatal_extract_error(exc):
            # Soft verdicts never enter the 300s fatal cache — a lifted gate
            # must recover without waiting out the TTL. Fatal-cache only
            # definitive failures (plus message matches when InnerTube gave
            # no verdict at all).
            if _pb_kind != "retry":
                with _EXTRACT_CACHE_LOCK:
                    _now = time.time()
                    _cache_prune_bounded(
                        _EXTRACT_FATAL_CACHE, now=_now, ttl=_EXTRACT_FATAL_TTL_SEC
                    )
                    _EXTRACT_FATAL_CACHE[key] = (_now, str(exc)[:300])
        elif isinstance(exc, Exception) and _should_neg_cache_youtube(exc, opts, _pb_kind):
            # Don't cache warm_light failures — the click's full chain may still work.
            # Don't cache when InnerTube last probed the video OK — the collapse is
            # transient (network/bot-gate elsewhere), not a dead video.
            with _EXTRACT_CACHE_LOCK:
                _now = time.time()
                _cache_prune_bounded(
                    _EXTRACT_NEG_CACHE, now=_now, ttl=_EXTRACT_NEG_TTL_SEC
                )
                _EXTRACT_NEG_CACHE[key] = (_now, str(exc)[:300])
                _escalate_neg_cache(key, _pb_kind)
        raise exc  # not bare `raise` — re-raise the possibly-enriched message
    finally:
        with _EXTRACT_CACHE_LOCK:
            _EXTRACT_INFLIGHT.pop(key, None)
        event.set()


assert cached_extract_info.__name__ == "cached_extract_info"
assert (
    _youtube_has_user_auth(
        {"_youtube_session": type("S", (), {"anonymous": True})(), "cookiefile": "/x"}
    )
    is False
)
assert isinstance(_YTDLP_EXTRACT_LOCK, type(threading.Lock()))
assert _youtube_info_has_hls(
    {"formats": [{"url": "https://x/a.m3u8", "protocol": "m3u8_native"}]}
)
assert _youtube_info_use_clip_path(
    {"formats": [{"url": "https://x/v.mp4", "protocol": "https", "height": 720}]}
)
assert _youtube_info_playable(
    {"formats": [{"url": "https://x/v.mp4", "protocol": "https", "height": 720}]}
)


def warm_youtube_extract(
    url: str,
    cookies_file: Optional[str] = None,
    prefer_height: int = 360,
) -> bool:
    """Prefetch resolved-stream cache on hover — same path as create_session.

    ``prefer_height`` must match the height the client will later request in
    ``create_session`` (and therefore the resolved-stream cache key). It
    defaults to 360 (the YouTube fast-start height) so a plain hover warm lands
    in the cache the progressive preview open will read.
    """
    from services.youtube_innertube import extract_video_id

    if not extract_video_id(url):
        return False
    try:
        from services.preview_service import warm_youtube_preview_resolve

        return warm_youtube_preview_resolve(url, prefer_height=prefer_height)
    except Exception as exc:
        from services.youtube_diag import log_extract_fail

        log_extract_fail(extract_video_id(url) or "?", "warm_skipped", exc=exc)
        logger.debug("YouTube warm extract skipped for %s: %s", url[:80], exc)
        return False


def _extract_hls_info_quiet(
    url: str, opts: dict, reasons: Optional[list[str]] = None
) -> Optional[dict]:
    """yt-dlp extract without raising; stderr suppressed unless DEBUG.

    Fatal "definitively unplayable" errors (members-only, private, removed)
    still raise — swallowing them turned a 1s answer into a 60s retry grind.

    A NON-fatal error is still the only evidence a lane produces, so it goes
    into ``reasons`` (when the caller passed a list) before being swallowed:
    yt-dlp answers in the box's locale, and the Portuguese "Este vídeo não está
    disponível" is exactly what a dead video looked like from the outside.
    """
    try:
        return _extract_hls_info(url, opts)
    except Exception as exc:
        if _youtube_fatal_extract_error(exc):
            raise
        if reasons is not None:
            reasons.append(f"ytdlp:{str(exc)[:120]}")
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("yt-dlp fallback failed for %s: %s", url, exc)
        return None


def _try_twitch_subonly_bypass(url: str, opts: dict) -> Optional[dict]:
    """Try cloudfront CDN bypass for Twitch sub-only VODs.

    yt-dlp's Twitch extractor fails for subscriber-only VODs because the
    persisted PlaybackAccessToken GQL query returns a null/invalid token.
    This constructs a synthetic info dict from cloudfront CDN variant URLs
    discovered via the ``seekPreviewsURL`` metadata trick (same approach as
    the TwitchNoSub userscript).

    Returns None if ``url`` is not a Twitch VOD or bypass is unnecessary.
    """
    m = re.match(r"https?://(?:www\.)?twitch\.tv/videos/(\d+)", url)
    if not m:
        return None
    vod_id = m.group(1)
    try:
        from services.twitch_gql_service import get_vod_playback_sync

        _master_url, _headers, variants = get_vod_playback_sync(vod_id)
        if not variants:
            return None
        formats = []
        for v in variants:
            fmt = dict(v)
            fmt["format_id"] = f"{v.get('height','?')}p{v.get('fps',30)}"
            fmt["http_headers"] = dict(_headers) if _headers else {}
            fmt["fps"] = v.get("fps", 30)
            formats.append(fmt)
        # Build a synthetic info dict matching yt-dlp's output shape
        return {
            "id": vod_id,
            "title": f"Twitch VOD {vod_id}",
            "formats": formats,
            "http_headers": dict(_headers) if _headers else {},
            "duration": None,
            "extractor": "twitch:vod",
            "webpage_url": url,
            "protocol": "m3u8_native",
        }
    except Exception as exc:
        logger.debug("Twitch bypass failed for %s: %s", url, exc)
        return None


def _extract_hls_info(url: str, opts: dict) -> dict:
    """Use yt-dlp to get HLS info without downloading, passing auth etc."""
    from services.ytdlp_ffmpeg import _ytdlp_engine_opts

    ydl_log = _YtdlpQuietLogger()
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "logger": ydl_log,
        "socket_timeout": 10,
        **_ytdlp_engine_opts(),
    }
    ffmpeg_loc = opts.get("ffmpeg_location")
    if not ffmpeg_loc:
        from services.ytdlp_ffmpeg import _find_ffmpeg

        ffmpeg_loc = _find_ffmpeg()
    if ffmpeg_loc:
        ydl_opts["ffmpeg_location"] = ffmpeg_loc
    for key in _HLS_FORWARD_KEYS:
        if key in opts:
            ydl_opts[key] = opts[key]
    for key in ("js_runtimes", "extractor_args"):
        if key in opts:
            ydl_opts[key] = opts[key]
    ytdlp_logger = logging.getLogger("yt_dlp")
    prev_level = ytdlp_logger.level
    if not logger.isEnabledFor(logging.DEBUG):
        ytdlp_logger.setLevel(logging.CRITICAL)
    try:
        quiet = not logger.isEnabledFor(logging.DEBUG)
        ctx = _silence_stderr() if quiet else contextlib.nullcontext()
        with ctx:
            # WHO IS THIS FOR, and why it cannot be hardcoded here.
            #
            # MEASURED 2026-11-01: the class used to be a literal
            # `kind="interactive"` at this seam, so EVERY caller inherited the
            # click's priority — including the background warms. With a 1.0 s
            # hold the grant order was warm-1 -> warm-2 -> click: a real click
            # waited two warm extracts before it even started. The class is now
            # the caller's, carried on the opts dict the whole chain already
            # passes around (`_priority`, stamped by `cached_extract_info` and
            # `resolve_stream_info`). Default stays "interactive": a caller
            # that says nothing is treated as the click, never as bulk work.
            kind = opts.get("_priority") or "interactive"
            with ytdlp_guard.guarded_youtube_dl(ydl_opts, kind=kind) as ydl:
                return ydl.extract_info(url, download=False)
    except Exception as exc:
        # Twitch sub-only VODs: yt-dlp can't extract, but our cloudfront CDN
        # bypass can. Catch the failure and build a synthetic info dict.
        _twitch_bypass = _try_twitch_subonly_bypass(url, opts)
        if _twitch_bypass is not None:
            return _twitch_bypass
        raise
    finally:
        if not logger.isEnabledFor(logging.DEBUG):
            ytdlp_logger.setLevel(prev_level)
        if ydl_log.lines and logger.isEnabledFor(logging.DEBUG):
            logger.debug("yt-dlp: %s", "\n".join(ydl_log.lines))


def _is_muxed_progressive(fmt: dict) -> bool:
    fid = (fmt.get("format_id") or "").lower()
    if fid == "hls-master":
        return True
    if fid == "abr-muxed":
        return False
    ac = fmt.get("acodec")
    vc = fmt.get("vcodec")
    if ac in ("none", None) or vc in ("none", None):
        return False
    return True


def _find_progressive_format(info: dict) -> dict:
    formats = info.get("formats") or []
    prog = [
        f
        for f in formats
        if f.get("url")
        and (f.get("protocol") or "").lower() in ("https", "http")
        and int(f.get("height") or 0) > 0
        and _is_muxed_progressive(f)
    ]
    if not prog:
        raise RuntimeError("No progressive format found in video info")
    prog.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
    return prog[0]


def _find_media_format(info: dict, prefer_height: Optional[int] = None) -> dict:
    """HLS first; YouTube InnerTube often returns progressive-only."""
    try:
        return _find_hls_format(info, prefer_height=prefer_height)
    except RuntimeError:
        return _find_progressive_format(info)


def _find_hls_format(info: dict, prefer_height: Optional[int] = None) -> dict:
    """Pick the HLS (m3u8) format the user asked for.

    *prefer_height* is the height the client requested (``prefer_height_from_quality``).
    When the extraction returned one entry PER rendition (Twitch's ``160p``/``360p``/
    ``720p60``/``1080p60`` list), the requested height must be honoured HERE — this
    is where the variant is chosen, and nothing downstream can undo it.

    MEASURED 2026-11-15 by the download audit: sorting by height and taking ``[0]``
    meant a 160p60 request and a 360p60 request both delivered 1280x720@60. The
    height was reachable (six distinct heights in the list) and was simply not
    consulted: ``prefer_height`` never reached this function.

    A lone ``hls-master`` entry carries no height of its own, so there is nothing
    to choose: ``_resolve_media_playlist`` walks the master and applies the height
    there. That path is unchanged.
    """
    formats = info.get("formats") or []
    hls_formats = [
        f
        for f in formats
        if f.get("protocol") in ("m3u8", "m3u8_native", "m3u8_ffmpeg")
        or (f.get("format_id") or "").lower() == "hls-master"
    ]
    if not hls_formats:
        raise RuntimeError("No HLS format found in video info")

    if prefer_height and prefer_height > 0:
        with_height = [f for f in hls_formats if int(f.get("height") or 0) > 0]
        if with_height:
            exact = [f for f in with_height if int(f["height"]) == prefer_height]
            if exact:
                return max(exact, key=lambda f: f.get("tbr") or 0)
            at_or_below = [f for f in with_height if int(f["height"]) <= prefer_height]
            if at_or_below:
                # The TALLEST rendition that does not exceed the request: a user
                # who asks for 720 must not silently get 480.
                return max(at_or_below, key=lambda f: (int(f["height"]), f.get("tbr") or 0))
            return min(with_height, key=lambda f: (int(f["height"]), f.get("tbr") or 0))

    # No usable height anywhere (single master, or caller named no preference):
    # the best available entry, as before.
    hls_formats.sort(
        key=lambda f: (f.get("height") or 0, f.get("tbr") or 0),
        reverse=True,
    )
    return hls_formats[0]


def _parse_prefer_height(quality: Optional[str], default: int = 1080) -> int:
    """Height cap for HLS variant selection; 10_000 means "no cap".

    `source`, empty AND `best` all mean "the top variant". `best` used to fall
    through to `default` (1080), so an explicit "best" on a 1440p/4K Kick
    stream silently downloaded 1080p while "source" got the real top - the same
    user request answered two different ways. `worst` is deliberately NOT
    handled here: it is a yt-dlp format id, resolved by the yt-dlp selector,
    not by an HLS height cap.
    """
    if not quality:
        return 10_000
    q = quality.strip().lower()
    if q in ("source", "best"):
        return 10_000
    m = re.search(r"(\d+)", q)
    return int(m.group(1)) if m else default


def prefer_height_from_quality(quality: Optional[str]) -> int:
    """Height used for HLS variant selection and size estimates (public helper)."""
    h = _parse_prefer_height(quality)
    return 10_000 if h >= 10_000 else h


def _resolve_media_playlist(
    media_url: str,
    headers: dict,
    prefer_height: int = 720,
    _depth: int = 0,
    _stream_info: Optional[dict] = None,
) -> tuple[str, dict]:
    """Follow HLS master playlists (Kick IVS, Twitch variants) to a media playlist."""
    if _depth > 10:
        raise RuntimeError(
            f"HLS playlist resolution exceeded max depth (10) at {media_url}"
        )
    r = _SEGMENT_HTTP.get(media_url, headers=headers, timeout=30)
    r.raise_for_status()
    text = body_text(r)
    if len(text) > 5 * 1024 * 1024:
        raise RuntimeError(f"HLS playlist too large ({len(text)} bytes) at {media_url}")
    if "#EXTINF:" in text:
        return media_url, _stream_info or {}

    variants: list[tuple[int, int, str, dict]] = []
    lines = text.splitlines()
    pending_bandwidth = 0
    pending_height = 0
    pending_codecs: dict = {}
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#EXT-X-STREAM-INF"):
            bw_m = re.search(r"BANDWIDTH=(\d+)", stripped)
            res_m = re.search(r"RESOLUTION=(\d+)x(\d+)", stripped)
            pending_bandwidth = int(bw_m.group(1)) if bw_m else 0
            pending_height = int(res_m.group(2)) if res_m else 0
            pending_codecs = _codecs_from_stream_inf(stripped)
            continue
        if stripped and not stripped.startswith("#"):
            variants.append(
                (
                    pending_height,
                    pending_bandwidth,
                    urljoin(media_url, stripped),
                    pending_codecs,
                )
            )
            pending_bandwidth = 0
            pending_height = 0
            pending_codecs = {}

    if not variants:
        raise RuntimeError(f"No HLS media playlist found at {media_url}")

    with_height = [v for v in variants if v[0] > 0]
    if with_height:
        exact = [v for v in with_height if v[0] == prefer_height]
        if exact:
            chosen = max(exact, key=lambda item: item[1])
        else:
            at_or_below = [v for v in with_height if v[0] <= prefer_height]
            if at_or_below:
                chosen = max(at_or_below, key=lambda item: item[0])
            else:
                chosen = min(with_height, key=lambda item: item[0])
    else:
        chosen = max(variants, key=lambda item: item[1])

    return _resolve_media_playlist(
        chosen[2],
        headers,
        prefer_height,
        _depth=_depth + 1,
        _stream_info=chosen[3],
    )


def _parse_m3u8(
    media_url: str,
    headers: dict,
    prefer_height: int = 720,
) -> tuple[list[dict], dict]:
    """Download and parse an HLS media playlist, return segments and stream info."""
    media_url, stream_info = _resolve_media_playlist(media_url, headers, prefer_height)
    r = _SEGMENT_HTTP.get(media_url, headers=headers, timeout=30)
    r.raise_for_status()
    lines = body_text(r).splitlines()
    MAX_PLAYLIST_LINES = 100_000
    if len(lines) > MAX_PLAYLIST_LINES:
        raise RuntimeError(
            f"HLS media playlist too large ({len(lines)} lines) at {media_url}"
        )
    segments = []
    current_duration = None
    for line in lines:
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            map_match = re.search(r'URI="([^"]+)"', line)
            if map_match:
                stream_info["init_url"] = urljoin(media_url, map_match.group(1))
            continue
        if line.startswith("#EXTINF:"):
            try:
                current_duration = float(line.split(":")[1].split(",")[0])
            except (IndexError, ValueError):
                # Malformed EXTINF — skip this segment instead of crashing.
                current_duration = None
        elif line and not line.startswith("#") and current_duration is not None:
            segments.append(
                {
                    "duration": current_duration,
                    "url": urljoin(media_url, line),
                }
            )
            current_duration = None
    return segments, stream_info


def _is_fragmented_mp4_segment(path: str) -> bool:
    """Recognize a media fragment that needs its HLS init segment."""
    try:
        with open(path, "rb") as handle:
            prefix = handle.read(128)
    except OSError:
        return False
    return b"moof" in prefix or b"styp" in prefix


assert _is_fragmented_mp4_segment  # self-check: helper is importable


def _select_segments(
    segments: list[dict],
    start_sec: float,
    end_sec: float,
) -> tuple[list[dict], float]:
    """Select HLS segments overlapping [start_sec, end_sec).

    Returns (selected_segments, offset_into_first_segment).
    """
    selected = []
    pos = 0.0
    first_offset = 0.0
    for seg in segments:
        seg_start = pos
        seg_end = pos + seg["duration"]
        if seg_end > start_sec and seg_start < end_sec:
            if not selected:
                first_offset = max(0.0, start_sec - seg_start)
            selected.append(seg)
        pos = seg_end
        if seg_start >= end_sec:
            break
    if not selected:
        raise RuntimeError(f"No HLS segments found in range {start_sec}-{end_sec}")
    return selected, first_offset


def _iter_response_chunks(response, chunk_size: int, stall_seconds: float):
    """Yield response chunks; abort when no bytes arrive for *stall_seconds*."""
    deadline = time.monotonic() + stall_seconds
    for chunk in response.iter_content(chunk_size):
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"HLS segment download stalled (>{stall_seconds:.0f}s without data)"
            )
        if chunk:
            deadline = time.monotonic() + stall_seconds
        yield chunk


_SEGMENT_RETRIES = 3
_SEGMENT_RETRY_BACKOFF_SEC = 1.0


class SegmentTerminalError(RuntimeError):
    """One segment URL answered a status no retry can change (404/410/403…)."""


# Exceptions that must NOT be retried (user intent / cancellation).
_SEGMENT_NO_RETRY = (CancelledError, PausedError)
# HTTP statuses that are TERMINAL for one segment URL: retrying the SAME url
# cannot change the answer, so the backoff below is pure wait.
#
# MEASURED 2026-11-15 against a real CDN (production.assets.clips.twitchcdn.net,
# a deleted clip): `_download_one_segment` made 3 requests and burned 6 766 ms
# of wall clock (1 s + 2 s backoff + 3 TLS round trips) to report a 404 that the
# FIRST response already carried. Fixed: 1 request, 16 ms.
#
# 403 IS DELIBERATELY NOT HERE. A segment URL for a LONG VOD carries a SIGNED,
# EXPIRING token and the CDN answers 403 once that token ages out — the retry
# below is the only chance to catch a refreshed playlist, so killing it would
# trade a 6 s wait for a permanently failed 4-hour download. 408/429 stay
# retryable ("later" is exactly what they mean) and 5xx stays retryable too.
_SEGMENT_TERMINAL_STATUSES = frozenset({400, 401, 404, 410, 451})


def _note_segment_call(platform: str, source: str, *, limited: bool = False) -> None:
    """Counter-only governor accounting for one segment attempt.

    Deliberately swallows everything: this sits inside the download hot path
    (thousands of calls, 12 threads) and must never be able to fail a
    download. Lazy import keeps rate_budget off this module's import graph.
    """
    try:
        from services.rate_budget import note_hot_call

        note_hot_call(platform, source, limited=limited, kind="hls_segment")
    except Exception:  # noqa: BLE001 — observability must never break a download
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)


def _segment_platform(url: str) -> str:
    """Best-effort platform for a CDN segment URL (for the rate governor).

    Segments are served by per-platform CDNs, so the host is the only signal
    available here. Anything unrecognised is bucketed as "cdn" rather than
    guessed into a platform budget.
    """
    u = (url or "").lower()
    if "googlevideo" in u:
        return "youtube"
    if "ttvnw" in u or "twitch" in u:
        return "twitch"
    if "kick" in u:
        return "kick"
    return "cdn"


def _range_append_is_safe(response, have: int) -> bool:
    """True when *response* body may be appended to the *have* bytes on disk.

    The server must actually honour the range: HTTP 206 with a Content-Range
    whose first byte is exactly *have*. A 200 (full body, range ignored) or a
    Content-Range that starts somewhere else would splice mismatched bytes
    together, so the caller restarts from zero instead. Resuming into a
    corrupt file is worse than re-downloading, and this is the only place
    that can tell the two apart.

    *have* == 0 (fresh segment) is always safe to write from scratch.
    """
    if have <= 0:
        return True
    if getattr(response, "status_code", None) != 206:
        return False
    cr = ""
    try:
        cr = response.headers.get("content-range") or response.headers.get("Content-Range") or ""
    except Exception:  # noqa: BLE001 — a header-less fake must not crash us
        return False
    m = re.match(r"bytes\s+(\d+)\s*-\s*(\d+)\s*/\s*(\d+|\*)", cr.strip(), re.I)
    if not m:
        return False
    try:
        start = int(m.group(1))
    except (TypeError, ValueError):
        return False
    return start == have


# One HTTP pool for every playlist and segment fetch in this module.
#
# `requests.get` at module scope builds a NEW connection pool per call, so each
# HLS segment paid a fresh TCP connect plus a full TLS handshake. Measured with
# py-spy at 200 Hz over a real preview download (15 thread profiles, 13.73 s of
# samples):
#   SELF      49.85% ssl_wrap_socket (ssl_.py:411), 6.70% os.path.exists,
#             3.64% ssl.do_handshake, 2.84% ssl read, 0.73% getaddrinfo
#   INCLUSIVE 53.68% _ssl_wrap_socket_and_match_hostname <- connection.py:812 connect
# Half the click path's CPU was handshakes, not bytes. A pooled Session keeps the
# socket and the TLS session alive between segments; the response is still closed
# after the body is read, which returns the connection to the pool.
_SEGMENT_HTTP = requests.Session()
_SEGMENT_HTTP.mount(
    "https://",
    requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0),
)
_SEGMENT_HTTP.mount(
    "http://",
    requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0),
)


class RateCeiling:
    """A byte-rate ceiling shared by every fetch thread of ONE download.

    Background work (the instant-preview fill) and the owner's own download
    share one line. A preview clip is four seconds of video, so it needs no
    more than a few MB/s — but the fetch is what saturated the I: volume
    (measured 2026-11-08: busy=193 %, 51 ms/op, and an interactive stutter the
    owner can feel). The ceiling is a token bucket, not a sleep-per-chunk: each
    fetcher reserves its bytes and waits only for what it is owed, so N
    parallel workers still reach the ceiling TOGETHER instead of each getting
    1/N of it.

    Only a caller that names one gets one (``max_rate_bps``). A user download
    never passes it, so the owner's own clicks keep the whole line.
    """

    __slots__ = ("bytes_per_s", "_lock", "_next")

    def __init__(self, bytes_per_s: float) -> None:
        self.bytes_per_s = float(bytes_per_s)
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def pace(self, n: int) -> None:
        """Wait until `n` more bytes are inside the budget. Never raises."""
        if n <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = self._next if self._next > now else now
            self._next = start + n / self.bytes_per_s
            wait = self._next - now
        if wait > 0:
            time.sleep(wait)


def _ceiling_for(max_rate_bps: Optional[float]) -> Optional[RateCeiling]:
    return RateCeiling(max_rate_bps) if max_rate_bps else None


def _download_one_segment(
    index: int,
    seg: dict,
    headers: dict,
    temp_dir: str,
    cancel_event: Optional[threading.Event],
    pause_event: Optional[threading.Event] = None,
    *,
    platform: Optional[str] = None,
    origin: str = "auto",
    ceiling: Optional[RateCeiling] = None,
) -> str:
    """Fetch one HLS segment; retry transient network/CDN errors with backoff.

    A single flaky segment used to kill the whole VOD job after the 90 s stall
    timeout; CDN blips (5xx/429, mid-stream timeouts) are retried instead.

    This is the single hottest egress in the app (~2,400 calls for one 4h
    VOD, 12 fetchers in parallel), so it is also the single most valuable
    place to count: a platform that rate-limits us on a media CDN limits
    us HERE. The count is a pure in-memory increment in rl_counter, one
    per ATTEMPT (a retry is another request the CDN sees). There is no DB
    write on this path and none may ever be added: archive_db.execute
    takes a process-global write lock, and 2,400 serialized commits per
    VOD would cost far more than the download itself. *platform* picks the
    counter bucket the fetch is counted into; *origin* records who asked
    for it (threaded from the entry points, defaulting to 'auto').

    The same fetch is ALSO accounted to the predictive governor by
    ``_note_segment_call`` — but with **counter-only** semantics:
    ``note_hot_call`` bumps a bucketed counter and writes no rows and takes
    no token. Pacing a segment fetch would stall the whole download, and
    CDN limits are a different limiter from the GQL/API budgets.

    *platform* is an override, not a declaration: when the caller does not
    name a platform we fall back to ``_segment_platform(url)``, which reads
    the CDN host and buckets anything unrecognised as "cdn" rather than
    guessing into a real platform's budget.
    """
    _check_pause_cancel(cancel_event, pause_event)

    path = os.path.join(temp_dir, f"{index:05d}.ts")
    # yt-dlp's partial convention (archive_events._ensure_checkpoint and
    # services.download_cleanup both already key on ".part"): bytes land in
    # `<final>.part` and are renamed onto `<final>` only once the body is
    # whole. A `<final>` with no `.part` beside it is therefore complete by
    # construction, and a half-written segment can never be mistaken for a
    # finished one by the concat/mux stage.
    part = path + ".part"
    last_exc: Optional[BaseException] = None
    platform = platform or _segment_platform(seg.get("url", ""))
    # Already-complete segment (previous attempt/segment in this same run
    # finished and renamed it): no request at all.
    if os.path.isfile(path) and not os.path.isfile(part):
        if os.path.getsize(path) >= 1024:
            return path
    for attempt in range(_SEGMENT_RETRIES):
        _check_pause_cancel(cancel_event, pause_event)
        _note_segment_call(platform, origin)
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        req_headers = dict(headers or {})
        if have:
            # Resume the bytes already on disk instead of re-requesting the
            # whole segment from zero.
            req_headers["Range"] = f"bytes={have}-"
        try:
            with rl_counter.request_scope(platform):
                r = _SEGMENT_HTTP.get(
                    seg["url"],
                    headers=req_headers,
                    stream=True,
                    timeout=(_SEGMENT_CONNECT_TIMEOUT, _SEGMENT_READ_TIMEOUT),
                )
            try:
                if r.status_code in (429,) or r.status_code >= 500:
                    _note_segment_call(platform, origin, limited=True)
                    raise requests.HTTPError(
                        f"HTTP {r.status_code} for segment {index}"
                    )
                if r.status_code in _SEGMENT_TERMINAL_STATUSES:
                    # TERMINAL: the same URL cannot answer differently on a
                    # second attempt, so the backoff would be a wait for
                    # nothing. Measured on a real deleted clip: 6 766 ms of 3
                    # attempts -> 14 ms of one attempt.
                    raise SegmentTerminalError(
                        f"HLS segment {index} is gone upstream: HTTP "
                        f"{r.status_code} for {seg.get('url', '')[:120]}"
                    )
                r.raise_for_status()
                append = _range_append_is_safe(r, have)
                if not append and have:
                    # Server ignored our Range (200 instead of 206, or a
                    # Content-Range that starts somewhere else). Appending
                    # would splice a full body onto a partial one and produce
                    # a file with garbage in the middle — strictly worse than
                    # re-downloading. Restart clean.
                    logger.debug(
                        "segment %d: server ignored Range (status %s) — restarting",
                        index, r.status_code,
                    )
                    have = 0
                with open(part, "ab" if append else "wb") as f:
                    for chunk in _iter_response_chunks(r, 256 * 1024, _SEGMENT_STALL_SECONDS):
                        _check_pause_cancel(cancel_event, pause_event)
                        if chunk:
                            f.write(chunk)
                            if ceiling is not None:
                                ceiling.pace(len(chunk))
            finally:
                r.close()
            size = os.path.getsize(part)
            if size < 1024:
                raise RuntimeError(f"HLS segment {index} is too small ({size} bytes)")
            os.replace(part, path)
            return path
        except _SEGMENT_NO_RETRY:
            raise
        except SegmentTerminalError:
            # Terminal 4xx: one attempt is the whole answer. Do not sleep.
            raise
        except (requests.RequestException, TimeoutError, OSError, RuntimeError) as exc:
            last_exc = exc
            if attempt + 1 < _SEGMENT_RETRIES:
                time.sleep(_SEGMENT_RETRY_BACKOFF_SEC * (2 ** attempt))
    raise RuntimeError(
        f"HLS segment {index} failed after {_SEGMENT_RETRIES} attempts: {last_exc}"
    ) from last_exc


def _download_segments(
    segments: list[dict],
    headers: dict,
    temp_dir: str,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    index_offset: int = 0,
    *,
    platform: Optional[str] = None,
    origin: str = "auto",
    ceiling: Optional[RateCeiling] = None,
) -> list[str]:
    """Download HLS segment files into *temp_dir* (parallel).

    *platform* / *origin* only label the rl_counter bucket each segment
    fetch is counted into; the download behaves identically either way.
    *ceiling* is the ONE byte-rate budget all the fetchers share.
    """
    total = len(segments)
    if total == 0:
        return []

    files: list[Optional[str]] = [None] * total
    completed = 0
    workers = min(SEGMENT_DOWNLOAD_WORKERS, total)

    # functools.partial because pool.submit takes positional args only and
    # the counter bucket is a keyword.
    fetch_one = functools.partial(
        _download_one_segment, platform=platform, origin=origin, ceiling=ceiling
    )
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                fetch_one,
                index_offset + i,
                seg,
                headers,
                temp_dir,
                cancel_event,
                pause_event,
            ): i
            for i, seg in enumerate(segments)
        }
        for fut in as_completed(futures):
            index = futures[fut]
            files[index] = fut.result()
            completed += 1
            if progress_hook:
                progress_hook(
                    {
                        "status": "downloading",
                        "percent": completed / total * 100.0,
                    }
                )

    if any(path is None for path in files):
        raise RuntimeError("HLS segment download incomplete")
    return list(files)


def _is_broken_pipe_error(exc: BaseException) -> bool:
    if isinstance(exc, BrokenPipeError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in (errno.EINVAL, 22):
            return True
        if getattr(exc, "winerror", None) == 233:
            return True
    return False


def _feed_path_to_stdin(
    path: str,
    stdin,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    on_chunk: Optional[Callable[[], None]] = None,
) -> None:
    with open(path, "rb") as fin:
        while True:
            _check_pause_cancel(cancel_event, pause_event)
            buf = fin.read(1024 * 1024)
            if not buf:
                break
            try:
                stdin.write(buf)
            except BrokenPipeError:
                break
            except OSError as exc:
                if _is_broken_pipe_error(exc):
                    break
                raise
            if on_chunk:
                on_chunk()
    try:
        os.remove(path)
    except OSError:
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)

def _progressive_hls_copy_to_mp4(
    segments: list[dict],
    headers: dict,
    temp_dir: str,
    output_path: str,
    offset: float,
    duration: float,
    ffmpeg_exe: str,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    first_segment_path: Optional[str] = None,
    mp4_faststart: bool = False,
    input_format: str = "mpegts",
    init_path: Optional[str] = None,
    platform: Optional[str] = None,
    origin: str = "auto",
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """Parallel-download HLS media and pipe TS or fragmented MP4 to ffmpeg.

    *platform* / *origin* are counter labels only (see
    _download_one_segment); a None *platform* falls back to the CDN host.
    """
    total = len(segments)
    if total == 0:
        raise RuntimeError("No HLS segments to mux")

    if progress_hook:
        progress_hook(
            {
                "status": "downloading",
                "percent": 0,
                "phase": "Downloading",
                "phase_id": _phase_id("Downloading"),
            }
        )

    tmp_mp4 = os.path.join(temp_dir, f"stream_{uuid.uuid4().hex}.mp4")
    is_fmp4 = input_format == "mp4"
    mux_cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts+igndts",
        "-f",
        "mp4" if is_fmp4 else "mpegts",
        "-i",
        "pipe:0",
    ]
    if offset > 0.001:
        mux_cmd += ["-ss", str(offset)]
    mux_cmd += [
        "-t",
        str(duration),
        "-c",
        "copy",
    ]
    if not is_fmp4:
        mux_cmd += ["-bsf:a", "aac_adtstoasc"]
    mux_cmd += [
        "-avoid_negative_ts",
        "make_zero",
        "-max_muxing_queue_size",
        "9999",
        "-f",
        "mp4",
        tmp_mp4,
    ]
    try:
        proc = hidden_spawn.Popen(
            mux_cmd,
            stdin=sp.PIPE,
            stderr=sp.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "FFmpeg was not found. Install FFmpeg (and add it to PATH) or set "
            "the FFmpeg folder in Settings ÔåÆ FFmpeg path."
        ) from exc
    _track_ffmpeg_proc(proc)
    if register_abort:
        register_abort(lambda: _terminate_ffmpeg_proc(proc))

    seg_paths: list[Optional[str]] = [None] * total
    ready = [threading.Event() for _ in range(total)]
    errors: list[Exception] = []
    err_lock = threading.Lock()
    last_ffmpeg_activity = [time.monotonic()]
    stderr_done = threading.Event()

    if first_segment_path:
        seg_paths[0] = first_segment_path
        ready[0].set()

    def _touch_ffmpeg_activity() -> None:
        last_ffmpeg_activity[0] = time.monotonic()

    def _check_ffmpeg_stall() -> None:
        if proc.poll() is not None:
            return
        if time.monotonic() - last_ffmpeg_activity[0] > HLS_MUX_STALL_SECONDS:
            proc.kill()
            raise RuntimeError(
                f"FFmpeg mux stalled (>{HLS_MUX_STALL_SECONDS}s without progress)"
            )

    def _drain_stderr() -> None:
        try:
            assert proc.stderr is not None
            for raw in iter(proc.stderr.readline, b""):
                if raw:
                    _touch_ffmpeg_activity()
        finally:
            stderr_done.set()

    def _download_idx(i: int) -> None:
        if first_segment_path and i == 0:
            return
        try:
            seg_paths[i] = _download_one_segment(
                i,
                segments[i],
                headers,
                temp_dir,
                cancel_event,
                pause_event,
                platform=platform,
                origin=origin,
                ceiling=ceiling,
            )
        # survival guarantee for per-segment download ÔÇö segment I/O may fail in many ways; skip to next segment
        except Exception as exc:
            # subprocess/codec errors only ÔÇö best-effort encoder detection
            with err_lock:
                errors.append(exc)
        finally:
            ready[i].set()

    stderr_thread = threading.Thread(
        target=_drain_stderr, name="hls-mux-stderr", daemon=True
    )
    stderr_thread.start()

    try:
        futures: dict[int, Any] = {}
        with ThreadPoolExecutor(
            max_workers=min(SEGMENT_DOWNLOAD_WORKERS, total)
        ) as pool:

            def _schedule_through(cap: int) -> None:
                for idx in range(total):
                    if idx > cap:
                        break
                    if idx in futures or (first_segment_path and idx == 0):
                        continue
                    futures[idx] = pool.submit(_download_idx, idx)

            assert proc.stdin is not None
            pipe_eof_exc: Optional[Exception] = None
            try:
                if is_fmp4 and init_path:
                    _feed_path_to_stdin(
                        init_path,
                        proc.stdin,
                        cancel_event,
                        pause_event,
                        on_chunk=_touch_ffmpeg_activity,
                    )
                for i in range(total):
                    _schedule_through(i + HLS_DOWNLOAD_AHEAD)
                    _wait_segment_ready(ready[i], i)
                    _check_pause_cancel(cancel_event, pause_event)
                    _check_ffmpeg_stall()
                    with err_lock:
                        if errors:
                            raise errors[0]
                    path = seg_paths[i]
                    if not path:
                        raise RuntimeError(f"HLS segment {i} missing after download")
                    if proc.poll() is not None:
                        break
                    _feed_path_to_stdin(
                        path,
                        proc.stdin,
                        cancel_event,
                        pause_event,
                        on_chunk=_touch_ffmpeg_activity,
                    )
                    seg_paths[i] = None
                    if progress_hook:
                        progress_hook(
                            {
                                "status": "downloading",
                                "percent": (i + 1) / total * HLS_DOWNLOAD_PROGRESS_CAP,
                                "phase": "Downloading",
                                "concat_encoder": "copy",
                            }
                        )
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
            except BrokenPipeError:
                try:
                    proc.stdin.close()
                except OSError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
            # segment cleanup I/O errors only
            except (OSError, AttributeError) as exc:
                try:
                    proc.stdin.close()
                except OSError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
                if _is_broken_pipe_error(exc):
                    pipe_eof_exc = exc
                else:
                    with err_lock:
                        errors.append(exc)
                    raise
            finally:
                for fut in futures.values():
                    fut.result()

            stderr_done.wait(timeout=5)
            stderr = proc.stderr.read() if proc.stderr else b""
            rc = _wait_mux_proc(proc)
            if pipe_eof_exc is not None:
                if not (
                    os.path.isfile(tmp_mp4)
                    and os.path.getsize(tmp_mp4) >= MIN_VALID_OUTPUT_BYTES
                ):
                    raise pipe_eof_exc
            else:
                with err_lock:
                    if errors:
                        raise errors[0]
                if rc != 0:
                    err_tail = stderr.decode(errors="ignore")[-800:]
                    raise RuntimeError(
                        f"FFmpeg stream mux failed (exit {rc}): {err_tail}"
                    )
                if (
                    not os.path.isfile(tmp_mp4)
                    or os.path.getsize(tmp_mp4) < MIN_VALID_OUTPUT_BYTES
                ):
                    err_tail = stderr.decode(errors="ignore")[-800:]
                    raise RuntimeError(f"FFmpeg produced no output: {err_tail}")
    finally:
        _terminate_ffmpeg_proc(proc)
        _untrack_ffmpeg_proc(proc)

    _verify_output_file(tmp_mp4)
    if mp4_faststart:
        fast_tmp = os.path.join(temp_dir, f"faststart_{uuid.uuid4().hex}.mp4")
        _apply_mp4_faststart(
            tmp_mp4,
            fast_tmp,
            ffmpeg_exe,
            progress_hook=progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
        )
        try:
            os.remove(tmp_mp4)
        except OSError:
            logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
        if progress_hook:
            progress_hook(
                {
                    "status": "postprocessing",
                    "percent": 97,
                    "phase": "Finalising",
                    "phase_id": _phase_id("Finalising"),
                    "concat_encoder": "copy",
                }
            )
        _atomic_replace(
            fast_tmp,
            output_path,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
        )
    else:
        if progress_hook:
            progress_hook(
                {
                    "status": "postprocessing",
                    "percent": 97,
                    "phase": "Finalising",
                    "phase_id": _phase_id("Finalising"),
                    "concat_encoder": "copy",
                }
            )
        _atomic_replace(
            tmp_mp4,
            output_path,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
        )
    _verify_output_file(output_path)




def _concat_and_trim(
    files: list[str],
    output_path: str,
    offset: float,
    duration: float,
    ffmpeg_exe: str,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    video_encoder: Optional[str] = None,
) -> None:
    """Concatenate HLS segments and trim (stream copy or H.264 re-encode)."""
    if not files:
        raise RuntimeError("No HLS segments to concatenate")
    tmp_dir = os.path.dirname(files[0])
    concat_txt = os.path.join(tmp_dir, "concat.txt")
    tmp_out = os.path.join(tmp_dir, f"clip_{uuid.uuid4().hex}.mp4")

    with open(concat_txt, "w", encoding="utf8") as f:
        for seg_path in files:
            posix = seg_path.replace("\\", "/")
            f.write(f"file '{posix}'\n")

    encoder = resolve_video_encoder(video_encoder)
    phase = "Remuxing" if encoder == "copy" else "Encoding"
    if progress_hook:
        progress_hook(
            {
                "status": "postprocessing",
                "percent": 85,
                "phase": phase,
                "phase_id": _phase_id(phase),
                "speed": None,
                "eta_seconds": None,
            }
        )

    encode_args = ffmpeg_h264_encode_args(encoder)
    cmd = [ffmpeg_exe, "-y", "-loglevel", "error"]
    cmd += ["-fflags", "+genpts+igndts"]
    # CPU decode for concat demuxer; NVENC/AMF/QSV still handles encode.
    cmd += ["-f", "concat", "-safe", "0", "-i", concat_txt]
    if offset > 0.001:
        cmd += ["-ss", str(offset)]
    cmd += ["-t", str(duration)]
    if encode_args:
        cmd += encode_args
    else:
        cmd += [
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
        ]
    cmd += ["-f", "mp4", tmp_out]
    _check_pause_cancel(cancel_event, pause_event)
    _run_ffmpeg(
        cmd,
        cancel_event=cancel_event,
        pause_event=pause_event,
        register_abort=register_abort,
        progress_hook=progress_hook,
        encode_duration=duration,
        progress_from=85.0,
        progress_to=99.0,
        phase=phase,
    )
    _check_pause_cancel(cancel_event, pause_event)
    _verify_output_file(tmp_out)

    if progress_hook:
        # Reserve 99 ÔåÆ 100 for the "FinalisingÔÇª" window (atomic replace
        # of multi-GB files can take 10+ seconds on a slow disk; we want
        # the user to see explicit feedback that the bar is moving
        # through the disk-write phase, not frozen at 99).
        progress_hook(
            {
                "status": "postprocessing",
                "percent": 99,
                "phase": "Finalising",
                "phase_id": _phase_id("Finalising"),
                "speed": None,
                "eta_seconds": None,
            }
        )

    # Atomic replace when possible; copy fallback for cross-drive temp (Windows).
    # Thread the cancel/pause events and progress hook through so the
    # user gets real-time throughput feedback during a multi-GB disk
    # write and can interrupt it cleanly (the synchronous os.replace
    # fast path is uninterruptible, which is acceptable because it's
    # microseconds on the same drive; only the chunked copy needs the
    # cancel plumbing).
    _atomic_replace(
        tmp_out,
        output_path,
        cancel_event=cancel_event,
        progress_hook=progress_hook,
    )
    _verify_output_file(output_path)

    if progress_hook:
        progress_hook({"status": "downloading", "percent": 100})
        progress_hook({"status": "finished"})


def download_hls_media_clip(
    media_url: str,
    start_sec: float,
    end_sec: float,
    output_path: str,
    headers: Optional[dict] = None,
    ffmpeg_exe: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    register_temp_dir: Optional[Callable[[str], None]] = None,
    prefer_height: int = 720,
    video_encoder: Optional[str] = None,
    mp4_faststart: bool = False,
    *,
    platform: Optional[str] = None,
    origin: str = "auto",
    max_rate_bps: Optional[float] = None,
    force_copy: bool = False,
) -> None:
    """Download an HLS media playlist clip by segment (Kick m3u8 URL or Twitch variant).

    *platform* names the counter bucket the segment fetches are counted
    into (the caller knows it: Kick clips come from kick_api_service, the
    generic path from the yt-dlp HLS branch); *origin* says who asked.
    Both are labels only — they pick the rl_counter bucket and the
    counter-only governor accounting, and the download behaves
    identically either way.

    *platform* left as None falls back to ``_segment_platform(url)`` per
    segment, so an unlabelled caller still counts - it just never inflates
    a real platform's number and never claims a user's request was
    background work. *origin* defaults to "auto" because the callers above
    this entry point (the download manager) serve both the archive lane and
    user-initiated downloads, and that discriminator lives above us.
    """
    headers = headers or {}
    ceiling = _ceiling_for(max_rate_bps)
    segments, stream_info = _parse_m3u8(media_url, headers, prefer_height)
    # Compute actual total duration from parsed segments so we never
    # rely on the caller's end_sec (which may be a sentinel like 999999).
    total_duration = sum(s["duration"] for s in segments)
    # Cap end_sec at the actual media length ÔÇö prevents sentinel values
    # from inflating the duration used for ffmpeg -t and progress math.
    if end_sec > total_duration + 1.0:
        end_sec = total_duration
    duration = end_sec - start_sec
    if duration <= 0:
        raise RuntimeError(
            f"HLS trim range {start_sec}-{end_sec} results in non-positive duration"
        )
    selected, first_offset = _select_segments(segments, start_sec, end_sec)
    is_fmp4 = bool(stream_info.get("init_url"))
    # `force_copy` is the audio-only caller: the video track is thrown away one
    # step later (`_extract_hls_audio` -> `-vn`), so re-encoding it is waste —
    # measured 2026-11-10, the download manager logged "transcode detected
    # (h264_nvenc) - 600s wall-clock cap" for a row whose output was a 20 s .m4a.
    # It must bypass resolve_concat_encoder, which deliberately discards an
    # explicit "copy" (see ytdlp_ffmpeg.resolve_concat_encoder).
    playlist_encoder = (
        "copy"
        if is_fmp4 or force_copy
        else resolve_concat_encoder(stream_info, None, video_encoder)
    )
    if progress_hook and playlist_encoder != "copy":
        progress_hook(
            {
                "status": "downloading",
                "concat_encoder": playlist_encoder,
                "phase": "Encoding",
            }
        )
    selected_duration = sum(s["duration"] for s in selected)
    logger.info(
        "HLS clip %.2f-%.2fs: %d segments, %.1fs media (offset %.2fs)",
        start_sec,
        end_sec,
        len(selected),
        selected_duration,
        first_offset,
    )
    if selected_duration > duration * 2 + 120:
        logger.warning(
            "HLS clip selected %.1fs of media for %.1fs trim ÔÇö check segment selection",
            selected_duration,
            duration,
        )

    resolved_ffmpeg = ffmpeg_exe or _resolve_ffmpeg_exe()

    out_parent = os.path.dirname(os.path.abspath(output_path))
    if out_parent:
        os.makedirs(out_parent, exist_ok=True)
    # We don't use ``tempfile.TemporaryDirectory`` because we want the path
    # to be observable to the download manager (so it can be wiped on
    # cancel even if ffmpeg is killed mid-encode) and we want to register
    # ownership so concurrent downloads in the same output folder never
    # accidentally wipe each other's temp dirs.
    tmpdir = _tmpdir(prefix="hls_clip_", dir=out_parent or None)
    if register_temp_dir:
        try:
            register_temp_dir(tmpdir)
        # survival guarantee for register_pp_state callback ÔÇö arbitrary callback
        except Exception:
            # best-effort ÔÇö register_temp_dir(tmpdir)
            logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    try:
        first_path: Optional[str] = None
        init_path: Optional[str] = None
        if selected:
            first_path = _download_one_segment(
                0,
                selected[0],
                headers,
                tmpdir,
                cancel_event,
                pause_event,
                platform=platform,
                origin=origin,
                ceiling=ceiling,
            )
            if is_fmp4:
                init_path = _download_one_segment(
                    -1,
                    {"url": stream_info["init_url"]},
                    headers,
                    tmpdir,
                    cancel_event,
                    pause_event,
                    platform=platform,
                    origin=origin,
                    ceiling=ceiling,
                )
            elif _is_fragmented_mp4_segment(first_path):
                raise RuntimeError(
                    "HLS playlist contains fragmented MP4 media without "
                    "#EXT-X-MAP initialization data"
                )
            probe_info = probe_segment_codec(first_path, resolved_ffmpeg)
        else:
            probe_info = {}
        hls_encoder = (
            "copy"
            if is_fmp4 or force_copy
            else resolve_concat_encoder(stream_info, probe_info, video_encoder)
        )
        logger.info(
            "HLS concat: %s (playlist=%s, probe=%s)",
            hls_encoder,
            stream_info or {},
            probe_info or {},
        )
        if progress_hook:
            progress_hook(
                {
                    "status": "downloading",
                    "concat_encoder": hls_encoder,
                    "phase": "Remuxing" if hls_encoder == "copy" else "Encoding",
                }
            )
        if hls_encoder == "copy":
            _progressive_hls_copy_to_mp4(
                selected,
                headers,
                tmpdir,
                output_path,
                first_offset,
                duration,
                resolved_ffmpeg,
                progress_hook=progress_hook,
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                first_segment_path=first_path,
                mp4_faststart=mp4_faststart,
                input_format="mp4" if is_fmp4 else "mpegts",
                init_path=init_path,
                platform=platform,
                origin=origin,
                ceiling=ceiling,
            )
            if progress_hook:
                progress_hook({"status": "downloading", "percent": 100})
                progress_hook({"status": "finished"})
            return

        files = (
            _download_segments(
                selected[1:],
                headers,
                tmpdir,
                progress_hook,
                cancel_event,
                pause_event,
                index_offset=1,
                platform=platform,
                origin=origin,
                ceiling=ceiling,
            )
            if len(selected) > 1
            else []
        )
        if first_path:
            files = [first_path, *files]
        _concat_and_trim(
            files,
            output_path,
            first_offset,
            duration,
            resolved_ffmpeg,
            progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            video_encoder=hls_encoder,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


#: Extensions that use an MP4-family container. The container cannot carry
#: MPEG-1 Layer III, which is why "mp3" and ".m4a" are not a pair.
_MP4_FAMILY_EXTS = (".m4a", ".mp4", ".m4v", ".mov")


def _audio_encode_args(
    audio_codec: Optional[str],
    output_path: Optional[str] = None,
) -> list[str]:
    """ffmpeg args that turn a muxed clip into the requested audio-only file.

    "copy" is the reason this exists: the clip we muxed already carries the
    platform's AAC, so a stream copy writes it with NO second generation.
    Every other codec re-encodes, which is what the old code did
    unconditionally (libmp3lame 192k) and what a source-separation corpus
    cannot undo.

    *output_path* makes the encoder follow the CONTAINER when no codec is
    named, and refuses an impossible pair before ffmpeg is spawned. Measured
    2026-11-10: `-acodec libmp3lame` into `x.m4a` exits EINVAL (-22) with
    "[ipod @ ...] Could not find tag for codec mp3 in stream #0, codec not
    currently supported in container", which the lane's arm read as 28/30
    audio-only pulls dying at 99 %. An m4a output with no codec named means
    AAC passthrough (the container's own codec); a `.mp3` output keeps the
    historical libmp3lame 192k.
    """
    codec = (audio_codec or "").strip().lower()
    ext = os.path.splitext(output_path or "")[1].lower()
    if codec == "copy" and ext and ext not in _MP4_FAMILY_EXTS + (".mkv", ".ts"):
        raise ValueError(
            f"audio_codec=copy cannot be written to {ext}; use .m4a/.mp4 "
            f"(AAC passthrough), .mkv/.ts, or name a real codec"
        )
    if codec == "mp3" and ext in _MP4_FAMILY_EXTS:
        raise ValueError(
            f"audio_codec=mp3 cannot be written to an MP4-family container "
            f"({ext}); ask for 'copy' (AAC passthrough) or write a .mp3"
        )
    # Every codec's ffmpeg shape lives in services.audio_format - the ONE
    # table (an omitted codec follows the output container there too).
    from services.audio_format import audio_ffmpeg_args

    return audio_ffmpeg_args(codec or None, output_path)


def _extract_hls_audio(
    video_path: str,
    output_path: str,
    ffmpeg_exe: Optional[str] = None,
    audio_codec: Optional[str] = None,
) -> None:
    """Strip the video track from an HLS clip mux into the requested codec."""
    resolved = ffmpeg_exe or _resolve_ffmpeg_exe()
    _run_ffmpeg(
        [resolved, "-y", "-i", video_path, *_audio_encode_args(audio_codec, output_path), output_path],
        cancel_event=None,
        pause_event=None,
        register_abort=None,
    )
    _verify_output_file(output_path)


def _ffmpeg_input_headers(headers: dict) -> list[str]:
    if not headers:
        return []
    return ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]


def _refresh_progressive_url(
    old_url: str, start_sec: float, end_sec: float,
) -> Optional[tuple[str, dict]]:
    """Re-extract a fresh muxed URL for the same video, or None.

    googlevideo URLs carry `expire=` and are bound to the client IP, so a trim
    started from an extraction older than the URL lives gets HTTP 403 on every
    range. The only fix is a NEW extraction; `cached_extract_info` caches per
    (video, client), so a cache hit would hand back the same dead URL — the
    workaround is to extract with a fresh options dict that bypasses the cache.
    """
    vid = None
    if not vid:
        try:
            from services.youtube_innertube import extract_video_id as _ev

            vid = _ev(old_url)
        except Exception as _swallowed:
            logger.debug("extract_video_id failed for %r: %s, old_url", _swallowed)
            return None
    if not vid:
        return None
    try:
        from services.youtube_innertube import extract_video_id as _ev2

        fresh_url = f"https://www.youtube.com/watch?v={vid}"
        opts = youtube_preview_ytdl_opts(fresh_url)
        # Bypass the process cache: the cached entry is what expired.
        opts["_no_cache"] = True
        info = _extract_hls_info(fresh_url, opts)
        muxed = next(
            (f for f in (info.get("formats") or [])
             if _is_muxed_progressive(f) and f.get("url")),
            None,
        )
        if not muxed:
            return None
        return muxed["url"], (muxed.get("http_headers") or info.get("http_headers") or {})
    except Exception:
        logger.debug("ytdlp_hls: progressive re-extract failed", exc_info=True)
    return None


def _fmt_int(fmt: dict, *keys: str) -> Optional[int]:
    for k in keys:
        v = (fmt or {}).get(k)
        if v:
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return None


def _fmt_float(fmt: dict, *keys: str) -> Optional[float]:
    for k in keys:
        v = (fmt or {}).get(k)
        if v:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _download_progressive_clip(
    media_url: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    headers: Optional[dict] = None,
    ffmpeg_exe: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    prefer_height: int = 720,
    video_encoder: Optional[str] = None,
    mp4_faststart: bool = False,
    audio_only: bool = False,
    force_copy: bool = False,
    ceiling: Optional[RateCeiling] = None,
    audio_codec: Optional[str] = None,
    # The stream's own size/length. Without them the byte-range seek cannot be
    # computed and ffmpeg seeks googlevideo directly (403 on a long VOD).
    stream_bytes: Optional[int] = None,
    stream_duration: Optional[float] = None,
) -> None:
    """Trim a direct MP4 URL (YouTube adaptiveFormats) via ffmpeg."""
    del prefer_height
    duration = max(0.1, end_sec - start_sec)
    resolved = ffmpeg_exe or _resolve_ffmpeg_exe()
    tmpdir: Optional[str] = None
    media_input = media_url
    ss = start_sec
    # NAME the stream's own length and size, or the range path cannot help:
    # without them `_googlevideo_byte_range` returns None and ffmpeg seeks the
    # URL directly, which googlevideo refuses with 403 on a long VOD
    # ("Output file does not contain any stream", measured 2026-11-23 on an
    # 11 h YouTube VOD at t=6800s). The byte-range path fetches exactly the
    # moof window that covers the trim instead.
    # NAME the stream's own length/size when the caller has them, so the range
    # path can compute the window; otherwise fall back to what the URL carries.
    media_rng = _googlevideo_byte_range(
        media_url, start_sec, end_sec,
        clen_bytes=stream_bytes, duration_sec=stream_duration,
    )
    if media_rng is not None:
        try:
            tmpdir = _tmpdir(prefix="prog_clip_")
            media_input = os.path.join(tmpdir, "in.mp4")
            ss = _fetch_googlevideo_window_local(
                media_url, start_sec, end_sec, headers, media_input, cancel_event,
                ceiling=ceiling,
            )
        except StaleGooglevideoUrl:
            # GOOGLEVIDEO URLS EXPIRE (and are IP-bound). Re-extracting is the
            # documented remedy — the exception exists to tell callers exactly
            # that — but nothing on this path acted on it, so a long VOD trim
            # died with "Output file does not contain any stream" whenever the
            # extraction was a few minutes old (measured 2026-11-23).
            logger.info(
                "ytdlp_hls: googlevideo URL expired; re-extracting for the trim",
            )
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
                tmpdir = None
            try:
                fresh = _refresh_progressive_url(media_url, start_sec, end_sec)
            except Exception:
                logger.debug("ytdlp_hls: refresh failed", exc_info=True)
                fresh = None
            if fresh:
                media_url, headers = fresh
                media_rng = _googlevideo_byte_range(media_url, start_sec, end_sec)
                if media_rng is not None:
                    tmpdir = _tmpdir(prefix="prog_clip_")
                    media_input = os.path.join(tmpdir, "in.mp4")
                    try:
                        ss = _fetch_googlevideo_window_local(
                            media_url, start_sec, end_sec, headers, media_input,
                            cancel_event, ceiling=ceiling,
                        )
                    except Exception:
                        shutil.rmtree(tmpdir, ignore_errors=True)
                        tmpdir = None
                        media_input = media_url
                        ss = start_sec
        except Exception:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
                tmpdir = None
            media_input = media_url
            ss = start_sec
    cmd = [resolved, "-y", "-hide_banner", "-loglevel", "error"]
    if not media_rng:
        cmd += _ffmpeg_input_headers(headers or {})
    cmd += ["-ss", str(ss), "-i", media_input, "-t", str(duration)]
    if audio_only:
        cmd += [*_audio_encode_args(audio_codec, output_path), output_path]
    elif force_copy:
        # Muxed progressive MP4 (e.g. YouTube itag 18) is already H.264/AAC;
        # stream-copy avoids a 3× re-encode size penalty.
        cmd += ["-c", "copy", "-movflags", "+faststart", output_path]
    else:
        enc_args = ffmpeg_h264_encode_args(video_encoder or "copy")
        if enc_args:
            cmd += enc_args
        else:
            cmd += ["-c", "copy"]
        if mp4_faststart:
            cmd += ["-movflags", "+faststart"]
        cmd.append(output_path)
    if progress_hook:
        progress_hook(
            {
                "status": "downloading",
                "percent": 5,
                "phase": "Downloading",
                "phase_id": _phase_id("Downloading"),
            }
        )
    try:
        _run_ffmpeg(
            cmd,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            progress_hook=progress_hook,
            encode_duration=duration,
            progress_from=10.0,
            progress_to=92.0,
            phase="Remuxing" if (video_encoder or "copy") == "copy" else "Encoding",
        )
        _verify_output_file(output_path)
        if progress_hook:
            progress_hook(
                {
                    "status": "postprocessing",
                    "percent": 99,
                    "phase": "Finalising",
                    "phase_id": _phase_id("Finalising"),
                }
            )
            progress_hook({"status": "finished"})
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _dur_sec_from_googlevideo_url(url: str) -> Optional[float]:
    m = re.search(r"[?&]dur=([\d.]+)", url or "", re.I)
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    return v if v > 0 else None


def _clen_dur_from_googlevideo_url(url: str) -> tuple[Optional[int], Optional[float]]:
    """Parse clen/dur from query params or embedded sgovp blob."""
    from urllib.parse import unquote

    from services.size_estimate import _clen_bytes_from_url

    clen = _clen_bytes_from_url(url)
    dur = _dur_sec_from_googlevideo_url(url)
    if clen and dur:
        return clen, dur
    m = re.search(r"[?&]sgovp=([^&]+)", url or "", re.I)
    if m:
        blob = unquote(m.group(1))
        if not clen:
            cm = re.search(r"clen=(\d+)", blob, re.I)
            if cm:
                try:
                    clen = int(cm.group(1))
                except ValueError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
        if not dur:
            dm = re.search(r"dur=([\d.]+)", blob, re.I)
            if dm:
                try:
                    dur = float(dm.group(1))
                except ValueError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    return clen, dur


def _resolve_googlevideo_clen(
    url: str,
    fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
) -> Optional[int]:
    """clen: URL/sgovp → format filesize → tbr×duration estimate."""
    clen, _dur = _clen_dur_from_googlevideo_url(url)
    if clen:
        return clen
    if fmt:
        fs = fmt.get("filesize") or fmt.get("filesize_approx")
        if fs:
            try:
                return int(fs)
            except (TypeError, ValueError):
                logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
        tbr = fmt.get("tbr")
        dur = fmt.get("duration") or vod_duration
        if tbr and dur:
            try:
                return int(float(tbr) * 1000.0 / 8.0 * float(dur))
            except (TypeError, ValueError):
                logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    return None


def _resolve_googlevideo_dur(
    url: str,
    fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
) -> Optional[float]:
    """duration: URL/sgovp → format duration → session vod_duration."""
    _clen, dur = _clen_dur_from_googlevideo_url(url)
    if dur:
        return dur
    if fmt:
        raw = fmt.get("duration")
        if raw:
            try:
                v = float(raw)
                if v > 0:
                    return v
            except (TypeError, ValueError):
                logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    if vod_duration and vod_duration > 0:
        return float(vod_duration)
    return None


def _googlevideo_byte_range(
    url: str,
    start_sec: float,
    end_sec: float,
    *,
    clen_bytes: Optional[int] = None,
    duration_sec: Optional[float] = None,
    fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
) -> Optional[tuple[int, int]]:
    """Byte range covering [start_sec, end_sec] with keyframe lead-in."""
    clen = clen_bytes or _resolve_googlevideo_clen(url, fmt, vod_duration)
    dur = duration_sec or _resolve_googlevideo_dur(url, fmt, vod_duration)
    if not clen or not dur:
        return None
    clip = max(0.1, end_sec - start_sec)
    lead = min(start_sec, 3.0)
    t0 = max(0.0, start_sec - lead)
    # 8s covers googlevideo's 2-4s fragments so the window ends on a
    # complete moof (the trailing truncated fragment is trimmed downstream);
    # if a stream ever uses >8s fragments, the crop comes up short — upgrade path
    # is re-fetching with a doubled margin when the mux output is shorter than clip.
    t1 = min(dur, end_sec + max(clip * 0.08, 8.0))
    b0 = int(clen * (t0 / dur))
    b1 = min(clen - 1, int(clen * (t1 / dur)))
    if t0 == 0.0:
        # The linear estimate ignores the moov/init fixed overhead (the video
        # moov + sample tables alone run ~235KB), so an early window can end
        # inside the sample tables with ZERO media samples (mux output silently
        # audio-only). Pull at least the init head for video streams; audio
        # (small EBML/moov head, tight per-URL byte budget) keeps the linear
        # estimate. -t truncates at mux time and _trim_fragmented_tail removes
        # any trailing partial fragment. The head cap must be a real head size
        # (moov ~235KB + margin), NOT _INIT_PREFIX_BYTES — that 5MB prefix cap
        # made min(clen-1, 5MB) collapse to the whole file for small VODs
        # (clen < 5MB), silently turning every early-window trim into a
        # full-file fetch.
        is_audio_only = bool(fmt) and (fmt.get("vcodec") in (None, "none"))
        if not is_audio_only:
            b1 = max(b1, min(clen - 1, _INIT_HEAD_BYTES))
    if b1 <= b0:
        return None
    return b0, b1


# moov + sample tables head for early-window trims (~235KB + margin). If a
# stream ever has a bigger init box, the yt-dlp section fallback covers it.
_INIT_HEAD_BYTES = 350_000
_INIT_PREFIX_BYTES = 5_000_000
_INIT_BOX_BYTES = 2_097_152
# googlevideo CDN rejects some large mid-file Range spans — split fetches
_GOOGLEVIDEO_RANGE_CHUNK_BYTES = 1 * 1024 * 1024
# ~16MB cap on contiguous Range from byte 0 — use init+media concat beyond this
_GOOGLEVIDEO_MAX_FROM_ZERO_BYTES = 16 * 1024 * 1024
# Multi-connection fetch for large background jobs (full-VOD warm) — bounded to avoid CDN 403s.
_GOOGLEVIDEO_PARALLEL_MIN_BYTES = 4 * 1024 * 1024
_GOOGLEVIDEO_PARALLEL_MAX_WORKERS = 4
# stale-URL detection probes a 16KB span — any per-stream range cap
# (audio ~32-160KB) clears it, while a genuinely expired URL 403s on ANY span.
# Upgrade path: carry the per-format cap from the itag parse and probe with it.
_GOOGLEVIDEO_STALE_PROBE_BYTES = 16 * 1024
# Bisect depth cap: a dead URL is detected after one probe, so this only guards
# pathological CDN behavior — never recurse past it on the same URL.
_GOOGLEVIDEO_BISECT_MAX_DEPTH = 12


def _range_lead_sec(url: str, byte_start: int) -> float:
    from services.size_estimate import _clen_bytes_from_url

    clen = _clen_bytes_from_url(url)
    dur = _dur_sec_from_googlevideo_url(url)
    if not clen or not dur:
        return 0.0
    return max(0.0, byte_start / clen * dur)


def _fetch_googlevideo_range_once(
    url: str,
    byte_range: tuple[int, int],
    headers: Optional[dict],
    dest: str,
    cancel_event: Optional[threading.Event] = None,
    *,
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """Single HTTP Range request to a local file.

    MEASURED 2026-10-12 (the user's preview, `window hls mux attempt 0/1/2`):
    googlevideo closes the body after ~1.9 KB when the span is asked for over
    FORCED HTTP/3 (QUIC) on these signed, IPv6-bound URLs -
    `truncated Range 0-1048576: got 1915 expected 1048577`, three attempts in a
    row, on a URL that is NOT stale: the very same URL then served 5.3 MB
    through the fallback resource path seconds later. A short body is therefore
    a TRANSPORT failure. Re-extracting (what StaleGooglevideoUrl makes callers
    do) cannot fix a transport, so retry the IDENTICAL span over negotiated
    HTTP before declaring it truncated.
    """
    for http_version in _googlevideo_transports(url):
        try:
            _fetch_googlevideo_range_try(
                url, byte_range, headers, dest, http_version, cancel_event,
                ceiling=ceiling,
            )
            return
        except GooglevideoTruncatedBody:
            continue
    raise GooglevideoTruncatedBody(
        f"truncated Range {byte_range[0]}-{byte_range[1]} on every transport "
        f"for {url[:80]}",
    )


def _googlevideo_transports(url: str) -> list[Optional[str]]:
    """Transports to try for one span, cheapest-broken first.

    HTTP/3 stays first: it is what googlevideo wants and it works most of the
    time. `None` lets curl_cffi negotiate HTTP/2, which is the fallback for the
    QUIC-closes-early case measured above.
    """
    if "googlevideo.com" in url:
        return ["v3", None]
    return [None]


def _fetch_googlevideo_range_try(
    url: str,
    byte_range: tuple[int, int],
    headers: Optional[dict],
    dest: str,
    http_version: Optional[str],
    cancel_event: Optional[threading.Event] = None,
    *,
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """One Range request on ONE transport. Raises on short bodies; never retries.
    """
    b0, b1 = byte_range
    hdrs = dict(headers or {})
    hdrs["Range"] = f"bytes={b0}-{b1}"
    try:
        from curl_cffi import requests as cffi_requests

        resp = cffi_requests.get(
            url,
            headers=hdrs,
            impersonate="chrome",
            stream=True,
            timeout=(10, 180),
            http_version=http_version,
        )
    except ImportError:
        resp = requests.get(url, headers=hdrs, stream=True, timeout=180)
    if resp.status_code in (403, 404, 410):
        raise StaleGooglevideoUrl(
            f"googlevideo URL expired HTTP {resp.status_code} for {url[:80]}",
        )
    resp.raise_for_status()
    # Half-chunk guard: Content-Length shorter than half the requested range
    # means the CDN closed the body early (throttled). Detect on the header
    # so we fail before writing a silently short file to disk.
    cl = int(resp.headers.get("Content-Length") or 0)
    expected_min = b1 - b0 + 1
    if cl and cl < expected_min // 2:
        raise GooglevideoTruncatedBody(
            f"truncated Range {b0}-{b1}: got {cl} expected {expected_min}",
        )
    expected = None
    cr = resp.headers.get("content-range") or ""
    try:
        # Content-Range: bytes 0-5242880/61360718 -> expected body 5242881
        if cr.startswith("bytes ") and "-" in cr:
            span, _total = cr[6:].split("/", 1)
            _lo, hi = span.split("-", 1)
            expected = int(hi) - int(_lo) + 1
    except (TypeError, ValueError):
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    written = 0
    with open(dest, "wb") as out:
        for chunk in resp.iter_content(256 * 1024):
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("Download cancelled by user")
            if chunk:
                written += len(chunk)
                out.write(chunk)
                if ceiling is not None:
                    ceiling.pace(len(chunk))
    if expected is not None and written < expected:
        # googlevideo throttled URLs close the connection mid-body (206 with a
        # short body) — a silently truncated file muxes to audio-only. Treat as
        # a failed fetch so the caller retries/bisects instead of accepting it.
        raise GooglevideoTruncatedBody(
            f"googlevideo response truncated HTTP {resp.status_code} for {url[:80]}",
        )


def _is_stale_googlevideo_error(exc: Exception) -> bool:
    if isinstance(exc, StaleGooglevideoUrl):
        return True
    resp = getattr(exc, "response", None)
    return bool(resp is not None and getattr(resp, "status_code", 0) in (403, 404, 410))


def _fetch_googlevideo_span_resilient(
    url: str,
    byte_range: tuple[int, int],
    headers: Optional[dict],
    dest: str,
    cancel_event: Optional[threading.Event] = None,
    *,
    _depth: int = 0,
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """Fetch a byte span; bisect on transport errors, fail fast on expired URLs."""
    b0, b1 = byte_range
    if _depth > _GOOGLEVIDEO_BISECT_MAX_DEPTH:
        raise StaleGooglevideoUrl(
            f"googlevideo bisect depth exceeded for {url[:80]}"
        ) from None
    try:
        _fetch_googlevideo_range_once(
            url, byte_range, headers, dest, cancel_event, ceiling=ceiling,
        )
        return
    except Exception as exc:
        stale = _is_stale_googlevideo_error(exc)
        if stale:
            # googlevideo 403s ranges above a per-stream size cap
            # (audio often rejects >32-160KB) — that is NOT a stale URL. Only
            # spans small enough to clear any cap count as genuinely expired.
            if b1 - b0 <= 64 * 1024:
                raise StaleGooglevideoUrl(str(exc)) from exc
            # A size-cap 403 accepts a small span; a genuinely expired URL 403s
            # on ANY span. Probe once so dead URLs raise immediately instead of
            # bisecting the whole span tree — every bisect level re-fetches the
            # same expired URL (observed 5+ deep in production logs).
            probe = f"{dest}.probe"
            try:
                _fetch_googlevideo_range_once(
                    url,
                    (b0, min(b1, b0 + _GOOGLEVIDEO_STALE_PROBE_BYTES)),
                    headers,
                    probe,
                    cancel_event,
                )
            except Exception as probe_exc:
                raise StaleGooglevideoUrl(str(exc)) from probe_exc
            finally:
                if os.path.isfile(probe):
                    os.remove(probe)
            logger.debug(
                "googlevideo range 403 on %d-byte span (probe ok), bisecting: %s",
                b1 - b0,
                exc,
            )
        elif b1 - b0 < 256 * 1024:
            if b0 > 0 and os.path.isfile(dest) and os.path.getsize(dest) >= 65536:
                logger.debug("googlevideo span tail dropped %d-%d: %s", b0, b1, exc)
                return
            raise
        mid = (b0 + b1) // 2
        part = f"{dest}.hi"
        try:
            _fetch_googlevideo_span_resilient(
                url,
                (b0, mid),
                headers,
                dest,
                cancel_event,
                _depth=_depth + 1,
                ceiling=ceiling,
            )
            _fetch_googlevideo_span_resilient(
                url,
                (mid + 1, b1),
                headers,
                part,
                cancel_event,
                _depth=_depth + 1,
                ceiling=ceiling,
            )
            with open(dest, "ab") as out, open(part, "rb") as src:
                shutil.copyfileobj(src, out)
        finally:
            if os.path.isfile(part):
                os.remove(part)


def _fetch_googlevideo_range(
    url: str,
    byte_range: tuple[int, int],
    headers: Optional[dict],
    dest: str,
    cancel_event: Optional[threading.Event] = None,
    max_workers: int = _GOOGLEVIDEO_PARALLEL_MAX_WORKERS,
    *,
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """HTTP Range fetch of a googlevideo slice to a local file.

    ``max_workers`` DEFAULTS TO PARALLEL. It used to default to 1, which made
    the serial 1 MB loop below the path every caller except
    ``_fetch_googlevideo_window_local`` took — including the deep-seek
    (``_concat_googlevideo_init_media``) and prefix-cache paths, which pass no
    width at all.

    MEASURED 2026-11-15 against the real provider (itag 401, 2160p, same byte
    window, sha256 of the output identical in every arm):

        12 MB window   max_workers=1  2 235 ms  5.37 MB/s
                       max_workers=4    734 ms 16.35 MB/s   3.04x
         8 MB window   max_workers=1  1 391 ms
                       max_workers=4    329 ms                4.23x
                       max_workers=8    282 ms                4.93x
                       max_workers=16   297 ms   (no further gain)
         4 MB window   max_workers=1  1 093 ms
                       max_workers=4    250 ms                4.37x
         2 MB window   max_workers=1    485 ms   (below the parallel floor)

    So googlevideo does NOT throttle per connection at these widths: the serial
    loop was pure loss, and 4 is where the curve flattens (16 is *slower* than
    8, so more sockets buy nothing). ``_GOOGLEVIDEO_PARALLEL_MIN_BYTES`` keeps
    small slices serial because 2 MB measured worse parallel — that floor is the
    provider's own handshake cost, not a cap on our work.
    """
    b0, b1 = byte_range
    if b1 - b0 <= _GOOGLEVIDEO_RANGE_CHUNK_BYTES:
        _fetch_googlevideo_span_resilient(
            url, byte_range, headers, dest, cancel_event, ceiling=ceiling,
        )
        return

    total = b1 - b0 + 1
    workers = min(
        max(1, max_workers),
        max(1, total // _GOOGLEVIDEO_RANGE_CHUNK_BYTES),
    )
    if workers > 1 and total >= _GOOGLEVIDEO_PARALLEL_MIN_BYTES:
        # parallel chunk fetch uses more of the user's bandwidth/CPU for
        # large background jobs (full-VOD warm). Each worker still does resilient
        # 1MB sub-chunks so transient CDN errors are handled inside the slice.
        #
        # The worker workspace is DETERMINISTIC (keyed on the destination path
        # and the window) instead of a fresh mkdtemp per call, and it is only
        # removed on SUCCESS. mkdtemp here meant one failed worker threw away
        # every byte the other workers had already fetched — a 3-of-4 failure
        # cost a full re-download of the span. Each worker file now carries its
        # own ``.span`` marker, so a re-entry with the SAME split resumes per
        # worker and a DIFFERENT split is discarded by the marker rather than
        # spliced.
        par_dir = f"{dest}.par-{b0}-{b1}"
        try:
            os.makedirs(par_dir, exist_ok=True)
            try:
                per_worker = total // workers
                part_files = [os.path.join(par_dir, f"part_{i}") for i in range(workers)]
                part_ranges: list[tuple[int, int]] = []
                for i in range(workers):
                    start = b0 + i * per_worker
                    end = b1 if i == workers - 1 else start + per_worker - 1
                    part_ranges.append((start, end))

                def _download_part(idx: int) -> None:
                    if cancel_event is not None and cancel_event.is_set():
                        raise CancelledError("Download cancelled by user")
                    _fetch_googlevideo_range(
                        url,
                        part_ranges[idx],
                        headers,
                        part_files[idx],
                        cancel_event,
                        max_workers=1,
                        ceiling=ceiling,
                    )

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    list(pool.map(_download_part, range(workers)))
                with open(dest, "wb") as out:
                    for pf in part_files:
                        with open(pf, "rb") as src:
                            shutil.copyfileobj(src, out)
            finally:
                # Only a COMPLETE span removes the workspace; a failure keeps it
                # so the next attempt resumes instead of restarting. A stale dir
                # is reaped by the cache-root scratch reaper.
                if all(
                    os.path.isfile(os.path.join(par_dir, f"part_{i}"))
                    for i in range(workers)
                ) and os.path.isfile(dest):
                    shutil.rmtree(par_dir, ignore_errors=True)
            return
        except StaleGooglevideoUrl:
            # some googlevideo hosts reject concurrent ranges from one
            # IP (403) while serial 1MB spans succeed — retry the whole span
            # sequentially before declaring the URL stale.
            logger.debug("googlevideo parallel fetch 403, retrying sequentially")
            if os.path.isfile(dest):
                try:
                    os.remove(dest)
                except OSError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)

    # SEQUENTIAL PATH (small spans, and the fallback when a host 403s parallel
    # ranges). It used to `open(dest, "wb")` and start at b0 every time, so a
    # call that died at 90 % — a CDN blip, a cancelled preview, a bisect — threw
    # the bytes away and the retry paid for them again. Now the bytes land in
    # ``dest + ".part"`` beside a ``.span`` marker naming the window they belong
    # to, and a re-entry with the SAME window resumes at the byte already on
    # disk. The marker is what makes it safe: a ``.part`` from a DIFFERENT
    # window (or none) is discarded instead of being spliced.
    part_path = dest + ".part"
    span_path = dest + ".span"
    want_span = f"{b0}-{b1}"
    resume_at = b0
    try:
        if (
            os.path.isfile(part_path)
            and os.path.isfile(span_path)
            and open(span_path, encoding="utf-8").read().strip() == want_span
        ):
            on_disk = os.path.getsize(part_path)
            if 0 <= on_disk <= total:
                resume_at = b0 + on_disk
    except OSError:
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    if resume_at == b0:
        # No usable partial: start clean and claim the window.
        with open(span_path, "w", encoding="utf-8") as fh:
            fh.write(want_span)
        with open(part_path, "wb"):
            pass
    elif resume_at > b0:
        logger.debug(
            "googlevideo range resume %d-%d at byte %d (%d already on disk)",
            b0, b1, resume_at, resume_at - b0,
        )
    done = False
    try:
        pos = resume_at
        while pos <= b1:
            end = min(pos + _GOOGLEVIDEO_RANGE_CHUNK_BYTES, b1)
            part = f"{dest}.chunk"
            try:
                _fetch_googlevideo_span_resilient(
                    url,
                    (pos, end),
                    headers,
                    part,
                    cancel_event,
                    ceiling=ceiling,
                )
                with open(part_path, "ab") as out, open(part, "rb") as src:
                    shutil.copyfileobj(src, out)
            except Exception as exc:
                on_disk = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
                if (
                    on_disk >= 65536
                    and end >= b1 - _GOOGLEVIDEO_RANGE_CHUNK_BYTES
                ):
                    logger.debug(
                        "googlevideo range tail skipped %d-%d: %s", pos, end, exc
                    )
                    break
                raise
            finally:
                if os.path.isfile(part):
                    os.remove(part)
            pos = end + 1
        done = True
    finally:
        if done:
            os.replace(part_path, dest)
            if os.path.isfile(span_path):
                os.remove(span_path)
        # On FAILURE the `.part` and its `.span` marker are KEPT on purpose —
        # that is the whole point of the resume: the next call for the same
        # window starts at the byte this one reached.


def _grow_googlevideo_prefix_cache(
    url: str,
    headers: Optional[dict],
    cache_path: str,
    need_byte_end: int,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Grow a byte-indexed googlevideo prefix file through need_byte_end."""
    cache = Path(cache_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    have_end = cache.stat().st_size - 1 if cache.is_file() else -1
    if have_end >= need_byte_end:
        return
    start_b = max(0, have_end + 1)
    part = f"{cache_path}.grow"
    try:
        _fetch_googlevideo_range(
            url, (start_b, need_byte_end), headers, part, cancel_event
        )
        mode = "ab" if have_end >= 0 else "wb"
        with open(cache_path, mode) as out, open(part, "rb") as src:
            shutil.copyfileobj(src, out)
    finally:
        if os.path.isfile(part):
            os.remove(part)
    if not cache.is_file() or cache.stat().st_size < 65536:
        raise RuntimeError("googlevideo prefix cache grow failed")


def _concat_googlevideo_init_media(
    url: str,
    media: tuple[int, int],
    headers: Optional[dict],
    dest: str,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Deep seek: init box + media byte window (concat) — avoids 16MB-from-zero CDN cap."""
    mb0, mb1 = media
    tmp = _tmpdir(prefix="gv_deep_")
    try:
        init_p = os.path.join(tmp, "init.mp4")
        media_p = os.path.join(tmp, "media.mp4")
        init_end = min(_INIT_BOX_BYTES, max(mb0 - 1, 0))
        if init_end > 0:
            _fetch_googlevideo_range(url, (0, init_end), headers, init_p, cancel_event)
        _fetch_googlevideo_range(url, (mb0, mb1), headers, media_p, cancel_event)
        if init_end > 0 and os.path.isfile(init_p) and os.path.getsize(init_p) > 256:
            clist = os.path.join(tmp, "c.txt")
            with open(clist, "w", encoding="utf-8") as f:
                for p in (init_p, media_p):
                    f.write(f"file '{p.replace(chr(92), '/')}'\n")
            ff = _resolve_ffmpeg_exe()
            _run_ffmpeg(
                [
                    ff,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    clist,
                    "-c",
                    "copy",
                    dest,
                ]
            )
        elif os.path.isfile(media_p):
            shutil.copyfile(media_p, dest)
        else:
            raise RuntimeError("googlevideo deep window fetch produced no data")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _trim_fragmented_tail(path: str) -> None:
    """Cut a from-zero googlevideo slice at the last complete MP4 box.

    Byte ranges derived from clen/dur can land mid-fragment, truncating the
    trailing moof/trun; ffmpeg then fails with "corrupted TRUN atom" when
    opening the slice. Walking the top-level box chain and truncating at the
    last complete box end makes the slice openable. No-op for EBML (webm) or
    clean slices.

    A partial trailing *mdat* is decodable and must be kept: classic
    (progressive) MP4s are ftyp+moov+one giant 64-bit mdat, and every
    byte-range slice ends inside that mdat — cutting it empties the file.
    """
    try:
        size = os.path.getsize(path)
        with open(path, "r+b") as fh:
            o = 0
            last_end = 0
            while o + 8 <= size:
                fh.seek(o)
                raw = fh.read(8)
                box_size = int.from_bytes(raw[:4], "big")
                box_type = raw[4:8]
                if box_size == 1:  # 64-bit extended size
                    if o + 16 > size:
                        break
                    fh.seek(o + 8)
                    box_size = int.from_bytes(fh.read(8), "big")
                elif box_size == 0:  # box extends to EOF
                    box_size = size - o
                if box_size < 8 or o + box_size > size:
                    # Incomplete trailing box: cut a partial moof (corrupted
                    # TRUN), but never a partial mdat (decodable; progressive
                    # files end inside mdat by construction) and never at
                    # offset 0 (EBML/webm audio has no valid mp4 box chain).
                    if last_end > 0 and box_type != b"mdat":
                        fh.truncate(last_end)
                    break
                o += box_size
                last_end = o
    except OSError:
        logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)


def _fetch_googlevideo_window_local(
    url: str,
    start_sec: float,
    end_sec: float,
    headers: Optional[dict],
    dest: str,
    cancel_event: Optional[threading.Event] = None,
    prefix_cache: Optional[str] = None,
    *,
    fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
    max_workers: int = 4,
    ceiling: Optional[RateCeiling] = None,
) -> float:
    """Fetch a seekable local googlevideo window; return ffmpeg -ss for the clip start."""
    media = _googlevideo_byte_range(
        url,
        start_sec,
        end_sec,
        fmt=fmt,
        vod_duration=vod_duration,
    )
    if not media:
        raise RuntimeError("no googlevideo byte range for clip window")
    _mb0, mb1 = media
    if _mb0 > _GOOGLEVIDEO_MAX_FROM_ZERO_BYTES:
        _concat_googlevideo_init_media(url, media, headers, dest, cancel_event)
        return start_sec
    if prefix_cache:
        _grow_googlevideo_prefix_cache(url, headers, prefix_cache, mb1, cancel_event)
        shutil.copyfile(prefix_cache, dest)
        _trim_fragmented_tail(dest)
        return start_sec
    _fetch_googlevideo_range(
        url, (0, mb1), headers, dest, cancel_event, max_workers=max_workers,
        ceiling=ceiling,
    )
    _trim_fragmented_tail(dest)
    return start_sec


def _dash_video_needs_transcode(
    video_url: str, video_fmt: Optional[dict] = None
) -> bool:
    """VP9/AV1/webm cannot be copied into MP4."""
    if video_fmt:
        ext = (video_fmt.get("ext") or "").lower()
        vc = (video_fmt.get("vcodec") or "").lower()
        if ext == "webm" or vc.startswith(("vp9", "av01")):
            return True
    u = (video_url or "").lower()
    if "mime=video%2fwebm" in u or "mime=video/webm" in u:
        return True
    if "itag/313" in u or "itag/315" in u or "itag/401" in u:
        return True
    return False


def _ffmpeg_reconnect_args() -> list[str]:
    return ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]


def _local_dash_slice_valid(path: str, *, audio: bool = False) -> bool:
    """Range-fetched googlevideo slice must look like a readable media file."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 256:
            return False
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            head = handle.read(32)
        if b"ftyp" in head:
            # AN ftp BOX IS NOT A STREAM. A mid-file byte window of a
            # progressive MP4 carries `ftyp` at its head and nothing else,
            # because the `moov` index lives at the END of the remote file:
            # measured 2026-11-23, a 262-byte "success" was exactly that, and
            # it was accepted here, handed to ffmpeg, and failed with "Output
            # file does not contain any stream". Keep a floor that a header
            # stub cannot reach but even a 2 s slice of real video passes.
            return size >= 8192
        # YouTube DASH audio is often webm-wrapped (EBML) even when muxed to m4a.
        if audio and head[:4] == b"\x1aE\xdf\xa3":
            return True
        # Mid-file DASH fragments lack ftyp — ffmpeg reads them with -ss after range fetch.
        return size >= 65536
    except OSError:
        return False


def _download_muxed_dash_clip(
    video_url: str,
    audio_url: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    headers: Optional[dict] = None,
    ffmpeg_exe: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    video_encoder: Optional[str] = None,
    mp4_faststart: bool = False,
    video_fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
    allow_remote_retry: bool = True,
    use_byte_range: bool = True,
    video_prefix_cache: Optional[str] = None,
    audio_prefix_cache: Optional[str] = None,
    ceiling: Optional[RateCeiling] = None,
) -> None:
    """Trim separate video+audio googlevideo URLs and mux to MP4 or MPEG-TS."""
    duration = max(0.1, end_sec - start_sec)
    resolved = ffmpeg_exe or _resolve_ffmpeg_exe()
    hdr = _ffmpeg_input_headers(headers or {})
    reconnect = _ffmpeg_reconnect_args()
    probe = ["-probesize", "8M", "-analyzeduration", "2M"]
    is_ts = output_path.lower().endswith(".ts")

    # `vod_duration` USED TO BE HARDCODED 0.0 HERE, which made the parameter that
    # `_googlevideo_byte_range` accepts for this exact purpose dead code: the
    # caller knows the VOD's length (the session has it, or the ffprobe of the
    # progressive variant), and without it a googlevideo URL that carries no
    # `dur`/`clen` params and a format dict with no `filesize` yields no range at
    # all - so the mux read the stream from its START to reach `-ss start`
    # (measured 2026-11-09: a cold YouTube VOD create answered in 92 ms and
    # `playlist_ready` only at 24 318 ms).
    v_range = (
        _googlevideo_byte_range(
            video_url,
            start_sec,
            end_sec,
            fmt=video_fmt,
            vod_duration=vod_duration,
        )
        if use_byte_range
        else None
    )
    a_range = (
        _googlevideo_byte_range(
            audio_url,
            start_sec,
            end_sec,
            fmt=None,
            vod_duration=vod_duration,
        )
        if use_byte_range
        else None
    )
    tmpdir: Optional[str] = None
    v_input, a_input = video_url, audio_url
    v_ss, a_ss = start_sec, start_sec
    used_local = False
    dash_fetch_error: Optional[BaseException] = None

    if v_range and a_range:
        tmpdir = _tmpdir(prefix="dash_clip_")
        v_local = os.path.join(tmpdir, "v.mp4")
        a_local = os.path.join(tmpdir, "a.m4a")
        if progress_hook:
            progress_hook(
                {
                    "status": "downloading",
                    "percent": 8,
                    "phase": "Downloading",
                    "phase_id": _phase_id("Downloading"),
                }
            )
        try:
            _t_fetch = time.monotonic()
            v_ss = _fetch_googlevideo_window_local(
                video_url,
                start_sec,
                end_sec,
                headers,
                v_local,
                cancel_event,
                prefix_cache=video_prefix_cache,
                ceiling=ceiling,
            )
            _t_v = time.monotonic()
            a_ss = _fetch_googlevideo_window_local(
                audio_url,
                start_sec,
                end_sec,
                headers,
                a_local,
                cancel_event,
                prefix_cache=audio_prefix_cache,
                ceiling=ceiling,
            )
            _t_a = time.monotonic()
            # The mux's own waterfall. `wait_mux -> mux_ready 8 242 ms` on the
            # owner's card had no phase breakdown, so the whole number was
            # unattributable: this splits fetch from ffmpeg, per stream.
            logger.info(
                "dash clip fetch video=%.0fms audio=%.0fms (%d+%d KB)",
                (_t_v - _t_fetch) * 1000,
                (_t_a - _t_v) * 1000,
                os.path.getsize(v_local) // 1024 if os.path.exists(v_local) else 0,
                os.path.getsize(a_local) // 1024 if os.path.exists(a_local) else 0,
            )
            if _local_dash_slice_valid(v_local) and _local_dash_slice_valid(
                a_local, audio=True
            ):
                used_local = True
                v_input, a_input = v_local, a_local
            else:
                shutil.rmtree(tmpdir, ignore_errors=True)
                tmpdir = None
                dash_fetch_error: Optional[BaseException] = ValueError(
                    "range slice rejected (not a readable media window)"
                )
        except Exception as exc:
            # THE CAUSE USED TO DIE HERE. This `except` swallowed the fetch
            # error, and the caller then reported a CAPABILITY message
            # ("requires local range fetch") for what may be a 403, a timeout
            # or a truncated slice — measured 2026-11-25: a 597 s YouTube VOD
            # failed twice with that sentence and the log said nothing else.
            logger.warning(
                "dash window fetch failed (%s: %s) %.1fs-%.1fs",
                type(exc).__name__,
                str(exc)[:200],
                start_sec,
                end_sec,
            )
            dash_fetch_error = exc
            shutil.rmtree(tmpdir, ignore_errors=True)
            tmpdir = None
            v_range = None

    cmd = [resolved, "-y", "-hide_banner", "-loglevel", "error"]
    remote = not used_local
    if remote and use_byte_range:
        # A FULL DOWNLOAD NEEDS NO RANGE AT ALL: `start_sec == 0` means the
        # stream is read from its first byte, which is exactly what the remote
        # branch below already does. Raising here turned a transient fetch
        # failure into "this VOD cannot be downloaded" (measured 2026-11-25).
        # A CROP still needs the range: without it ffmpeg would read the whole
        # prefix, so that case keeps the refusal and carries the real cause.
        if start_sec > 0.01:
            cause = (
                f"{type(dash_fetch_error).__name__}: {dash_fetch_error}"
                if dash_fetch_error is not None
                else "no byte range could be derived"
            )
            raise RuntimeError(
                f"googlevideo dash clip requires local range fetch: {cause}"
            ) from dash_fetch_error
        logger.warning(
            "dash range fetch unavailable (%s); streaming the whole VOD from 0 instead",
            type(dash_fetch_error).__name__ if dash_fetch_error else "no range derived",
        )
        use_byte_range = False
    inp_hdr = (hdr + reconnect) if remote else []
    if used_local:
        # pass 1: mux the whole window with no seek. The range slice is a
        # truncated fragmented MP4 whose moov claims the full VOD duration, so
        # -ss inside it seeks past EOF ("partial file") and yields 0 video
        # frames; trimming the clean mux in pass 2 always works.
        muxed_path = os.path.join(tmpdir, "muxed." + ("ts" if is_ts else "mp4"))
        p1 = (
            [resolved, "-y", "-hide_banner", "-loglevel", "error"]
            + probe
            + ["-i", v_input, "-i", a_input]
            + ["-map", "0:v:0", "-map", "1:a:0"]
        )
        if is_ts:
            # m4a→mpegts needs AAC ADTS for browser MSE — plain -c copy is silent
            # initial_discontinuity: each on-demand segment resets PTS; pairs with #EXT-X-DISCONTINUITY
            p1 += [
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-mpegts_flags",
                "+initial_discontinuity",
                "-f",
                "mpegts",
                muxed_path,
            ]
        else:
            p1 += ["-c", "copy", muxed_path]
        _t_p1 = time.monotonic()
        _run_ffmpeg(
            p1,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            phase="Muxing",
        )
        _t_p2 = time.monotonic()
        # pass 2: trim the clean mux to the requested crop
        cmd += probe + ["-ss", str(start_sec), "-i", muxed_path]
        cmd += ["-t", str(duration), "-map", "0:v:0", "-map", "0:a:0"]
        enc_args = ffmpeg_h264_encode_args(video_encoder or "copy")
        if enc_args:
            cmd += enc_args
        elif _dash_video_needs_transcode(video_url, video_fmt) and not is_ts:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "copy"]
        elif is_ts:
            cmd += ["-c:v", "copy", "-c:a", "copy"]
        else:
            cmd += ["-c", "copy"]
        if is_ts:
            cmd += ["-f", "mpegts", output_path]
        elif mp4_faststart:
            cmd += ["-movflags", "+faststart", output_path]
        else:
            cmd.append(output_path)
        logger.info(
            "dash clip ffmpeg mux=%.0fms trim=%.0fms window=%.1fs",
            (_t_p2 - _t_a) * 1000,
            (time.monotonic() - _t_p2) * 1000,
            duration,
        )
    else:
        cmd += probe + inp_hdr + ["-ss", str(v_ss), "-i", v_input]
        cmd += probe + inp_hdr + ["-ss", str(a_ss), "-i", a_input]
        cmd += ["-t", str(duration), "-map", "0:v:0", "-map", "1:a:0"]
        enc_args = ffmpeg_h264_encode_args(video_encoder or "copy")
        if enc_args:
            cmd += enc_args
        elif _dash_video_needs_transcode(
            video_url, video_fmt
        ) and output_path.lower().endswith(".mp4"):
            cmd += [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-c:a",
                "copy",
            ]
        elif is_ts:
            # m4a→mpegts needs AAC ADTS for browser MSE — plain -c copy is silent
            # initial_discontinuity: each on-demand segment resets PTS; pairs with #EXT-X-DISCONTINUITY
            cmd += [
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-mpegts_flags",
                "+initial_discontinuity",
            ]
        else:
            cmd += ["-c", "copy"]
        if is_ts:
            cmd += ["-f", "mpegts", output_path]
        elif mp4_faststart:
            cmd += ["-movflags", "+faststart", output_path]
        else:
            cmd.append(output_path)
    try:
        if progress_hook and remote:
            progress_hook(
                {
                    "status": "downloading",
                    "percent": 5,
                    "phase": "Downloading",
                    "phase_id": _phase_id("Downloading"),
                }
            )
        _run_ffmpeg(
            cmd,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            progress_hook=progress_hook,
            encode_duration=duration,
            progress_from=10.0,
            progress_to=92.0,
            phase="Muxing",
        )
        _verify_output_file(output_path)
        if progress_hook:
            progress_hook(
                {
                    "status": "postprocessing",
                    "percent": 99,
                    "phase": "Finalising",
                    "phase_id": _phase_id("Finalising"),
                }
            )
            progress_hook({"status": "finished"})
    except RuntimeError:
        if used_local and allow_remote_retry and not use_byte_range:
            shutil.rmtree(tmpdir, ignore_errors=True)
            tmpdir = None
            used_local = False
            v_input, a_input = video_url, audio_url
            v_ss, a_ss = start_sec, start_sec
            remote = True
            cmd = [resolved, "-y", "-hide_banner", "-loglevel", "error"]
            inp_hdr = hdr + reconnect
            cmd += probe + inp_hdr + ["-ss", str(v_ss), "-i", v_input]
            cmd += probe + inp_hdr + ["-ss", str(a_ss), "-i", a_input]
            cmd += ["-t", str(duration), "-map", "0:v:0", "-map", "1:a:0"]
            enc_args = ffmpeg_h264_encode_args(video_encoder or "copy")
            if enc_args:
                cmd += enc_args
            elif _dash_video_needs_transcode(
                video_url, video_fmt
            ) and output_path.lower().endswith(".mp4"):
                cmd += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "22",
                    "-c:a",
                    "copy",
                ]
            else:
                cmd += ["-c", "copy"]
            if mp4_faststart:
                cmd += ["-movflags", "+faststart"]
            cmd.append(output_path)
            _run_ffmpeg(
                cmd,
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                progress_hook=progress_hook,
                encode_duration=duration,
                progress_from=10.0,
                progress_to=92.0,
                phase="Muxing",
            )
            _verify_output_file(output_path)
            if progress_hook:
                progress_hook({"status": "finished"})
        else:
            raise
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


# Improvement 1: fMP4/CMAF segments instead of MPEG-TS for the DASH window mux.
# Enabled by default; set VODRIP_PREVIEW_FMP4=0 to fall back to MPEG-TS.
USE_FMP4 = os.getenv("VODRIP_PREVIEW_FMP4", "1") == "1"


def _split_fmp4_window_fragments(
    frag_path: str, output_dir: str, duration: float
) -> Path:
    """Split one fragmented MP4 (empty_moov+frag_keyframe) into HLS files.

    Writes ``init.mp4`` (ftyp+moov), ``seg_NNN.m4s`` (each moof+mdat run), and a
    VOD ``window.m3u8`` with ``#EXT-X-ENDLIST``. The init is the very moov the
    muxer wrote in the same run as the moofs, so track ids (1,2) and codec
    configs always match the segments.
    """
    try:
        with open(frag_path, "rb") as fh:
            data = fh.read()
    finally:
        try:
            os.remove(frag_path)
        except OSError:
            logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
    boxes = []
    i = 0
    n = len(data)
    while i + 8 <= n:
        size = int.from_bytes(data[i : i + 4], "big")
        box_type = data[i + 4 : i + 8].decode("latin1", "replace")
        if size < 8 or i + size > n:
            break
        boxes.append((box_type, i, size))
        i += size
    first_moof = next(
        (k for k, (box_type, _pos, _size) in enumerate(boxes) if box_type == "moof"),
        None,
    )
    if first_moof is None:
        raise RuntimeError("fragmented mp4 produced no moof")
    with open(os.path.join(output_dir, "init.mp4"), "wb") as fh:
        fh.write(data[: boxes[first_moof][1]])
    moof_positions = [pos for box_type, pos, _size in boxes if box_type == "moof"]
    # A trailing mfra index box (movenc writes one by default in fragmented
    # mode) is inert for HLS — exclude it from the last segment.
    trim_mfra = 0
    if boxes and boxes[-1][0] == "mfra":
        trim_mfra = len(data) - boxes[-1][1]
    seg_names = []
    for k, pos in enumerate(moof_positions):
        end = moof_positions[k + 1] if k + 1 < len(moof_positions) else n
        if k == len(moof_positions) - 1:
            end -= trim_mfra
        seg_name = f"seg_{len(seg_names):03d}.m4s"
        with open(os.path.join(output_dir, seg_name), "wb") as fh:
            fh.write(data[pos:end])
        seg_names.append(seg_name)
    if not seg_names:
        raise RuntimeError("fragmented mp4 produced no segments")
    seg_sec = max(1.0, duration / len(seg_names))
    playlist = os.path.join(output_dir, "window.m3u8")
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        "#EXT-X-TARGETDURATION:5",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        '#EXT-X-MAP:URI="init.mp4"',
    ]
    for seg_name in seg_names:
        lines.append(f"#EXTINF:{seg_sec:.3f},")
        lines.append(seg_name)
    lines.append("#EXT-X-ENDLIST")
    with open(playlist, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return Path(playlist)


def _run_window_fmp4_mux(
    ffmpeg_exe: str,
    input_args: list,
    duration: float,
    output_dir: str,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """Mux a DASH window to fMP4 HLS via the plain mp4 muxer + moof split.

    ffmpeg >= 8's hlsenc fmp4 writer is broken: it never writes the init
    fragment (7.x did) and stamps bogus tfhd track ids (1024) on every track,
    which MSE/hls.js reject (samples silently dropped — the player stalls at
    metadata with no error). The plain mp4 muxer emits deterministic track ids
    (1,2) and one moov that matches the moofs it writes in the same run, so the
    split init always agrees with the segments.

    replaces the hlsenc fmp4 path entirely; no synthesis needed.
    """
    frag_path = os.path.join(output_dir, "_window_frag.mp4")
    cmd = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        *input_args,
        "-map", "0:v:0", "-map", "1:a:0",
        "-t", str(duration),
        # mirror the hlsenc codec mapping exactly (copy video, re-encode audio
        # to AAC) — same streams, same configs as the moov we keep as init.
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "128k",
        "-f", "mp4",
        # fragments at source keyframes (YouTube adaptive GOP ~4s — matches the
        # frontend's WINDOW_HLS_SEGMENT_SEC segment math). frag_keyframe wins
        # over frag_duration, so no duration cap is passed.
        "-movflags", "empty_moov+frag_keyframe+default_base_moof",
        frag_path,
    ]
    _run_ffmpeg(
        cmd,
        encode_duration=duration,
        progress_from=10.0,
        progress_to=92.0,
        phase="Muxing",
        cancel_event=cancel_event,
    )
    return _split_fmp4_window_fragments(frag_path, output_dir, duration)


def _mux_dash_window_to_hls(
    video_url: str,
    audio_url: str,
    output_dir: str,
    start_sec: float,
    end_sec: float,
    headers: Optional[dict] = None,
    video_prefix_cache: Optional[str] = None,
    audio_prefix_cache: Optional[str] = None,
    *,
    video_fmt: Optional[dict] = None,
    audio_fmt: Optional[dict] = None,
    vod_duration: float = 0.0,
    mux_timeout_sec: Optional[float] = None,
) -> Path:
    """Mux a DASH crop window into a local HLS playlist (window.m3u8 + seg_NNN.m4s).

    Reuses the ``_fetch_googlevideo_window_local`` Range-fetch path so we never
    pull the full adaptive-format MP4 — just the byte window the trim needs.
    Output is ``{output_dir}/window.m3u8`` (VOD playlist, independent segments,
    4-second target duration) so the frontend MSE player can attach the instant
    ``seg_000.m4s`` lands and HLS.js finalises when ``#EXT-X-ENDLIST`` appears.
    When ``USE_FMP4`` is enabled (default), segments are fragmented MP4 (CMAF)
    with an ``init.mp4`` init fragment instead of MPEG-TS — muxed via the plain
    mp4 muxer and split at moof boundaries (see :func:`_run_window_fmp4_mux`).

    ``mux_timeout_sec`` enforces a hard ceiling on the whole ffmpeg mux (including
    the remote-URL fallback path). googlevideo CDN connections can stall without
    EOF; without this guard the background mux thread blocks forever and the
    preview never leaves the loading state.
    """
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe

    # Hard timeout guard: a Timer sets a cancel_event that _run_ffmpeg polls.
    cancel_event: Optional[threading.Event] = None
    mux_timer: Optional[threading.Timer] = None
    if mux_timeout_sec and mux_timeout_sec > 0:
        cancel_event = threading.Event()

        def _on_mux_timeout() -> None:
            if cancel_event is not None:
                cancel_event.set()

        mux_timer = threading.Timer(mux_timeout_sec, _on_mux_timeout)
        mux_timer.daemon = True
        mux_timer.start()
    os.makedirs(output_dir, exist_ok=True)
    try:
        duration = max(0.1, end_sec - start_sec)
        ffmpeg_exe = _resolve_ffmpeg_exe()
        v_local = os.path.join(output_dir, "_v.mp4")
        a_local = os.path.join(output_dir, "_a.m4a")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                v_future = pool.submit(
                    _fetch_googlevideo_window_local,
                    video_url,
                    start_sec,
                    end_sec,
                    headers,
                    v_local,
                    None,
                    video_prefix_cache,
                    fmt=video_fmt,
                    vod_duration=vod_duration,
                )
                a_future = pool.submit(
                    _fetch_googlevideo_window_local,
                    audio_url,
                    start_sec,
                    end_sec,
                    headers,
                    a_local,
                    None,
                    audio_prefix_cache,
                    fmt=audio_fmt,
                    vod_duration=vod_duration,
                )
                v_ss = v_future.result()
                a_ss = a_future.result()
            v_input, a_input = v_local, a_local
        except Exception as exc:
            # Never let a partial/truncated window file survive into a retry:
            # ffmpeg would read the corrupt _v.mp4/_a.m4a ("moov atom not
            # found") and the next mux attempt starts dirty.
            for _partial in (v_local, a_local):
                try:
                    if os.path.isfile(_partial):
                        os.remove(_partial)
                except OSError:
                    logger.debug("ytdlp_hls: swallowed in a best-effort path", exc_info=True)
            err = str(exc).lower()
            if isinstance(exc, StaleGooglevideoUrl) and not isinstance(
                exc, GooglevideoTruncatedBody
            ):
                # The signed URL is dead (403/404/410) — feeding it to ffmpeg
                # only burns the mux timeout on another 403. Re-raise so the
                # session layer re-extracts fresh googlevideo URLs and retries.
                raise
            if isinstance(exc, StaleGooglevideoUrl) or "403" in err or "byte range" in err:
                # mid-VOD googlevideo range fetch often 403 — ffmpeg remote -ss
                # with bounded ranges (googlevideo 403s open-ended Range on
                # throttled URLs; audio caps tighter than video). A truncated
                # body (GooglevideoTruncatedBody) can also recover here — ffmpeg
                # reconnects with its own bounded ranges.
                reconnect = _ffmpeg_reconnect_args()
                probe = ["-probesize", "8M", "-analyzeduration", "2M"]
                v_hdr = _ffmpeg_input_headers(
                    {**(headers or {}), "Range": "bytes=0-2097152"}
                )
                a_hdr = _ffmpeg_input_headers(
                    {**(headers or {}), "Range": "bytes=0-262144"}
                )
                if USE_FMP4:
                    return _run_window_fmp4_mux(
                        ffmpeg_exe,
                        [
                            *probe, *v_hdr, *reconnect, "-ss", str(start_sec), "-i", video_url,
                            *probe, *a_hdr, *reconnect, "-ss", str(start_sec), "-i", audio_url,
                        ],
                        duration,
                        output_dir,
                        cancel_event=cancel_event,
                    )
                playlist = os.path.join(output_dir, "window.m3u8")
                seg_pattern = os.path.join(output_dir, "seg_%03d.ts")
                cmd = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    *probe, *v_hdr, *reconnect, "-ss", str(start_sec), "-i", video_url,
                    *probe, *a_hdr, *reconnect, "-ss", str(start_sec), "-i", audio_url,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-t", str(duration),
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "128k",
                    "-f", "hls",
                    "-hls_time", "4",
                    "-hls_playlist_type", "vod",
                    # ffmpeg >= 7 removed the omit_endlist hls flag
                    # (deprecated 6.1); the served playlist is built on-the-fly
                    # from disk state and controls EXT-X-ENDLIST visibility, so
                    # the flag is unnecessary — independent_segments only.
                    "-hls_flags", "independent_segments",
                    "-hls_segment_filename", seg_pattern,
                    playlist,
                ]
                _run_ffmpeg(
                    cmd,
                    encode_duration=duration,
                    progress_from=10.0,
                    progress_to=92.0,
                    phase="Muxing",
                    cancel_event=cancel_event,
                )
                playlist_path = Path(playlist)
                if not playlist_path.is_file() or playlist_path.stat().st_size < 32:
                    raise RuntimeError("remote window HLS mux produced no playlist") from exc
                return playlist_path
            raise
        if USE_FMP4:
            return _run_window_fmp4_mux(
                ffmpeg_exe,
                [
                    "-probesize", "8M", "-analyzeduration", "2M",
                    "-ss", str(v_ss), "-i", v_input,
                    "-probesize", "8M", "-analyzeduration", "2M",
                    "-ss", str(a_ss), "-i", a_input,
                ],
                duration,
                output_dir,
                cancel_event=cancel_event,
            )
        playlist = os.path.join(output_dir, "window.m3u8")
        seg_pattern = os.path.join(output_dir, "seg_%03d.ts")
        cmd = [
            ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
            "-probesize", "8M", "-analyzeduration", "2M",
            "-ss", str(v_ss), "-i", v_input,
            "-probesize", "8M", "-analyzeduration", "2M",
            "-ss", str(a_ss), "-i", a_input,
            "-map", "0:v:0", "-map", "1:a:0",
            "-t", str(duration),
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k",
            "-f", "hls",
            "-hls_time", "4",
            "-hls_playlist_type", "vod",
            # ffmpeg >= 7 removed the omit_endlist hls flag
            # (deprecated 6.1); the served playlist is built on-the-fly
            # from disk state and controls EXT-X-ENDLIST visibility, so
            # the flag is unnecessary — independent_segments only.
            "-hls_flags", "independent_segments",
            "-hls_segment_filename", seg_pattern,
            playlist,
        ]
        _run_ffmpeg(
            cmd,
            encode_duration=duration,
            progress_from=10.0,
            progress_to=92.0,
            phase="Muxing",
            cancel_event=cancel_event,
        )
        playlist_path = Path(playlist)
        if not playlist_path.is_file() or playlist_path.stat().st_size < 32:
            raise RuntimeError("window HLS mux produced no playlist")
        return playlist_path
    finally:
        if mux_timer is not None:
            mux_timer.cancel()


def youtube_audio_track_rank(fmt: dict) -> tuple:
    """Sort key that puts the ORIGINAL audio track first, bitrate second.

    YouTube ships a video's dub tracks beside its original, and the dub is
    usually the HIGHER bitrate: measured 2026-11-08 on
    `watch?v=qwujrEgoPk4` ("Como brasileiros conseguiram emplacar em
    Hollywood"), the original pt-BR track is 61.4 kbps while the English dub is
    78.7 kbit/s. Picking by bitrate therefore played the dub - the owner's
    "youtube ta iniciando com dublagem EM ESPANHOL". The original is named in
    the track metadata ("Portuguese (BR) original") and the dub carries
    `acont=dubbed-auto` in its URL.
    """
    note = str(fmt.get("format_note") or "").lower()
    lang = str(fmt.get("language") or "").lower()
    url = str(fmt.get("url") or "").lower()
    track = fmt.get("audio_track") if isinstance(fmt.get("audio_track"), dict) else {}
    dubbed = (
        "dubbed-auto" in url
        or "dubbed" in note
        or track.get("is_auto_dubbed") is True
    )
    original = (
        "original" in note
        or "acont=original" in url
        or track.get("audio_is_default") is True and not dubbed
    )
    # 2 = original, 1 = neither marked, 0 = a dub.
    tier = 0 if dubbed else (2 if original else 1)
    # A dub track is NEVER preferred over an unmarked one, and an unmarked one
    # is never preferred over the original, whatever the bitrates say.
    return (tier, float(fmt.get("abr") or fmt.get("tbr") or 0), lang)


def _resolve_youtube_audio_format(info: dict) -> Optional[dict]:
    """Best HTTPS audio-only stream from InnerTube info - ORIGINAL track first."""
    tagged = info.get("_preview_audio_format")
    if tagged and tagged.get("url") and youtube_audio_track_rank(tagged)[0] > 0:
        return tagged
    candidates = [
        f
        for f in info.get("formats") or []
        if f.get("url")
        and (f.get("protocol") or "").lower() in ("https", "http")
        and f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
        and youtube_audio_track_rank(f)[0] > 0
    ]
    if not candidates:
        return None
    return max(candidates, key=youtube_audio_track_rank)


def _ytdlp_audio_section_download(
    url: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    opts: dict,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    audio_codec: Optional[str] = None,
) -> None:
    """yt-dlp section + extract when DASH audio URL unavailable."""
    from yt_dlp.utils import download_range_func

    tmpdir = _tmpdir(prefix="ytdlp_aud_")
    try:
        out_tmpl = os.path.join(tmpdir, "clip.%(ext)s")
        ydl_opts = dict(opts)
        ydl_opts.update(
            {
                "outtmpl": out_tmpl,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": AUDIO_ONLY_FORMAT_SPEC,
                "download_ranges": download_range_func(None, [(start_sec, end_sec)]),
                "force_keyframes_at_cuts": True,
                # Abort when the CDN crawls (0.00B/s observed on this IP) —
                # yt-dlp's per-connection socket timeout alone can't catch a
                # trickle; throttledratelimit gives up after 5s below 100K.
                "throttledratelimit": "100K",
                "postprocessors": [audio_postprocessor(audio_codec)],
            }
        )
        if progress_hook:
            ydl_opts["progress_hooks"] = [progress_hook]
        with ytdlp_guard.guarded_youtube_dl(ydl_opts) as ydl:
            if register_abort:
                register_abort(lambda: getattr(ydl, "cancel_download", lambda: None)())
            _check_pause_cancel(cancel_event, pause_event)
            ydl.download([url])
        mp3s = sorted(Path(tmpdir).glob("clip.*"))
        if not mp3s:
            raise RuntimeError("yt-dlp audio section produced no output")
        src = str(mp3s[0])
        if src != output_path:
            if os.path.isfile(output_path):
                os.unlink(output_path)
            shutil.move(src, output_path)
        _verify_output_file(output_path)
        if progress_hook:
            progress_hook({"status": "finished"})
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _download_hls_clip(
    url: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    opts: dict,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    register_temp_dir: Optional[Callable[[str], None]] = None,
    prefer_height: int = 720,
    video_encoder: Optional[str] = None,
    mp4_faststart: bool = False,
    audio_only: bool = False,
    audio_codec: Optional[str] = None,
    platform: str = "",
    origin: str = "auto",
    max_rate_bps: Optional[float] = None,
) -> None:
    """Download only the HLS segments covering *start_sec*ÔÇô*end_sec*.

    *platform* names the counter bucket for the segment fetches; empty
    means "derive it" (a YouTube id is YouTube, anything else stays in
    the unattributed 'hls' bucket). *origin* is threaded from the caller
    and defaults to 'auto', the conservative default: this path serves
    both the worker and the on-demand preview, and mislabelling a user's
    request as background work is the direction that costs latency only.

    *max_rate_bps* is the caller's byte-rate budget for the bytes this clip
    pulls (see RateCeiling). The instant-preview fill names one; a user's own
    download names nothing and keeps the whole line.
    """
    from services.youtube_innertube import extract_video_id

    ceiling = _ceiling_for(max_rate_bps)
    extract_opts = dict(opts)
    if extract_video_id(url):
        if not extract_opts.get("_youtube_session"):
            extract_opts = youtube_preview_ytdl_opts(
                url,
                cachedir=opts.get("cachedir"),
                cookies_file=opts.get("cookiefile"),
            )
        info = cached_extract_info(url, extract_opts)
    else:
        info = _extract_hls_info(url, opts)
    headers = info.get("http_headers") or {}
    ffmpeg_exe = _resolve_ffmpeg_exe(opts.get("ffmpeg_location"))

    # Prefer InnerTube direct googlevideo URLs over HLS: under YouTube's bot
    # wall the degraded extraction can include an hls-master entry, and HLS
    # segment fetches stall there while direct DASH range fetches work.
    if extract_video_id(url):
        https_formats = [
            f
            for f in info.get("formats") or []
            if f.get("url")
            and int(f.get("height") or 0) > 0
            and (f.get("protocol") or "").lower() in ("https", "http")
        ]
        if audio_only:
            audio_fmt = _resolve_youtube_audio_format(info)
            if audio_fmt and audio_fmt.get("url"):
                aheaders = audio_fmt.get("http_headers") or headers
                _download_progressive_clip(
                    audio_fmt["url"],
                    output_path,
                    start_sec,
                    end_sec,
                    headers=aheaders,
                    ffmpeg_exe=ffmpeg_exe,
                    progress_hook=progress_hook,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    register_abort=register_abort,
                    prefer_height=prefer_height,
                    video_encoder=video_encoder,
                    mp4_faststart=mp4_faststart,
                    audio_only=True,
                    ceiling=ceiling,
                )
                return
        if https_formats:
            video_fmt = _pick_youtube_clip_video_format(https_formats, prefer_height)
            vheaders = video_fmt.get("http_headers") or headers
            if _is_muxed_progressive(video_fmt):
                _download_progressive_clip(
                    video_fmt["url"],
                    output_path,
                    start_sec,
                    end_sec,
                    headers=vheaders,
                    ffmpeg_exe=ffmpeg_exe,
                    progress_hook=progress_hook,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    register_abort=register_abort,
                    prefer_height=prefer_height,
                    video_encoder=video_encoder,
                    mp4_faststart=mp4_faststart,
                    audio_only=audio_only,
                    force_copy=True,
                    ceiling=ceiling,
                    stream_bytes=_fmt_int(video_fmt, "filesize", "filesize_approx"),
                    stream_duration=_fmt_float(video_fmt, "duration")
                    or float(info.get("duration") or 0) or None,
                )
                return
            audio_fmt = info.get("_preview_audio_format")
            if audio_fmt and audio_fmt.get("url") and not audio_only:
                _download_muxed_dash_clip(
                    video_fmt["url"],
                    audio_fmt["url"],
                    output_path,
                    start_sec,
                    end_sec,
                    headers=vheaders,
                    ffmpeg_exe=ffmpeg_exe,
                    progress_hook=progress_hook,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    register_abort=register_abort,
                    video_encoder=video_encoder,
                    mp4_faststart=mp4_faststart,
                    video_fmt=video_fmt,
                    ceiling=ceiling,
                )
                return
            # Fallback: try to resolve audio from formats list when _preview_audio_format not set
            audio_fmt = _resolve_youtube_audio_format(info)
            if audio_fmt and audio_fmt.get("url") and not audio_only:
                _download_muxed_dash_clip(
                    video_fmt["url"],
                    audio_fmt["url"],
                    output_path,
                    start_sec,
                    end_sec,
                    headers=vheaders,
                    ffmpeg_exe=ffmpeg_exe,
                    progress_hook=progress_hook,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    register_abort=register_abort,
                    video_encoder=video_encoder,
                    mp4_faststart=mp4_faststart,
                    video_fmt=video_fmt,
                    ceiling=ceiling,
                )
                return
        if audio_only:
            _ytdlp_audio_section_download(
                url,
                output_path,
                start_sec,
                end_sec,
                extract_opts,
                progress_hook=progress_hook,
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                audio_codec=audio_codec,
            )
            return

    fmt = _find_media_format(info, prefer_height=prefer_height)
    media_url = fmt["url"]
    headers = fmt.get("http_headers") or headers
    is_progressive = (fmt.get("protocol") or "").lower() in ("https", "http")

    if is_progressive and extract_video_id(url):
        _download_progressive_clip(
            media_url,
            output_path,
            start_sec,
            end_sec,
            headers=headers,
            ffmpeg_exe=ffmpeg_exe,
            progress_hook=progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            prefer_height=prefer_height,
            video_encoder=video_encoder,
            mp4_faststart=mp4_faststart,
            audio_only=audio_only,
            force_copy=True,
            ceiling=ceiling,
            audio_codec=audio_codec,
        )
        return

    clip_target = output_path
    temp_video: Optional[str] = None
    if audio_only:
        temp_video = tempfile.mktemp(suffix=".mp4", prefix="hls_audio_")
        clip_target = temp_video
    failed = True

    try:
        download_hls_media_clip(
            media_url,
            start_sec,
            end_sec,
            clip_target,
            headers=headers,
            ffmpeg_exe=ffmpeg_exe,
            progress_hook=progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            register_temp_dir=register_temp_dir,
            prefer_height=prefer_height,
            # An audio-only request throws the video away one step later
            # (`_extract_hls_audio` -> `-vn`), so the intermediate mux must not
            # re-encode it: measured 2026-11-10, the download manager logged
            # "transcode detected (h264_nvenc) - 600s wall-clock cap" for a row
            # whose output was a 20 s .m4a. `copy` leaves the pixels untouched
            # and nobody downstream reads them.
            force_copy=bool(audio_only),
            mp4_faststart=mp4_faststart,
            # Counter bucket for every segment fetch below. An explicit
            # platform wins; otherwise a YouTube id means YouTube and
            # anything else stays in the unattributed 'hls' bucket.
            platform=platform or ("youtube" if extract_video_id(url) else "hls"),
            origin=origin,
            max_rate_bps=max_rate_bps,
        )
        if audio_only and temp_video:
            _extract_hls_audio(temp_video, output_path, ffmpeg_exe, audio_codec)
        failed = False
    finally:
        if temp_video and os.path.isfile(temp_video):
            # A failed finalise used to delete the muxed clip, so all 28 pulls
            # in the lane's arm left NOTHING behind to diagnose (DM
            # dm-58aef7039a2a94859395). Keep it beside the output as
            # `<output>.partial.mp4` instead - named, bounded, and the exact
            # evidence the next failure needs. A cancel or a pause still
            # deletes: that mux is not evidence and a paused row must not
            # leave a whole VOD next to its output.
            live_error = sys.exc_info()[1]
            keep = failed and not isinstance(live_error, (CancelledError, PausedError))
            try:
                if keep:
                    kept = f"{output_path}.partial.mp4"
                    os.replace(temp_video, kept)
                    logger.warning("audio finalise failed - muxed clip kept at %s", kept)
                else:
                    os.unlink(temp_video)
            except OSError:
                # Never let cleanup replace the error in flight: the ffmpeg
                # message is the whole point of this path (review, 2026-11-10).
                logger.debug("ytdlp_hls: could not move/remove the mux %s", temp_video, exc_info=True)
        if not failed:
            # A success leaves no stale evidence from the previous attempt.
            for suffix in (".partial", ".partial.mp4"):
                try:
                    os.unlink(f"{output_path}{suffix}")
                except OSError:
                    logger.debug("ytdlp_hls: stale %s could not be removed", suffix, exc_info=True)


def ytdlp_section_mux_to_ts(
    url: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    cookies_file: Optional[str] = None,
) -> None:
    """yt-dlp section download when googlevideo Range seek fails (deep scrub)."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import download_range_func

    tmpdir = _tmpdir(prefix="ytdlp_seg_")
    try:
        base = os.path.join(tmpdir, "clip")
        opts = youtube_preview_ytdl_opts(url, cookies_file=cookies_file)
        opts["logger"] = ytdlp_console_logger()
        opts["js_runtimes"] = ytdlp_js_runtimes()
        opts.update(
            {
                "outtmpl": base + ".%(ext)s",
                "download_ranges": download_range_func(None, [(start_sec, end_sec)]),
                "force_keyframes_at_cuts": True,
                "format": "bv*+ba/b",
                "merge_output_format": "mp4",
                # Abort on CDN trickle (0.00B/s observed) — see the same guard
                # in _ytdlp_audio_section_download.
                "throttledratelimit": "100K",
            }
        )
        with YoutubeDL(opts) as ydl:
            ydl.download([url])
        mp4s = sorted(Path(tmpdir).glob("clip.*"))
        if not mp4s:
            raise RuntimeError("yt-dlp section download produced no output")
        src = str(mp4s[0])
        if output_path.lower().endswith(".ts"):
            ff = _resolve_ffmpeg_exe()
            _run_ffmpeg(
                [
                    ff,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    src,
                    "-c",
                    "copy",
                    "-f",
                    "mpegts",
                    output_path,
                ]
            )
        else:
            shutil.copyfile(src, output_path)
        _verify_output_file(output_path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


assert (
    _resolve_youtube_audio_format(
        {
            "formats": [
                {
                    "url": "https://x/v.mp4",
                    "protocol": "https",
                    "height": 720,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
                {
                    "url": "https://x/a.m4a",
                    "protocol": "https",
                    "vcodec": "none",
                    "acodec": "mp4a",
                    "abr": 128,
                },
            ],
        }
    )["url"]
    == "https://x/a.m4a"
)
assert (
    _find_media_format(
        {
            "formats": [
                {
                    "url": "https://x/v.mp4",
                    "protocol": "https",
                    "height": 720,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                }
            ],
        }
    ).get("height")
    == 720
)
assert _local_dash_slice_valid("nonexistent_dash_slice_abc123") is False
assert _local_dash_slice_valid("nonexistent_dash_slice_abc123", audio=True) is False
assert _GOOGLEVIDEO_RANGE_CHUNK_BYTES == 1 * 1024 * 1024
assert _GOOGLEVIDEO_MAX_FROM_ZERO_BYTES == 16 * 1024 * 1024
assert _mux_dash_window_to_hls.__name__ == "_mux_dash_window_to_hls"
if __name__ == "__main__":
    assert _is_broken_pipe_error(BrokenPipeError())
    assert _is_broken_pipe_error(OSError(errno.EINVAL, "Invalid argument"))
    if os.name == "nt":
        assert _is_broken_pipe_error(OSError(22, "Invalid argument"))
        assert _is_broken_pipe_error(OSError(0, "pipe ended", None, 233))
    import unittest.mock as _um
    import tempfile
    fake = _um.MagicMock()
    fake.headers = {"Content-Length": "100"}
    fake.status_code = 206
    fake.close = lambda: None
    fake.__enter__ = lambda self: self
    fake.__exit__ = lambda self, *a: None
    with tempfile.TemporaryDirectory() as _td:
        _dest = os.path.join(_td, "halfchunk_check.bin")
        with _um.patch("curl_cffi.requests.get", return_value=fake), _um.patch(
            "requests.get", return_value=fake
        ):
            try:
                _fetch_googlevideo_range_once(
                    "https://rr1---sn-fooglevideo/key", (0, 999999), None, _dest
                )
            except GooglevideoTruncatedBody as e:
                assert "truncated" in str(e), e
            else:
                raise AssertionError("expected GooglevideoTruncatedBody")
            # Second assertion: a full Content-Length must NOT trigger the guard.
            # If the guard ever silently regresses (e.g. moves below the call site),
            # this case would also raise GooglevideoTruncatedBody and fail loudly.
            fake.headers = {"Content-Length": str(999999 + 1)}
            try:
                _fetch_googlevideo_range_once(
                    "https://rr1---sn-fooglevideo/key", (0, 999999), None, _dest
                )
            except GooglevideoTruncatedBody as e:
                raise AssertionError(
                    f"full CL must not raise GooglevideoTruncatedBody: {e}"
                )
    print("cobalt-halfchunk: ok")
