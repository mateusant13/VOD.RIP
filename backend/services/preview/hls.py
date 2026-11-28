from __future__ import annotations
import hashlib
import json
import logging
import math
import os
import queue
import random
import sys
import re
import socket
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple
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
from services.ytdlp_hls import _youtube_soft_neg_error

logger = logging.getLogger(__name__)

from services.preview.session import (
    LIVE_MASTER_PLAYLIST_TTL_SEC,
    LIVE_PLAYLIST_REFRESH_MAX_CONCURRENT,
    LIVE_RUNG_SERVED_STALE_MAX_SEC,
    LIVE_RUNG_STALE_MAX_TARGETS,
    PLAYLIST_REWRITE_TTL_SEC,
    PreviewSession,
    _fetch_and_rewrite_playlist_streaming,
    _host_allowed,
    _pick_preview_variant,
    _hosts_for_url,
    _cache_playlist,
    _MAX_PLAYLIST_CACHE_BYTES,
    _playlist_cache,
    _playlist_cache_touch,
    _cache_raw_playlist,
    _live_prewarm_targets,
    _read_raw_playlist,
    _read_cache,
    _write_cache,
    _youtube_refresh_and_remap,
    get_session,
    peek_session,
)
from services.preview.proxy import (
    MAX_SEGMENT_BYTES,
    StalePreviewUrls,
    _AUTH_ERROR_CODES,
    _MAX_REWRITTEN_PLAYLIST_BYTES,
    _UPSTREAM_CHUNK_BYTES,
    _UPSTREAM_CONNECT_TIMEOUT_SEC,
    _bytes_response_for_range,
    _guess_content_type,
    _is_playlist_url,
    _range_satisfiable,
    _request_headers,
    _segment_url_fp,
)
from services.preview._state import _validate_proxy_url
from services.preview import long_vod_window

from services.http_pool import requests_session_with_pool
# Twitch CloudFront URLs handed out at preview-start can turn 403 mid-stream
# (token TTL elapsed, manifest URL expired, new edges promoted). Single-flight
# re-fetch from PlaybackAccessToken + remap to the nearest-height variant
# avoids forcing the whole preview to rebuild from scratch.
_transplant_inflight: set = set()
_transplant_lock = threading.Lock()

# Positive evidence that the instant-play prefetch SERVED a click, not merely
# filled a directory. One line per preview session, emitted by the only two
# places that can answer from the cross-session prefix cache. Without it,
# "prefetch is running" and "prefetch is serving" are indistinguishable from the
# outside - which is exactly how a cache that had never served anything still
# looked healthy (measured 2026-10-22: 400+ MB of Twitch cache, 0 hits).
_prefetch_hit_logged: Set[str] = set()


def _log_prefetch_hit(session: "PreviewSession", kind: str) -> None:
    sid = getattr(session, "session_id", "") or ""
    if not sid or sid in _prefetch_hit_logged:
        return
    if len(_prefetch_hit_logged) > 512:
        _prefetch_hit_logged.clear()
    _prefetch_hit_logged.add(sid)
    # vod_url is the user-facing page URL, never a signed media URL: strip the
    # query anyway so a token can never reach the log.
    vod = urlparse(getattr(session, "vod_url", "") or "")
    logger.info(
        "preview served from prefetch: kind=%s platform=%s vod=%s://%s%s session=%s",
        kind,
        getattr(session, "platform", "?"),
        vod.scheme,
        vod.netloc,
        vod.path,
        sid,
    )

# A master URL pointing at a media container instead of a playlist. Matched on
# the path only: query strings on googlevideo URLs contain arbitrary segments.
_MEDIA_FILE_RE = re.compile(
    r"\.(mp4|m4s|m4a|m4v|webm|mkv|ts)(?:$|[?#])", re.IGNORECASE
)


def _twitch_refresh_and_remap(session, expired_url: str):
    """Re-sign a Twitch preview whose upstream answered 403, and swap the session.

    Dispatch on the ONE fact that decides what a fresh signature means: a live
    session is re-signed against the live usher (`_twitch_live_refresh_and_remap`),
    everything else keeps the VOD playback transplant. Before this split both
    went to `get_vod_playback_sync`, which refuses a live usher master outright
    (measured 2026-11-19 — see the live helper's docstring).
    """
    if getattr(session, "is_live", False):
        return _twitch_live_refresh_and_remap(session, expired_url)
    return _twitch_vod_refresh_and_remap(session, expired_url)


def _twitch_vod_refresh_and_remap(session, expired_url: str):
    try:
        from services.twitch_gql_service import get_vod_playback_sync

        # `origin="user"`: this runs while a player is attached and its signed
        # URL just expired — somebody is watching. The default `auto` pool
        # would let the governor sleep this refresh for up to MAX_AUTO_WAIT_S
        # and the player would stall on the expired signature meanwhile.
        master_url, headers, variants = get_vod_playback_sync(
            getattr(session, "vod_url", "") or "",
            origin="user",
            force_refresh=True,
        )
        target_h = int(getattr(session, "prefer_height", 0) or 720) or 720
        best = min(
            variants or [],
            key=lambda v: abs(int((v or {}).get("height") or 0) - target_h),
            default=None,
        )
        url = (best or {}).get("url")
        if not url or url == expired_url:
            return None

        # Replace every signed URL and cached rewrite together. Keeping the
        # old synthetic master or playlist cache would immediately hand the
        # browser the same expired CDN URL after a successful transplant.
        session.http_headers = dict(headers or {})
        session.allowed_hosts.clear()
        session.allowed_hosts.update(_hosts_for_url(master_url))
        session.variant_entries = [
            (int(fmt.get("height") or 0), fmt.get("url") or "")
            for fmt in (variants or [])
            if int(fmt.get("height") or 0) > 0 and fmt.get("url")
        ]
        for _height, variant_url in session.variant_entries:
            session.allowed_hosts.update(_hosts_for_url(variant_url))
        session.master_url = master_url
        session.entry_url = url
        if getattr(session, "custom_master", None):
            from services.preview.session import _build_synthetic_master_playlist

            session.custom_master = _build_synthetic_master_playlist(session, variants)
        _playlist_cache(session).clear()
        return url
    except Exception as exc:
        # Subscriber-only, removed, and geo-restricted VODs must remain a
        # terminal preview error; never turn a failed token refresh into an
        # unauthorised retry loop.
        logger.info("Twitch preview URL refresh failed: %s", exc)
        return None


def _twitch_live_refresh_and_remap(session, expired_url: str):
    """Re-sign a LIVE Twitch preview after a 403 — and answer the SAME resource kind.

    MEASURED 2026-11-19 (`tmp/vodrip-devall-api.log` 03:29:21Z, a cellbit LIVE
    session): `Twitch preview URL refresh failed: Not a Twitch VOD URL or id:
    https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?...`. The 403 recovery
    handed the LIVE usher master to `get_vod_playback_sync`, which refuses
    anything that is not a VOD, so the refresh answered None and the caller
    raised `StalePreviewUrls` — the player sat on an expired signature instead
    of being re-signed.

    WHICH KINDS CAN BE ANSWERED, decided from what the usher can actually mint:
      * master — `_twitch_master_for_player_type(login, player_type)` IS a fresh
        signed usher master. Answerable, and the fresh body is needed anyway to
        re-point the variants.
      * media playlist — usher has no "re-sign this playlist" call; a fresh
        master carries NEW signed playlist URLs, so the same rung is found by
        HEIGHT in the freshly parsed master. Answerable for one small text
        fetch, on a request whose signature is already dead.
      * segment / key / init — a segment's token is minted per media-playlist
        body; nothing takes (login, sequence) and hands back fresh segment
        bytes. NOT answerable: answering with a playlist would give the player
        m3u8 text where it asked for media, so the answer is None and the caller
        keeps its existing `StalePreviewUrls` path.

    Two live-specific swaps, each for a measured reason:
      * the host allowlist is UNIONED, never cleared (the VOD transplant clears
        it): a re-sign can land the session on a different CDN cluster, and the
        player still holds segment URLs on the old one, so dropping it would
        turn those into PermissionError instead of a clean 403/stale answer.
      * the resource ids the player already holds are pointed at the fresh
        URLs. `_resource_id` is sha256(url)[:16], so without this the next
        reload of the rung the player is on 403s again and pays this whole
        re-sign (fresh master fetch included) on EVERY playlist reload.
    """
    from services.http_fingerprint import twitch_http_headers
    from services.live_capture import _twitch_master_for_player_type
    from services.preview.playlist import _resource_id
    from services.preview.proxy import _TWITCH_USHER_CHANNEL_RE
    from services.twitch_gql_service import _parse_hls_master_variants

    master_url = getattr(session, "master_url", "") or ""
    # ONE regex, the one the live rotation endpoint already uses to pull the
    # channel login out of a master URL (`proxy._TWITCH_USHER_CHANNEL_RE`).
    login = ""
    for candidate in (master_url, expired_url or ""):
        match = _TWITCH_USHER_CHANNEL_RE.search(candidate)
        if match:
            login = match.group(1)
            break
    if not login:
        logger.info(
            "Twitch live preview refresh: no channel login in master=%s",
            master_url[:80],
        )
        return None
    if expired_url == master_url:
        kind = "master"
    elif _is_playlist_url(expired_url):
        kind = "playlist"
    else:
        # segment/key/init — cannot be re-signed (see the docstring above), and
        # this must be decided BEFORE the token round trip: a segment 403 would
        # otherwise buy a GQL call that can never answer it.
        return None

    built = _twitch_master_for_player_type(
        login, getattr(session, "twitch_player_type", "") or "embed"
    )
    if not built or not built.get("url"):
        return None
    fresh_master = built["url"]
    session.allowed_hosts.update(_hosts_for_url(fresh_master))
    try:
        # `_retried=True`: a fresh master that 403s again is terminal here. It
        # must not re-enter this refresh, which would recurse per 403.
        raw, _ctype, _headers, _status = _http_get_bytes(
            session, fresh_master, _retried=True
        )
    except Exception as exc:
        logger.info("Twitch live preview re-sign fetch failed: %s", exc)
        return None
    text = (raw or b"").decode("utf-8", errors="replace")
    if "#EXT-X-STREAM-INF" not in text:
        return None
    variants = _parse_hls_master_variants(fresh_master, text)
    if not variants:
        return None

    def _fresh_rung(url: str) -> tuple:
        """(height, fresh URL) of the same rung as *url* in the fresh master."""
        old_height = next(
            (
                int(height or 0)
                for height, old_url in (getattr(session, "variant_entries", []) or [])
                if old_url == url
            ),
            0,
        )
        if not old_height:
            old_height = int(getattr(session, "prefer_height", 0) or 0)
        pool = variants if old_height else variants[:1]
        best = min(
            pool, key=lambda v: abs(int(v.get("height") or 0) - old_height)
        )
        return int(best.get("height") or 0), best.get("url") or ""

    if kind == "master":
        new_url = fresh_master
        opening = _fresh_rung(getattr(session, "entry_url", "") or "")
    else:
        opening = _fresh_rung(expired_url)
        new_url = opening[1]
    if not new_url or new_url == expired_url:
        return None

    # Point the ids the player already holds at the fresh URLs (see docstring).
    for _height, old_url in list(getattr(session, "variant_entries", []) or []):
        fresh_url = _fresh_rung(old_url)[1]
        if fresh_url and fresh_url != old_url:
            session.resource_map[_resource_id(session, old_url)] = fresh_url
    session.resource_map[_resource_id(session, expired_url)] = new_url

    # Transplant: the same fields the VOD path re-points, from the live source.
    session.master_url = fresh_master
    session.master_text = text
    session.http_headers = twitch_http_headers()
    session.allowed_hosts.update(_hosts_for_url(fresh_master))
    session.variant_entries = [
        (int(fmt.get("height") or 0), fmt.get("url") or "")
        for fmt in variants
        if fmt.get("url")
    ]
    for _height, variant_url in session.variant_entries:
        session.allowed_hosts.update(_hosts_for_url(variant_url))
    if getattr(session, "preview_audio_url", None):
        session.allowed_hosts.update(_hosts_for_url(session.preview_audio_url))
    if getattr(session, "custom_master", None):
        # Rebuild with the SAME builder the live create used. The VOD builder
        # would drop the CODECS line (and the audio group, on a platform that
        # has one) that a live synthetic master carries.
        from services.preview.session import _apply_live_preview_master

        ladder = [
            {
                "height": int(fmt.get("height") or 0),
                "url": fmt["url"],
                "tbr": float(fmt.get("tbr") or 0),
                # Every Twitch usher rung is muxed video+audio.
                "muxed": True,
            }
            for fmt in variants
            if fmt.get("url") and int(fmt.get("height") or 0) > 0
        ]
        _apply_live_preview_master(
            session,
            opening[1] or new_url,
            getattr(session, "preview_audio_url", None),
            opening[0],
            ladder,
        )
    else:
        session.entry_url = opening[1] or new_url
    _playlist_cache(session).clear()
    return new_url


# Connection pool for upstream HTTP requests — reuses TCP connections across
# segment/playlist fetches to avoid TCP+TLS handshake overhead per request.
# one session per module; move to per-(host,impersonate) if
# profiling shows connection contention under high concurrency.
_upstream_session = None
_upstream_session_lock = threading.Lock()


def _get_upstream_session():
    """Lazy-init a curl_cffi Session for connection pooling."""
    global _upstream_session
    if _upstream_session is not None:
        return _upstream_session
    with _upstream_session_lock:
        if _upstream_session is not None:
            return _upstream_session
        try:
            from curl_cffi.requests import Session
            _upstream_session = Session(impersonate="chrome")
        except ImportError:
            import requests
            _upstream_session = requests_session_with_pool()
    return _upstream_session


# Upstream stall bounds. curl_cffi's tuple timeout is NOT a per-read timeout:
# with stream=True it maps to CURLOPT_LOW_SPEED_LIMIT=1 + LOW_SPEED_TIME=ceil
# (connect+read) — a sub-1B/s transfer aborts only after the whole window, and
# a blocked iter_content() (bare queue.get()) holds the caller past it. The
# per-read value keeps that libcurl window tight; the wall-clock budgets below
# are enforced by _BufferedFetch's fetch thread, so a 0 B/s CDN stall can never
# hang session creation or playback past the budget.
_UPSTREAM_READ_TIMEOUT_SEC = 8
_UPSTREAM_PLAYLIST_DEADLINE_SEC = 12.0  # master/media playlists, LL-HLS probes, archive
_UPSTREAM_SEGMENT_DEADLINE_SEC = 12.0  # segment/key/init fetches (proxy_segment)
# First byte of a LIVE segment. The 12 s bound above is the ceiling for a
# flowing transfer that stalls mid-body; it is the wrong budget for the first
# frame of a live preview, because that frame is what the 3 s goal is spent on.
# Measured 2026-11-05: a Twitch CDN segment returned 0 B for the entire 12 s
# budget and the gate recorded the bound (10 433 ms) as the product.
_UPSTREAM_FIRST_SEGMENT_BYTE_SEC = 2.5


def _env_sec(name: str, default: float) -> float:
    """A latency constant that a measurement run can sweep without editing code.

    PS19's blocker was that the ±50 % table could not be executed: only the live
    first-byte budget had an override, so a falsifier run could not compare a
    hedge or TTFB budget against its neighbour in the same tree. Values are read
    at import, so a harness sets the variable before starting the API. Non-positive
    and unparsable values keep the default rather than disabling a safety valve.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def live_first_byte_budget() -> Optional[float]:
    """The live first-byte budget, overridable for measurement only.

    ``VODRIP_PREVIEW_FIRST_BYTE_SEC`` lets a measurement run the OLD semantics
    (12) against the new one in the same tree, which is the only way to attribute
    a cold live click that never plays to this budget or to the CDN. 0 disables
    the short budget entirely.
    """
    raw = os.environ.get("VODRIP_PREVIEW_FIRST_BYTE_SEC")
    if raw is None:
        return _UPSTREAM_FIRST_SEGMENT_BYTE_SEC
    try:
        value = float(raw)
    except ValueError:
        return _UPSTREAM_FIRST_SEGMENT_BYTE_SEC
    return value if value > 0 else None

# Wall-clock budget for the upstream to send RESPONSE HEADERS (time to first
# byte) on a playlist fetch. The 12 s deadline above bounds the BODY only —
# `_BufferedFetch`/`_iter_upstream_bounded` start counting once the response
# object exists, so header-level stalls were unbounded.
#
# Measured 2026-10-28 (§49.3 of runs/TC-20261027-preview-3s.md), Twitch playlist
# host, one afternoon:
#   event=upstream_playlist  server_ms / ttfb_ms / status(200)
#     20453/20453   8578/8578   8000/8000   6969/6969
#     6000/5703     5844/5844   5657/5657   3640/3640
# `server_ms == ttfb_ms` in every row: the app was WAITING, not working. The
# 20.4 s sample is above hls.js's own `manifestLoadingTimeOut` (10 s), so the
# browser had already abandoned that request while the server held an executor
# for a response nobody would read. Four seconds is comfortably above a healthy
# playlist TTFB (172–406 ms measured on this host) and far below the stall.
_UPSTREAM_PLAYLIST_TTFB_SEC = 4.0
# A LIVE playlist on the player's path gets less than that, because the fallback
# the 4 s budget exists to reach does not exist for a session that has never been
# fetched. Measured 2026-11-05 (client trace, sid 944819119c0d4b78, cold click on
# a Kick tile): `GET .../master.m3u8` at +93 ms, no headers for 3.997 s - exactly
# this budget - then UpstreamTtfbTimeout, no cached rung, no stale rung, error;
# hls.js retried and media arrived at +4090 ms. The 4 s bought nothing there.
# Healthy live playlist TTFB measured on the same box: 94-703 ms.
_UPSTREAM_LIVE_PLAYLIST_TTFB_SEC = _env_sec("VODRIP_LIVE_PLAYLIST_TTFB_SEC", 1.5)
# The delay before a second identical playlist GET rides a fresh connection.
#
# Measured on this box over 3 009 upstream playlist fetches: p50 281 ms, p75
# 468, p90 688, p95 828, p99 1 421, max 6 844. Two honest notes, because the
# first version of this comment claimed the opposite:
#
# * 550 ms is just past p75, so ROUGHLY A FIFTH of healthy fetches are now
#   duplicated. That is the price, and it is paid in small playlist bodies on a
#   CDN that already serves them - but it is paid on the same socket budget the
#   click is competing for, so the threshold is not free.
# * 700 ms (the first value) usually finished at ~1 000 ms, which was the entire
#   cold-click margin measured in section 104. A hedge that fires after the
#   budget is already lost is not a hedge.
_PLAYLIST_HEDGE_SEC = _env_sec("VODRIP_PLAYLIST_HEDGE_SEC", 0.55)

# Segments/keys/init get a larger header budget than playlists: a healthy CDN
# answers headers in <1 s, but a 7 MB YouTube fragment on a busy edge is not the
# same request shape as a 4 KB rung. Measured stalls on this path were 5.8-6.5 s
# of a `segment_serve` that had produced no bytes yet, so the budget must sit
# above healthy and below the stall.
_UPSTREAM_SEGMENT_TTFB_SEC = 6.0


class UpstreamTtfbTimeout(RuntimeError):
    """The upstream sent no response headers inside the TTFB budget.

    Distinct from a body-read timeout so the playlist path can answer with a
    stale-but-usable rung instead of propagating a hard failure.
    """


def _open_with_ttfb(open_fn, ttfb_sec: float, url_label: str, hedge_sec: Optional[float] = None):
    """Open an upstream response but never wait past ``ttfb_sec`` for headers.

    The request call itself blocks until headers arrive, and neither libcurl's
    low-speed abort (ceil(connect+read)) nor requests' per-recv timeout bounds
    THAT stage — a host that trickles header bytes can hold the caller for tens
    of seconds inside the call, which is what the 20.4 s sample above was. So the
    call runs in a daemon thread and the caller waits on a wall clock.

    On expiry the abandoned request is reaped in another daemon thread: joined
    once (bounded), and its response closed as soon as it lands, so a late CDN
    answer cannot leak a socket or resurrect this request.

    HEDGED REQUESTS (``hedge_sec``). A bound only limits the DAMAGE a stall can
    do; it does not remove the stall. Measured on this box (2026-10-30, box at
    60% CPU): one live click spent 1 770 ms inside a single media-playlist fetch
    and 941 ms inside the next, against a 63 ms median for the same request -
    the tail is a stalled CONNECTION, and no timeout turns a stalled connection
    into a fast one. So when the first attempt has not produced headers after
    ``hedge_sec``, a SECOND identical GET is started on a fresh connection and
    the first one to answer wins; the loser is closed as soon as it lands. The
    request is idempotent (a playlist GET), and the extra cost is paid only on
    the slow path, in bytes that were going to be discarded anyway.

    ``hedge_sec=None`` (the default, and every pre-existing caller) keeps the
    old single-attempt behaviour exactly.
    """
    box: dict = {}
    done = threading.Event()
    lock = threading.Lock()
    losers: list = []

    def _open() -> None:
        try:
            resp = open_fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller side
            with lock:
                if not done.is_set():
                    box["error"] = exc
                    done.set()
            return
        with lock:
            if done.is_set():
                # Another attempt won the race: this response must not leak.
                losers.append(resp)
                return
            box["resp"] = resp
            done.set()

    worker = threading.Thread(target=_open, name="upstream-ttfb", daemon=True)
    worker.start()
    started = time.monotonic()
    hedged = False
    if hedge_sec is not None and not done.wait(hedge_sec):
        hedged = True
        threading.Thread(target=_open, name="upstream-ttfb-hedge", daemon=True).start()
    remaining = ttfb_sec - (time.monotonic() - started)
    if not done.wait(max(0.0, remaining)):
        def _reap() -> None:
            done.wait(_UPSTREAM_READ_TIMEOUT_SEC * 2)
            late = box.get("resp")
            for r in ([late] if late is not None else []) + losers:
                try:
                    r.close()
                except Exception:  # noqa: BLE001 - closing a stalled stream
                    logger.debug("hls: swallowed in a best-effort path", exc_info=True)

        threading.Thread(
            target=_reap, name="upstream-ttfb-reap", daemon=True,
        ).start()
        raise UpstreamTtfbTimeout(
            f"Upstream sent no response headers within {ttfb_sec:.1f}s for {url_label}"
        )
    if losers:
        # Close the hedged loser in the background: it may still be opening.
        def _close_losers() -> None:
            for r in losers:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    logger.debug("hls: swallowed in a best-effort path", exc_info=True)

        threading.Thread(target=_close_losers, name="upstream-hedge-close", daemon=True).start()
    if "error" in box and done.is_set() and box.get("resp") is None:
        raise box["error"]
    return box.get("resp")


def _drain_upstream(
    resp: object,
    max_bytes: int,
    deadline_sec: float,
    url_label: str,
) -> list[bytes]:
    """Read ``resp.iter_content`` to the end under a hard wall-clock budget.

    Runs on the caller's fetch thread (``_BufferedFetch``), never on the caller
    itself: one chunk read can block far past any Python-side deadline —
    curl_cffi's streaming iter_content() is a bare queue.get() (bounded only by
    libcurl's low-speed abort, ceil(connect+read) seconds) and requests' read
    timeout is per-socket-recv — which is why the read cannot happen on the
    thread that owes the browser a response.
    """
    deadline = time.monotonic() + deadline_sec
    result: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=_UPSTREAM_CHUNK_BYTES):
        if not chunk:
            continue
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"Upstream read stalled/timed out after {deadline_sec:.0f}s for {url_label}"
            )
        result.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise RuntimeError(
                f"Upstream response exceeds {max_bytes} byte cap for preview fetch"
            )
    return result


# How long a fetch thread waits, once it has the response object, for the caller
# to say "drain this" or "forget it". The caller always says one of the two
# (`drain`/`abandon` in `_http_get_bytes`); the bound only exists so a future
# caller bug cannot park a thread and its socket forever.
_BUFFERED_FETCH_PERMIT_WAIT_SEC = _UPSTREAM_READ_TIMEOUT_SEC * 2


class _BufferedFetch:
    """A buffered upstream fetch: ONE daemon thread that opens and then drains.

    Both stages block on the socket, and neither can be bounded from the thread
    that owes the browser a response: the request call blocks until headers
    arrive (libcurl's low-speed abort fires only after ceil(connect+read) = 18 s
    with this client's timeout), and every body read blocks inside the same
    window. So the buffered path used to pay TWO threads per fetch —
    `upstream-ttfb` for the headers and `upstream-read` for the body — where the
    streamed sibling `_iter_upstream_bounded` pays one. Measured 2026-11-05 on
    this box against the live Twitch CDN with a temporary thread counter (five
    samples per shape, two paired before/after rounds): the old
    `_http_get_bytes` created 2 threads per fetch on every sample — an
    `upstream-ttfb` alive for the header wait (78-547 ms) plus an
    `upstream-read` alive for the body (0-547 ms) — for the master playlist, a
    media playlist AND a 732 KB segment. A live preview asks for a master, a
    media playlist and then a segment every few seconds, so the second thread
    was charged to every one of them; each spawn cost 0.25-1.1 ms in situ when
    the box was calm and p50 9.8-56 ms when peer lanes saturated it (200-spawn
    loop, max 0.9 s), i.e. the extra spawn itself became a contended step.
    This version's census reports 1 thread per fetch (except a master, where
    the hedge below is a second, by design) and first-byte times inside the
    old arm's band — master 78-438 ms before vs 94-609 ms after, media
    78-359 vs 94-672, segment 110-203 vs 219-328 — and that spread tracks the
    box's peer load, not the arm: the calm arm's spawn loop measured p50
    0.25 ms where the loaded arm's measured 56 ms.

    One thread does both stages here, and the caller keeps both properties that
    made the pair look necessary:

    * FIRST BYTES AT THE SAME MOMENT. The `ready` event is set by this thread
      the instant ``open_fn`` returns, so the caller learns about the response
      exactly when it did before — that moment is where the 3000 ms budget
      lives. Each event wait is bounded by the caller's budget instead of by a
      join on a second thread.
    * THE SAME ABANDONABILITY. A header stall raises UpstreamTtfbTimeout after
      ``ttfb_sec``; a body stall raises RuntimeError after ``deadline_sec``; and
      a response that lands AFTER the caller gave up is closed by the thread
      that opened it, because that thread owns it until it hands it over. (The
      old design needed a third `upstream-ttfb-reap` thread for exactly that
      late response; it is gone too.)

    The handshake is one event each way: `_ready` (this thread → caller) and
    `_permit` (caller → this thread: drain or forget). A hedged attempt races
    for the same claim; a loser closes the response it opened and never drains
    it.
    """

    def __init__(
        self,
        open_fn: Callable[[], object],
        max_bytes: int,
        url_label: str,
    ) -> None:
        self._open_fn = open_fn
        self._max_bytes = max_bytes
        self._label = url_label
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._permit = threading.Event()
        self._drained = threading.Event()
        self._resp: Optional[object] = None
        self._abandoned = False
        self._deadline_sec = 0.0
        self._worker: Optional[threading.Thread] = None
        self.error: Optional[BaseException] = None
        self.body_error: Optional[BaseException] = None
        self.chunks: list[bytes] = []

    def start(self, name: str = "upstream-fetch") -> None:
        self._spawn(name)

    def _spawn(self, name: str) -> None:
        threading.Thread(target=self._attempt, name=name, daemon=True).start()

    def _attempt(self) -> None:
        """Open the response, claim it, wait for the caller, then drain it."""
        try:
            resp = self._open_fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller side
            with self._lock:
                if self._resp is not None or self._abandoned:
                    return  # a sibling attempt's answer (or the caller) stands
                self.error = exc
                self._ready.set()
            self._drained.set()
            return
        with self._lock:
            won = self._resp is None and not self._abandoned
            if won:
                self._resp = resp
                self._worker = threading.current_thread()
                self._ready.set()
        if not won:
            # A sibling attempt answered first, or the caller gave up while this
            # one was still opening. This response is OURS: close it here and
            # never drain it, so a late CDN answer cannot leak a socket. It must
            # also leave `_drained` alone: the winner still owes the caller a
            # body, and a loser ending the drain would hand back a short one.
            self._close(resp)
            return
        if not self._permit.wait(_BUFFERED_FETCH_PERMIT_WAIT_SEC) or self._abandoned:
            self._close(resp)
            self._drained.set()
            return
        try:
            self.chunks = _drain_upstream(
                resp, self._max_bytes, self._deadline_sec, self._label
            )
        except BaseException as exc:  # noqa: BLE001 - re-raised by drain()
            self.body_error = exc
        finally:
            self._drained.set()

    def wait_headers(self, ttfb_sec: float, hedge_sec: Optional[float] = None):
        """Wait for the response object, or raise UpstreamTtfbTimeout.

        ``hedge_sec`` starts a second identical attempt on a fresh connection
        once this one has produced nothing for that long; the first answer wins
        (see `_open_with_ttfb`, whose race this is).
        """
        started = time.monotonic()
        if hedge_sec is not None and not self._ready.wait(hedge_sec):
            self._spawn("upstream-fetch-hedge")
        remaining = ttfb_sec - (time.monotonic() - started)
        if not self._ready.wait(max(0.0, remaining)):
            self.abandon()
            raise UpstreamTtfbTimeout(
                f"Upstream sent no response headers within {ttfb_sec:.1f}s for {self._label}"
            )
        if self._resp is None:
            # A hedge may still be in flight: abandon so that it closes its own
            # response when it lands instead of parking on the permit.
            self.abandon()
            if self.error is not None:
                raise self.error
            raise RuntimeError(f"Upstream fetch produced no response for {self._label}")
        return self._resp

    def drain(self, deadline_sec: float) -> list[bytes]:
        """Let the fetch thread read the body, bounded by ``deadline_sec``."""
        self._deadline_sec = deadline_sec
        self._permit.set()
        stalled = (
            f"Upstream read stalled/timed out after {deadline_sec:.0f}s for {self._label}"
        )
        if not self._drained.wait(deadline_sec) or self._abandoned:
            if not self._drained.is_set():
                self.abandon()
            raise RuntimeError(stalled)
        if self.body_error is not None:
            raise self.body_error
        return self.chunks

    def abandon(self) -> None:
        """Give up: never drain this body, release the response if it exists.

        A response that is still opening is closed by its own thread the moment
        it lands, so the caller can walk away at any point without a reaper.
        """
        with self._lock:
            self._abandoned = True
            resp = self._resp
            worker = self._worker
        self._permit.set()
        if resp is not None and worker is not None:
            threading.Thread(
                target=_abort_upstream_read,
                args=(resp, worker),
                name="upstream-abort",
                daemon=True,
            ).start()

    @staticmethod
    def _close(resp: object) -> None:
        try:
            resp.close()
        except Exception:  # noqa: BLE001 - closing a stalled stream
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)


def _abort_upstream_read(resp: object, worker: threading.Thread) -> None:
    """Close a stalled upstream response and reap its drain thread.

    Runs in a daemon thread so the caller never waits on the abort: closing a
    curl_cffi stream waits for libcurl's low-speed abort, a requests stream
    for the blocked recv to error out.
    """
    try:
        resp.close()
    except Exception:
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    worker.join(timeout=_UPSTREAM_READ_TIMEOUT_SEC * 2)


def _iter_upstream_bounded(
    resp: object,
    deadline_sec: float,
    url_label: str,
    first_chunk_deadline_sec: Optional[float] = None,
) -> Iterator[bytes]:
    """Yield ``resp.iter_content`` chunks under a wall-clock IDLE watchdog.

    Streaming sibling of _BufferedFetch: each chunk resets the budget,
    so a slow-but-flowing transfer completes while a 0 B/s stall (blocked
    iter_content queue.get) aborts after deadline_sec. On expiry the response
    is closed from a daemon thread (same reasoning as _BufferedFetch) and
    RuntimeError propagates to the caller, so the proxy responds fast instead
    of pinning a PREVIEW_EXECUTOR worker up to libcurl's 3600s low-speed
    window.

    ``first_chunk_deadline_sec`` is the budget for the FIRST chunk only, and it
    exists because the first segment of a live preview is the one the 3 s budget
    is spent on. Measured 2026-11-05: a Twitch CDN segment
    (`889f5150103c.j.cloudfront.hls.ttvnw.net/v1/segment/...`) returned 0 B for
    the whole 12 s idle budget, and the gate's `live#1` arm recorded **10 433 ms**
    - the bound, not the product. A first byte that has not arrived after ~2.5 s
    is a stalled connection, and a player retries a missing fragment; it cannot
    recover from a fragment it is still waiting for at 12 s.

    one short-lived drain thread per fetch; move to a shared
    executor if profiling ever shows the spawn cost.
    """
    q: "queue.Queue[object]" = queue.Queue(maxsize=64)
    drained: List[Exception] = []
    sentinel = object()

    def _drain() -> None:
        try:
            for chunk in resp.iter_content(chunk_size=_UPSTREAM_CHUNK_BYTES):
                q.put(chunk)
            q.put(sentinel)
        except Exception as exc:
            drained.append(exc)
            q.put(sentinel)

    worker = threading.Thread(target=_drain, name="upstream-drain", daemon=True)
    worker.start()
    aborted = False

    def _abort() -> None:
        nonlocal aborted
        if aborted:
            return
        aborted = True
        threading.Thread(
            target=_abort_upstream_read,
            args=(resp, worker),
            name="upstream-abort",
            daemon=True,
        ).start()

    first_budget = deadline_sec
    if first_chunk_deadline_sec is not None:
        first_budget = min(first_chunk_deadline_sec, deadline_sec)
    try:
        budget = first_budget
        deadline = time.monotonic() + budget
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _abort()
                raise RuntimeError(
                    f"Upstream read stalled/timed out after {budget:.1f}s for {url_label}"
                )
            try:
                chunk = q.get(timeout=remaining)
            except queue.Empty:
                continue
            if chunk is sentinel:
                if drained:
                    raise drained[0]
                return
            if chunk:
                budget = deadline_sec
                deadline = time.monotonic() + deadline_sec
            yield chunk
    finally:
        # Consumer abandoned the stream early (byte cap, caller error) — reap
        # the drain thread without waiting on a possibly-stalled recv.
        if worker.is_alive() and not drained:
            _abort()


def _http_get_bytes(
    session: PreviewSession,
    url: str,
    range_header: Optional[str] = None,
    *,
    _retried: bool = False,
    timing: Optional[dict] = None,
    allow_refresh: bool = True,
) -> Tuple[bytes, str, dict, int]:
    """Fetch upstream bytes. curl_cffi must use stream=False or .content is empty.

    ``timing`` is an optional out-param: when a dict is passed it is filled with
    ``ttfb_ms`` (time until response headers). TTFB and body are timed apart
    because a slow segment line can be a slow CDN *response* or a slow transfer,
    and those two need opposite fixes.

    ``allow_refresh=False`` is for BACKGROUND work (the live-edge prewarm):
    a 403 on a URL nobody is watching must not re-resolve the session, because
    the re-resolve swaps the synthetic master and clears the resource map —
    including the live level id the player is polling. Measured 2026-11-09:
    one prewarmed (already spent) googlevideo segment 403'd at +4 s, the
    session re-resolved, and the player's next playlist reload answered
    `404 Unknown preview resource` forever while the gate read "frozen: clock
    still for 15 s". A background warm swallows its failures; the player's
    own 403 still takes the self-heal path.
    """
    host = urlparse(url).hostname or ""
    if not _host_allowed(host, session):
        # Same message contract as session._open_upstream_stream: name the
        # session and the URL, because the empty-host case is a relative URL
        # reaching the upstream fetch, not a legitimately blocked host.
        raise PermissionError(
            "URL host not allowed for preview: "
            f"{host or '<empty>'} (session={session.session_id} kind={session.kind} "
            f"master={str(session.master_url)[:80]!r} url={str(url)[:80]!r})"
        )
    if not _validate_proxy_url(url):
        raise PermissionError(f"URL resolves to private/internal address: {url[:80]}")

    headers = _request_headers(session, range_header, host=host)
    is_playlist = _is_playlist_url(url)
    # 512KB was meant for key/init fetches; YouTube master playlists
    # for long VODs can be several MB. Use the rewritten-playlist cap (32MB)
    # for playlist fetches instead of the small key-fetch cap.
    max_bytes = (
        MAX_SEGMENT_BYTES
        if range_header
        else (_MAX_REWRITTEN_PLAYLIST_BYTES if is_playlist else MAX_SEGMENT_BYTES)
    )
    timeout = (_UPSTREAM_CONNECT_TIMEOUT_SEC, _UPSTREAM_READ_TIMEOUT_SEC)

    def _do_get():
        try:
            # NO per-request QUIC (2026-10-30). googlevideo used to be fetched
            # with http_version="v3" and no connection pooling, which pays a
            # fresh QUIC handshake on EVERY fragment. Measured on cold
            # googlevideo fragments with the same client: v3 4.6-7.5 MB/s,
            # pooled HTTP/1.1 6.5-8.5 MB/s — and the pooled path also reuses the
            # connection. The one fragment a live click blocks on is 9-11 MB, so
            # that difference is the budget.
            http_version = None

            http_pool = _get_upstream_session()
            if http_version:
                # Per-request with explicit http_version (QUIC not poolable)
                try:
                    from curl_cffi import requests as cffi_requests
                    return cffi_requests.get(
                        url,
                        headers=headers,
                        impersonate="chrome",
                        stream=True,
                        timeout=timeout,
                        http_version=http_version,
                    )
                except ImportError:
                    import requests
                    return requests.get(url, headers=headers, stream=True, timeout=timeout)
            # Pooled connection — avoids TCP+TLS handshake per segment
            if hasattr(http_pool, 'get'):
                return http_pool.get(url, headers=headers, stream=True, timeout=timeout)
            import requests
            return requests.get(url, headers=headers, stream=True, timeout=timeout)
        except ImportError:
            import requests
            return requests.get(url, headers=headers, stream=True, timeout=timeout)

    # Header-level stalls are bounded for BOTH kinds: playlists on the tighter
    # 4 s budget, segments/keys on a larger one. Measured on the segment path:
    # 6 532 / 6 094 / 5 782 ms of `segment_serve path=upstream`, all of it paid
    # before a single byte of video reached the player.
    _ttfb_budget = (
        _UPSTREAM_PLAYLIST_TTFB_SEC if is_playlist else _UPSTREAM_SEGMENT_TTFB_SEC
    )
    if is_playlist and getattr(session, "is_live", False):
        # A live playlist has no cached rung to fall back on the first time, so
        # waiting the full 4 s can only turn slowness into a late failure.
        _ttfb_budget = _UPSTREAM_LIVE_PLAYLIST_TTFB_SEC
    _open_t0 = time.monotonic()
    # A playlist is a few KB and is on EVERY click's critical path, so it is the
    # one fetch worth hedging (see _BufferedFetch.wait_headers; the streamed
    # playlist path runs the same race in _open_with_ttfb). Segments are
    # megabytes: duplicating one would trade bandwidth for a tail that the TTFB
    # bound already caps.
    fetch = _BufferedFetch(_do_get, max_bytes, url[:80])
    fetch.start()
    resp = fetch.wait_headers(
        _ttfb_budget,
        hedge_sec=_PLAYLIST_HEDGE_SEC if is_playlist else None,
    )
    if timing is not None:
        timing["ttfb_ms"] = (time.monotonic() - _open_t0) * 1000.0

    if resp.status_code in _AUTH_ERROR_CODES:
        if not _retried and session.platform == "YouTube":
            # SAME RULE AS `proxy._open_upstream_stream`: a signed googlevideo
            # URL is refused on its FIRST attempt and served after (measured
            # 2026-11-22: 1 of 12 attempts refused, the other 11 answered 206).
            # A re-resolve returns a different signature that repeats the
            # refusal, so it pays ~1 s and reproduces the failure. One reopen
            # of the same URL is the retry the CDN wants.
            fetch.abandon()
            return _http_get_bytes(
                session,
                url,
                range_header,
                _retried=True,
                timing=timing,
                allow_refresh=allow_refresh,
            )
        new_url = None
        if not _retried and allow_refresh and session.platform == "YouTube":
            new_url = _youtube_refresh_and_remap(session, url)
        elif not _retried and session.platform == "Twitch":
            key = getattr(session, "session_id", "")
            with _transplant_lock:
                if key in _transplant_inflight:
                    fetch.abandon()
                    raise StalePreviewUrls(
                        f"upstream HTTP {resp.status_code} for {url[:80]}"
                    )
                _transplant_inflight.add(key)
            try:
                new_url = _twitch_refresh_and_remap(session, url)
            finally:
                with _transplant_lock:
                    _transplant_inflight.discard(key)
        if new_url:
            fetch.abandon()
            return _http_get_bytes(
                session,
                new_url,
                range_header,
                _retried=True,
                allow_refresh=allow_refresh,
            )
        fetch.abandon()
        raise StalePreviewUrls(f"upstream HTTP {resp.status_code} for {url[:80]}")
    try:
        resp.raise_for_status()
    except BaseException:
        # The body is never wanted: let the fetch thread drop the response
        # instead of parking it for the permit.
        fetch.abandon()
        raise
    deadline_sec = (
        _UPSTREAM_SEGMENT_DEADLINE_SEC
        if not is_playlist
        else _UPSTREAM_PLAYLIST_DEADLINE_SEC
    )
    try:
        chunks = fetch.drain(deadline_sec)
    finally:
        # Released on EVERY path, including a body that raised: the caller owns
        # the response once it has its bytes, and a raised exception is not a
        # reason to leak the connection (the old two-thread version did).
        if timing is not None:
            timing["body_ms"] = (time.monotonic() - _open_t0) * 1000.0 - timing.get(
                "ttfb_ms", 0.0
            )
        try:
            resp.close()
        except OSError:
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    data = b"".join(chunks)
    ctype = _guess_content_type(url, resp.headers.get("Content-Type", ""))
    if session.platform == "YouTube":
        from services.youtube_diag import log_preview_upstream

        note = ""
        if is_playlist and data and not data.lstrip().startswith(b"#EXTM3U"):
            note = "playlist_body_not_m3u8"
        elif not is_playlist and len(data) == 0:
            note = "empty_body"
        log_preview_upstream(
            "upstream_fetch",
            session.session_id,
            resp.status_code,
            len(data),
            ctype,
            url,
            note=note,
        )
    out_headers: dict = {"Accept-Ranges": "bytes"}
    for key in ("Content-Range", "Content-Length"):
        if key in resp.headers:
            out_headers[key] = resp.headers[key]
    if not out_headers.get("Content-Length") and data:
        out_headers["Content-Length"] = str(len(data))
    session.touch()
    status = resp.status_code
    if range_header and status == 200:
        status = 206
    return data, ctype, out_headers, status
from concurrent.futures import ThreadPoolExecutor as _TPE
from concurrent.futures import TimeoutError as FuturesTimeoutError
def proxy_master(
    session_id: str,
    range_header: Optional[str] = None,
) -> Tuple[bytes, str, dict, int]:
    """Serve the master resource: HLS playlist text or a single progressive MP4.

    For ``kind == "hls"`` this returns the rewritten master playlist text.
    For ``kind == "progressive"`` it streams the underlying MP4 through the
    preview proxy so the frontend can use a native ``<video>`` element.
    """
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.kind == "progressive":
        raise ValueError("Use open_progressive_proxy for progressive streams")
    # hls.js asks for the master exactly ONCE per open, so this stamp is the
    # honest "a person just started watching" clock. It no longer GATES the
    # stale serve (see preview.session.LIVE_RUNG_SERVED_STALE_MAX_SEC): a rung
    # is served stale on every reload, refreshed behind the request, and only
    # the rung's own age bounds it.
    session.live_open_at = time.time()
    if getattr(session, "is_live", False):
        # Someone is watching: keep this session's master from lapsing under the
        # player's next open (see LIVE_MASTER_KEEPWARM_AGE_SEC below).
        _start_live_keepwarm()
    if (
        getattr(session, "dash_window_hls", False)
        and not session.custom_master
        and session.variant_entries
    ):
        # warm-snapshot reuse can lose custom_master — rebuild the
        # window-HLS master from memory (variant entries + local resource URL)
        # instead of fetching upstream, which stalls the manifest request past
        # hls.js's manifestLoadingTimeOut and aborts it.
        from services.preview.session import _pick_mux_height
        from services.preview.window_hls import _build_youtube_window_hls_master

        session.custom_master = _build_youtube_window_hls_master(
            session, _pick_mux_height(session, fast=True)
        )
    if session.custom_master:
        data = session.custom_master.encode("utf-8")
        from services.youtube_diag import log_preview_upstream

        log_preview_upstream(
            "master_synthetic",
            session_id,
            200,
            len(data),
            "application/vnd.apple.mpegurl",
            session.entry_url or "",
        )
        # This is the body a live arm actually plays: for a live session the
        # synthetic "master" IS the media playlist (a rung with real segment URLs),
        # so hls.js asks for it once and then goes straight to fragments. Auditing
        # only `proxy_playlist` therefore missed the exact body §56.1 is about —
        # measured 2026-10-28: one audited serve across a whole five-arm batch while
        # three master requests were served from this branch.
        try:
            _audit_playlist_body_sids(session_id, data, session.entry_url or "")
        except Exception:  # noqa: BLE001 - never fail a master serve
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)
        return data, "application/vnd.apple.mpegurl", {"Cache-Control": "no-cache"}, 200
    # A LOCAL MP4 THAT IS READY BEATS A MANIFEST THAT IS NOT. Measured 2026-11-08
    # (`verify-warm-instant.mjs --phase`): warm YouTube rows answered this route
    # 404 in 5-6 ms ten to eleven times over 527-577 ms before the player fell
    # back to stream.mp4 — the warm clip was on disk the entire time. Answer 409
    # ("progressive — use stream.mp4"), which both players flip on in ONE step
    # instead of retrying a manifest that cannot be served yet.
    if getattr(session, "cached_progressive_path", None):
        from services.preview.proxy import PreviewProgressiveReady

        raise PreviewProgressiveReady(
            "Preview session is progressive - use stream.mp4"
        )
    # A WARM YOUTUBE HEAD IS THE ONLY THING GUARANTEED TO DECODE NOW.
    #
    # MEASURED 2026-11-09 (`verify-warm-instant.mjs --phase`, youtube row1
    # wqjecNJPAnU): this route answered 503 four times over 12.4 s (the first
    # attempt alone took 6.1 s) while the row's warm head had been on disk the
    # whole time — the gate's own status probe read `ready=true seconds=6`
    # immediately before and after the click, and the frame landed at 13 385 ms
    # against a 400 ms budget. The session carried an upstream master from the
    # warm snapshot, so this route proxied a signed googlevideo playlist whose
    # signature no longer served and hls.js retried it. The head is not signed
    # and `stream.mp4` already knows how to serve it (`prog_head` splices past it
    # when there is an upstream to continue with). Answering 409 moves the player
    # to the local bytes in ONE step, which is the whole contract of a warm row.
    #
    # Only the shape with NO synthetic master can reach here: every resolved
    # YouTube HLS session carries `custom_master` and returned above, so a
    # healthy window-HLS preview never takes this branch.
    if (
        getattr(session, "platform", "") == "YouTube"
        and not getattr(session, "is_live", False)
        and not session.custom_master
    ):
        from services.preview.prog_head import prog_head_status
        from services.preview.proxy import PreviewProgressiveReady

        if prog_head_status(getattr(session, "vod_url", "") or "").get("ready"):
            raise PreviewProgressiveReady(
                "Preview session is progressive - use stream.mp4"
            )
    # Some create paths store the LOCAL proxy path in `master_url` (the YT
    # window-HLS and progressive builders do exactly that). Handing a relative
    # URL to the upstream fetch is not a blocked host — it is no host at all,
    # and it surfaced as a stock 500 with an empty host name. MEASURED
    # 2026-10-23: `GET /api/preview/hls/<sid>/master.m3u8 -> 500 "URL host not
    # allowed for preview: "` on a live click; hls.js treats a failed manifest
    # as fatal, the popup silently recreated the session and the user watched a
    # spinner for the difference. Serve the resolved entry instead — the player
    # reads a media playlist at the manifest URL perfectly well.
    upstream_master = session.master_url or ""
    if "://" not in upstream_master:
        # A WARMED VOD must not wait on a resolve it does not need: the head and
        # its media playlist are already on disk, so answer the master from them
        # instead of 404ing until the platform resolve returns (measured
        # 2026-11-08, 24/24 gate arms: 404 in 16 ms repeated, then the frame at
        # 629-4699 ms). This path only fires when the click was promised instant
        # playback - the same fact /api/preview/warm/status reports to the client.
        from services.preview.vod_head import warmed_media_playlist

        warm = warmed_media_playlist(
            getattr(session, "vod_url", "") or "", getattr(session, "platform", "") or ""
        )
        if warm:
            from services.preview.playlist import _proxy_url
            from services.youtube_diag import log_preview_upstream

            media_url, bandwidth = warm
            host = urlparse(media_url).hostname
            if host:
                session.allowed_hosts.add(host)
            # THE MEDIA PLAYLIST IS THE MANIFEST. The warm store already holds
            # the ONE rung the player would pick, already rewritten for this
            # session (segment URLs → local resource ids that hit the head's
            # index), so answering it here removes a whole round trip from the
            # click. Measured 2026-11-09 on the gate's Twitch/Kick arms: the
            # 123-byte master was served in 0-78 ms from disk, and the player
            # then paid a SECOND request for the media playlist — whose key is
            # the signed upstream URL, so a rotated signature made that request
            # cold, and the playlist it fetched named the NEW token, which missed
            # the segment index too (2 768 ms for a 21 KB fragment that was on
            # disk the whole time). hls.js accepts a media playlist at the
            # manifest URL — the live path has always relied on exactly that.
            body = None
            try:
                from services.preview.vod_head import lookup_playlist

                body = lookup_playlist(session, media_url)
            except Exception:  # noqa: BLE001 - a warm serve must never fail
                logger.debug("hls: swallowed in a best-effort path", exc_info=True)
            if body:
                # The SAME rule the media-playlist route applies to the same
                # body: the long-VOD window (`proxy_playlist` wraps every arm
                # that can produce one, and a seek is defined against the
                # window it served) plus the body audit. Serving the warm bytes
                # here must not be a second convention.
                body = _long_vod_window_body(session, media_url, body)
                try:
                    _audit_playlist_body_sids(session_id, body, media_url)
                except Exception:  # noqa: BLE001 - never fail a master serve
                    logger.debug("hls: swallowed in a best-effort path", exc_info=True)
                log_preview_upstream(
                    "master_warm_media", session_id, 200, len(body),
                    "application/vnd.apple.mpegurl", session.entry_url or "",
                )
                return body, "application/vnd.apple.mpegurl", {"Cache-Control": "no-cache"}, 200
            body = (
                "#EXTM3U\n#EXT-X-VERSION:3\n"
                f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth}\n"
                f"{_proxy_url(session, media_url)}\n"
            ).encode("utf-8")
            log_preview_upstream(
                "master_warm_head", session_id, 200, len(body),
                "application/vnd.apple.mpegurl", session.entry_url or "",
            )
            return body, "application/vnd.apple.mpegurl", {"Cache-Control": "no-cache"}, 200
        fallback = getattr(session, "entry_url", "") or ""
        if "://" not in fallback:
            # A WARM YOUTUBE HEAD IS THE MASTER'S ANSWER: 409 "this session is
            # progressive — use stream.mp4", which both players flip on in ONE
            # step. The old 503 ("no upstream master yet") made hls.js wait its
            # whole manifest retry (measured 2026-11-09: 1 004 ms per row, twice
            # per arm) for a resolve the player does not need — the head is
            # already servable (open_progressive_proxy serves it while the
            # session has no entry URL).
            if getattr(session, "platform", "") == "YouTube":
                from services.preview.prog_head import prog_head_status
                from services.preview.proxy import PreviewProgressiveReady

                if prog_head_status(getattr(session, "vod_url", "") or "").get("ready"):
                    raise PreviewProgressiveReady(
                        "Preview session is progressive - use stream.mp4"
                    )
            # THE MEDIA ROUTE REBUILDS A MISSING PLAYBACK STATE. A session can
            # outlive the fact that made it servable (the warm head above is
            # evicted by the refresher; a registry row can be restored with no
            # entry URL at all). Answering 404 there told the player the SESSION
            # was gone — the client destroys it on a 404 — while `/status` still
            # reported playlist_ready=true (measured 2026-11-09). One real
            # resolve puts an entry URL back; only when that fails is the
            # session genuinely unplayable, and then the answer is retryable.
            from services.preview.proxy import PreviewMasterUnavailable
            from services.preview.session import rebuild_session_master

            if rebuild_session_master(session_id):
                return proxy_master(session_id, range_header)
            # The next 12 s loop must be diagnosable from the RESPONSE: the gate
            # cell only shows `s=503`, and the 2026-11-09 outlier
            # (`master-retries(12442ms)-despite-ready`) named neither the row
            # nor why the rebuild failed, so it had to be re-derived by hand.
            raise PreviewMasterUnavailable(
                "Preview session has no upstream master yet — retry "
                f"[session={session_id[:8]} "
                f"url={getattr(session, 'vod_url', '') or '?'} "
                f"error={getattr(session, 'recovery_error', None) or 'none'}]"
            )
        upstream_master = fallback
    body, ctype, headers, status = proxy_playlist(session_id, upstream_master)
    return body, ctype, headers, status
# --- one upstream fetch per URL at a time -----------------------------------
#
# Two callers ask for the SAME upstream URL on a live click: the session's
# background prewarm (an attempt to have it ready before the player asks) and
# the player itself. Each used to run its own cold fetch, so the box paid twice
# for the same bytes and the two competed for the CPU clamp the watcher gives
# this process. That is true for playlists AND for fragments — and the fragment
# is 1 MB+ versus a few hundred KB of playlist.
#
# A waiter never starts a second fetch: it waits for the leader (bounded) and
# then re-reads the cache. The timeout is a liveness guard, not a budget — if
# the leader is stuck the waiter falls through and fetches for itself, exactly
# as before.
_UPSTREAM_INFLIGHT: "dict[str, threading.Event]" = {}
_UPSTREAM_INFLIGHT_LOCK = threading.Lock()
_UPSTREAM_JOIN_TIMEOUT_SEC = 20.0
# A LIVE joiner waits this long for the leader and then fetches its own copy.
#
# The 20 s guard above is a liveness guard for a bulk VOD playlist (0.5-2 MB),
# where duplicating the fetch is the expensive mistake. On the live click path it
# is the opposite: a live playlist is ~5 KB, and the leader is often a background
# warm whose upstream socket is stuck in the 15 s connect / 8 s read budget. The
# player then waits behind it, hls.js aborts the manifest at its own 10 s
# `manifestLoadingTimeOut`, retries, and joins the same stuck leader again.
#
# Measured 2026-10-27 13:30 on the real app with 12 live channels resolving in the
# background (probe `tmp/probe-chunk.mjs`, page's own resource timings):
#
#   master.m3u8@610+10003   live@10617+6480   master.m3u8@17098+10004   …
#
# i.e. three consecutive 10 004 ms master requests, each cut off by the PLAYER, while
# the server sat in `event.wait()`. A live first frame is a 3 s budget; 250 ms is the
# honest price of trying to be polite.
LIVE_UPSTREAM_JOIN_WAIT_SEC = 0.25
# A stale live rung is a latency bridge, not an answer, so it must hedge the
# refresh it kicks. Measured 2026-11-26 15:17:35 (owner Kick open, ledger
# `state/preview-timing.jsonl`): the player's reload was answered
# `playlist_serve path=stale_rung age_ms=5011` with `#EXT-X-MEDIA-SEQUENCE:1156`
# — the generation the player already held — while the refresh that same serve
# kicked landed `seq=1158` **107 ms later**. A player reload that comes back with
# the body it already has does not advance the edge, which is the whole reason it
# reloaded. 150 ms is the honest price: the refresh usually lands inside it (same
# 100-300 ms band as `upstream_playlist`), and if it does not, the stale body is
# still served, so no caller ever waits longer than this for nothing.
LIVE_STALE_HEDGE_SEC = 0.15
# Segments get more room than a playlist, but NOT 1.5 s: that was the size of the
# cold-click tail. Measured 2026-10-30 (26 strict-cold gate runs, API reloaded and a
# fresh browser context before every run): 25 green, one `live#1` at 3 302 ms, and
# the only leg long enough to explain it is this wait - a click that joins the
# prewarm's fragment gets 1.5 s of politeness, and if the leader is the stuck one it
# then fetches its own copy anyway (up to +2.5 s on the arm).
#
# 450 ms is the same threshold as the playlist hedge, for the same reason: healthy
# fragment fetches finish well inside it (measured ttfb 421-500 ms, whole body
# 484-711 ms), so a live leader is normally joined and read; past it the duplicate
# download is cheaper than the stall.
#
# It applies to the PLAYER's request only (``join_wait`` on proxy_segment). A
# background warm keeps the patient default: there is nobody waiting on it, and
# duplicating a multi-megabyte fragment to shave latency off a fetch nobody reads
# would spend the bandwidth that the click needs.
LIVE_SEGMENT_JOIN_WAIT_SEC = 0.45
# The prewarm's own patience: long, because it is not on anybody's critical path.
SEGMENT_JOIN_WAIT_BACKGROUND_SEC = 1.5


def _inflight_key(session, upstream_url: str) -> str:
    return f"{getattr(session, 'session_id', '')}\x1f{upstream_url}"


def _inflight_begin(key: str) -> Tuple[threading.Event, bool]:
    """(event, is_leader). Exactly one caller per key is the leader."""
    with _UPSTREAM_INFLIGHT_LOCK:
        existing = _UPSTREAM_INFLIGHT.get(key)
        if existing is not None:
            return existing, False
        event = threading.Event()
        _UPSTREAM_INFLIGHT[key] = event
        return event, True


def _inflight_finished(key: str, event: threading.Event) -> None:
    with _UPSTREAM_INFLIGHT_LOCK:
        if _UPSTREAM_INFLIGHT.get(key) is event:
            _UPSTREAM_INFLIGHT.pop(key, None)
    event.set()


def _playlist_ttl_for(session, upstream_url: str) -> float:
    """Cache lifetime for one upstream playlist, per URL role.

    Live sessions have THREE roles and they are not interchangeable:
    the master (stable rung list, long TTL), the media/rung playlist (moves with
    the live edge, short TTL), and — for VOD — the shared rewrite default.
    The master used to fall through to PLAYLIST_REWRITE_TTL_SEC (2 s) for live
    too, so a create whose warm finished early could still be outlived by a slow
    click and the player paid the upstream fetch again.
    """
    if getattr(session, "is_live", False) and upstream_url == session.master_url:
        # A live MASTER is a rung list: it does not move, so it can be cached for
        # a minute. But for YouTube live the resolved ENTRY *is* the media
        # playlist (the googlevideo manifest serves segments directly), and that
        # same URL moves every target duration. Applying the master TTL to it
        # froze the live preview: measured 2026-10-31, the same body
        # `MEDIA-SEQUENCE:1125`, 15 segments, was served on 14 consecutive
        # player reloads while `currentTime` sat at 29.89 s for a full minute -
        # the popup showed a still frame with no error, because hls.js was
        # polling a playlist that never grew. The long TTL now applies only when
        # the body really is a master (#EXT-X-STREAM-INF).
        text = getattr(session, "master_text", "") or ""
        if not text:
            cached_body = _playlist_cache(session).get(upstream_url)
            text = cached_body[0].decode("utf-8", "replace") if cached_body else ""
        if text and "#EXT-X-STREAM-INF" not in text:
            return session.playlist_ttl_sec or PLAYLIST_REWRITE_TTL_SEC
        return LIVE_MASTER_PLAYLIST_TTL_SEC
    ttl = PLAYLIST_REWRITE_TTL_SEC
    if session.playlist_ttl_sec > 0 and upstream_url != session.master_url:
        ttl = session.playlist_ttl_sec
    return ttl


def _playlist_cached(session, upstream_url: str, max_age: Optional[float] = None) -> Optional[bytes]:
    cached = _playlist_cache(session).get(upstream_url)
    if not cached:
        return None
    limit = _playlist_ttl_for(session, upstream_url) if max_age is None else max_age
    if time.time() - cached[1] < limit:
        # LRU touch: a playlist the player keeps asking for must not be evicted
        # in favour of a rung variant fetched once by a refresh thread.
        _playlist_cache_touch(session, upstream_url)
        return cached[0]
    return None


def _playlist_raw_bytes(session, upstream_url: str) -> bytes:
    """RAW upstream playlist body: this warm's own fetch, else one fetch.

    The three warm-time readers (`_resolve_preview_entry`,
    `_apply_growing_vod_duration`, `_prewarm_session`) need the upstream text:
    they parse `#EXT-X-STREAM-INF`, sum EXTINF, and `urljoin` segment URIs. They
    used to call `_http_get_bytes` around the cache, so a playlist fetched
    earlier in the SAME warm was fetched again — measured 2026-11-05 (PS08) on
    Twitch VOD 2918807240: `720p60/index-dvr.m3u8` at +609 ms (create probe) and
    again at +5 953 ms (warm climb leg).

    Read-through here means: within the playlist's own TTL, return the body that
    fetch already returned (byte-identical by construction — it is the stored
    bytes, not a rewrite), and only go upstream when there is nothing fresh to
    read. The 2 s TTL on a growing VOD's playlist therefore still re-probes.
    """
    hit = _read_raw_playlist(
        session, upstream_url, _playlist_ttl_for(session, upstream_url)
    )
    if hit is not None:
        return hit
    data, _, _, _ = _http_get_bytes(session, upstream_url)
    if data.lstrip().startswith(b"#EXTM3U"):
        _cache_raw_playlist(session, upstream_url, data)
    return data


# Refreshing a stale rung playlist must never happen on the request thread (that
# is the latency this exists to remove) and must not pile up one thread per
# player reload (hls.js reloads the rung every couple of seconds). One small pool
# plus the pending-key set below means at most one SUBMITTED refresh per URL.
_PLAYLIST_REFRESH_POOL = ThreadPoolExecutor(
    max_workers=LIVE_PLAYLIST_REFRESH_MAX_CONCURRENT,
    thread_name_prefix="preview-rung-refresh",
)
# Exactly one queued/running refresh per (session, url). Without this the
# in-flight dedupe below only fired INSIDE the worker, so a player reloading the
# rung every second still posted one pool task per reload (four workers, a queue
# that never emptied, and a receipt per refused turn). The set is cleared in the
# worker's `finally`, so a refresh that throws does not wedge the key forever.
_PLAYLIST_REFRESH_PENDING: Set[str] = set()
_PLAYLIST_REFRESH_PENDING_LOCK = threading.Lock()


def _refresh_pending_claim(key: str) -> bool:
    """True iff this caller is the one that must submit the refresh for `key`."""
    with _PLAYLIST_REFRESH_PENDING_LOCK:
        if key in _PLAYLIST_REFRESH_PENDING:
            return False
        _PLAYLIST_REFRESH_PENDING.add(key)
        return True


def _refresh_pending_release(key: str) -> None:
    with _PLAYLIST_REFRESH_PENDING_LOCK:
        _PLAYLIST_REFRESH_PENDING.discard(key)


def _refresh_playlist_async(
    session_id: str, upstream_url: str, *, touch: bool = True
) -> None:
    """Replace a stale cache entry in the background. Never raises.

    `touch=False` is for the KEEPER. `get_session` stamps `last_access`, which is
    the app's only record of "a player is asking for this", and the keeper is not
    a player: refreshing an un-clicked tile through `get_session` would promote
    that tile into `live_sessions_for_keepwarm`'s uncapped set and make an
    abandoned session cost a fetch every 40 s forever. Found by review 2026-10-30.
    """

    pending_key = f"{session_id}\x1f{upstream_url}"
    if not _refresh_pending_claim(pending_key):
        # A refresh for this exact URL is already queued or running. The reader
        # was handed the cached body; this turn had nothing left to do, and
        # posting a second task would only queue a receipt that says "inflight".
        return

    def _run() -> None:
        # RECEIPT ON BOTH PATHS (2026-10-27, §36.3 of the run record). The stale-rung
        # serve returns old bytes INSTANTLY and refreshes behind the player, so if
        # that background refresh is failing, every stale serve is masking a broken
        # refresh: the player gets a playlist that gets older and older with nothing
        # in the log to say why. `logger.debug` was invisible, so a failing refresh
        # and a successful one looked identical from outside.
        result = "refreshed"
        platform = ""
        try:
            session = get_session(session_id) if touch else peek_session(session_id)
            if not session:
                result = "no-session"
                return
            platform = getattr(session, "platform", "") or ""
            key = _inflight_key(session, upstream_url)
            event, is_leader = _inflight_begin(key)
            if not is_leader:
                result = "inflight"
                return  # someone else is already refreshing this exact URL
            try:
                _proxy_playlist_fetch(session, upstream_url)
            finally:
                _inflight_finished(key, event)
        except Exception as exc:  # noqa: BLE001 - background, must not propagate
            result = f"failed:{type(exc).__name__}"
            logger.debug("preview rung refresh failed: %s", exc)
        finally:
            # Released FIRST: the cache result is already written (or the attempt
            # failed), so the next reload may schedule the next refresh now.
            # Holding the key through the receipt below would keep a reader that
            # polls for that receipt from ever scheduling again.
            _refresh_pending_release(pending_key)
            try:
                from services.preview_timing import log_preview_timing

                log_preview_timing(
                    platform=platform,
                    surface="server",
                    event="playlist_refresh",
                    server_ms=0.0,
                    session_id=session_id or "",
                    detail=f"result={result} touch={int(touch)} fp={_url_fp(upstream_url)}",
                )
            except Exception:
                logger.debug("hls: swallowed in a best-effort path", exc_info=True)
            # The keeper reads this stamp so a refresh that is failing cannot be
            # retried every 5 s tick forever (see LIVE_REFRESH_FAIL_BACKOFF_SEC).
            if session_id:
                if result.startswith("failed"):
                    _LIVE_REFRESH_FAILED[session_id] = time.monotonic()
                else:
                    _LIVE_REFRESH_FAILED.pop(session_id, None)

    try:
        _PLAYLIST_REFRESH_POOL.submit(_run)
    except Exception:  # pragma: no cover - pool shutdown at interpreter exit
        _refresh_pending_release(pending_key)
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)


def fetch_playlist_joining_inflight(session, upstream_url: str, wait_sec: float = 3.0):
    """READ the cache, else JOIN whoever is already fetching this URL, else fetch.

    The live prewarm (`session._prewarm_live_edge`) fetched the master straight
    through `_http_get_bytes`, around the playlist cache AND around the
    in-flight key, so a click that landed while the prewarm was running made the
    player pay a second cold fetch of the same body. Measured on a real live
    session 2026-11-01: one player `GET /master.m3u8` produced TWO
    `upstream_playlist` lines for the same fingerprint (672 ms then 500 ms, both
    status=200).

    Deliberately NOT `proxy_playlist`: that returns the REWRITTEN body, which on
    a long YouTube DVR is 654 KB of local-URL lines and cost the prewarm
    10 172 ms - slower than the duplicate it removed. This helper returns the
    RAW upstream bytes, which is what the prewarm actually wants (it parses the
    segment list), and it still shares the key so there is only one fetch.
    """
    cached = _playlist_cached(session, upstream_url)
    if cached is not None:
        return cached
    key = _inflight_key(session, upstream_url)
    event, is_leader = _inflight_begin(key)
    if not is_leader:
        event.wait(wait_sec)
        cached = _playlist_cached(session, upstream_url)
        if cached is not None:
            return cached
    try:
        data, _status = _fetch_and_rewrite_playlist_streaming(session, upstream_url)
        return data
    finally:
        if is_leader:
            _inflight_finished(key, event)


# Highest `#EXT-X-MEDIA-SEQUENCE` this process has already HANDED to a player,
# per `(session, upstream url)`. A stale serve must never move it backwards: hls.js
# treats a lower sequence as a discontinuity and re-seeks, which reads to the user
# as a jump backwards in the stream — worse than the 100 ms the stale serve saves.
# Recorded at the one chokepoint every serve arm passes through
# (`_note_live_playlist_serve`, which is given the body that was ACTUALLY served).
_HIGHEST_SERVED_SEQ: Dict[str, int] = {}
_HIGHEST_SERVED_SEQ_LOCK = threading.Lock()


# `playlist._MEDIA_SEQ_RE` is a STR pattern (it runs on decoded text); a serve
# here holds BYTES and re-decoding a body just to read one integer is waste.
_MEDIA_SEQ_BYTES_RE = re.compile(rb"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")


def _media_sequence(body: Optional[bytes]) -> Optional[int]:
    """`#EXT-X-MEDIA-SEQUENCE` of a served body, or None when the tag is absent."""
    if not body:
        return None
    m = _MEDIA_SEQ_BYTES_RE.search(body)
    return int(m.group(1)) if m else None


def _record_served_sequence(session, upstream_url: str, body: Optional[bytes]) -> None:
    """Raise the per-URL sequence floor to whatever this body carried."""
    seq = _media_sequence(body)
    if seq is None:
        return
    key = _inflight_key(session, upstream_url)
    with _HIGHEST_SERVED_SEQ_LOCK:
        if seq > _HIGHEST_SERVED_SEQ.get(key, -1):
            _HIGHEST_SERVED_SEQ[key] = seq
        # Evict ONE oldest entry, never the whole map: a busy session's rotating
        # rung URLs used to clear every other session's floor with it (the same
        # defect the on-serve dedupe had).
        while len(_HIGHEST_SERVED_SEQ) > 4096:
            _HIGHEST_SERVED_SEQ.pop(next(iter(_HIGHEST_SERVED_SEQ)))


def _sequence_would_move_backwards(session, upstream_url: str, body: bytes) -> bool:
    """True when serving `body` would show the player an OLDER sequence than seen."""
    seq = _media_sequence(body)
    if seq is None:
        return False
    with _HIGHEST_SERVED_SEQ_LOCK:
        floor = _HIGHEST_SERVED_SEQ.get(_inflight_key(session, upstream_url))
    return floor is not None and seq < floor


def _live_stale_rung(session, upstream_url: str) -> Optional[bytes]:
    """Serve the last-good live playlist INSTANTLY, refreshing behind it.

    This is the whole of the live-buffering defect, measured on this box
    2026-11-26: hls.js reloads the rung every second and the media TTL is 2 s, so
    every reload that found an expired entry blocked SYNCHRONOUSLY on the CDN.
    Rung reload latencies were bimodal — median 6.9 ms in the first 10 s, then
    `6, 149, 5, 106, 7, 100, 40, 120, 5, 123, 7, 94` ms once the old open-window
    gate closed. The media playlist is answered from the API's own event loop, so
    each of those 100-150 ms reads stalled the player's next segment fetch; with
    a loaded box the same read is 500-7800 ms and the owner sees it as buffering.

    Bounds, all declared here:
      * `LIVE_RUNG_SERVED_STALE_MAX_SEC` (session.py) is the ABSOLUTE ceiling on
        the served body's age. Past it the reader waits for the real fetch again:
        a body older than one full live window names segments the CDN has
        already dropped, so it is a guaranteed miss, not a shortcut.
      * `LIVE_PLAYLIST_REFRESH_MAX_CONCURRENT` bounds the pool, and
        `_refresh_pending_claim` makes at most one refresh per `(session, url)`
        queued at a time, however fast the player reloads.
      * The served body never carries a LOWER `#EXT-X-MEDIA-SEQUENCE` than one
        this process already handed this URL — a backwards jump makes hls.js seek.

    A REAL MASTER IS STILL REFUSED, and for a real reason: its rung URLs are
    signed per response (Twitch usher / googlevideo), so serving a body minted a
    minute ago can hand the player a rung that has already lost its signature.

    BUT A YOUTUBE LIVE ENTRY IS A MEDIA PLAYLIST AT THE MASTER URL. `is_live`
    sessions whose resolved entry serves segments directly (no
    `#EXT-X-STREAM-INF`) were being refused by the `master_url == upstream_url`
    test, so every manifest reload blocked on a cold upstream fetch. Measured
    2026-11-01 on the click path (tmp/probe-live-first-frame.mjs, PROBE_TILE=
    YouTube): `GET master.m3u8` at click+320 finished at click+3 267 — a 2 947 ms
    manifest fetch out of a 5 464 ms first frame, 54 % of the arm. `_playlist_ttl_for`
    already gives that body the 2 s media TTL (it is not a master), so the stale
    window below is exactly the trade the rung path already makes.
    """
    if not getattr(session, "is_live", False):
        return None
    if getattr(session, "master_url", None) == upstream_url:
        text = getattr(session, "master_text", "") or ""
        if not text:
            entry = _playlist_cache(session).get(upstream_url)
            text = entry[0].decode("utf-8", "replace") if entry else ""
        if not text or "#EXT-X-STREAM-INF" in text:
            # Unknown role, or a real master: only a real fetch may answer it.
            return None
    # The bound is the BODY'S AGE, never the click clock. The old gate was
    # `live_open_at + LIVE_OPEN_WINDOW_SEC`, and that is exactly what made the
    # player block: past 10 s every rung reload whose 2 s TTL had lapsed went
    # synchronously to the CDN (`6, 149, 5, 106, 7, 100, …` ms, measured
    # 2026-11-26), and the media playlist is answered from the API's loop, so a
    # slow read stalls the next segment fetch. A session nobody clicked yet
    # (`live_open_at == 0`) is bounded by the same age, so the keeper's work is
    # never ignored either.
    # `_playlist_cached` with the FRESH TTL has already answered everything
    # younger than the role's TTL (the caller's first arm), so this arm only sees
    # bodies at or past it. The ceiling alone was not enough: measured, 13 of 164
    # serves sat past 4 s and every one of them carried a FROZEN
    # `#EXT-X-MEDIA-SEQUENCE`, which is the seek-over-hole the player pays for.
    # The body's own window is the honest bound — `ttl + 1 x TARGETDURATION`
    # (2 + 2 = 4 s for Twitch's normalized 15 x EXTINF:2.0 body), still capped by
    # the absolute ceiling for a body that declares a longer target.
    _stale_entry = _playlist_cache(session).get(upstream_url)
    _stale_limit = LIVE_RUNG_SERVED_STALE_MAX_SEC
    if _stale_entry:
        from services.preview.playlist import _playlist_target_duration

        _target = _playlist_target_duration(
            _stale_entry[0].decode("utf-8", "replace").splitlines()
        )
        if _target > 0.0:
            _stale_limit = min(
                _stale_limit,
                _playlist_ttl_for(session, upstream_url)
                + _target * LIVE_RUNG_STALE_MAX_TARGETS,
            )
    body = _playlist_cached(session, upstream_url, max_age=_stale_limit)
    if body is None:
        return None
    if _sequence_would_move_backwards(session, upstream_url, body):
        # A refresh already landed with a higher sequence and this entry is the
        # older one: serving it would make hls.js seek backwards. Wait for the
        # real fetch instead of paying that.
        return None
    try:
        # Receipt: without this line a stale serve is indistinguishable from a
        # fresh hit in the timing log, and "did the rung hop leave the click
        # path?" could only be answered by inference.
        from services.preview_timing import log_preview_timing

        _entry = _playlist_cache(session).get(upstream_url) or (b"", time.time())
        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="playlist_serve",
            server_ms=0.0,
            session_id=getattr(session, "session_id", "") or "",
            detail=(
                "path=stale_rung "
                f"age_ms={int((time.time() - _entry[1]) * 1000.0)}"
            ),
        )
    except Exception:
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    _refresh_playlist_async(
        getattr(session, "session_id", "") or "", upstream_url
    )
    return body


def _await_fresh_live_playlist(
    session, upstream_url: str, wait_sec: float
) -> Optional[bytes]:
    """Bounded bridge from a stale rung to the refresh it just kicked.

    Returns a playlist younger than the live TTL, or None after at most
    ``wait_sec``. The stale entry itself is never returned (the default
    ``_playlist_cached`` limit is the TTL), so a None here means "the refresh did
    not land in time, answer with the stale body you already had".

    The wait is on the in-flight refresh when one has registered, otherwise on
    10 ms slices — the pool thread that carries the refresh may not have started
    yet when this runs, and a slice loop finds it either way without a barrier.
    """
    deadline = time.monotonic() + max(0.0, wait_sec)
    key = _inflight_key(session, upstream_url)
    while True:
        with _UPSTREAM_INFLIGHT_LOCK:
            event = _UPSTREAM_INFLIGHT.get(key)
        if event is not None:
            event.wait(max(0.0, deadline - time.monotonic()))
        fresh = _playlist_cached(session, upstream_url)
        if fresh is not None:
            return fresh
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return None
        time.sleep(min(0.01, remaining))


# --- keep the live MASTER warm while someone is watching --------------------
#
# The master is the one live playlist still paid for on the click path when its
# cache lapses. `LIVE_MASTER_PLAYLIST_TTL_SEC = 60` means a session watched for
# 30 minutes pays an upstream master fetch (Kick: 531 ms measured 2026-10-27,
# 690-907 ms on other days) roughly every minute, and a click that lands in that
# gap pays it inside a 3 s budget.
#
# Measured 2026-10-27 14:23, the one red arm of the shipped build (live#1
# 3097 ms): master fetch 531 ms, prewarm resolve 531 ms, segment loop 438 ms,
# player rung request a 0 ms `cache_hit`. The master fetch is the part a keeper
# can remove — refresh it BEFORE the TTL lapses, while a human is watching.
#
# This does not weaken the 60 s TTL's reason for existing (rung URLs rotate when
# a stream restarts): the keeper refreshes MORE often than the TTL, so the cached
# rung list is never older than it is today.
LIVE_MASTER_KEEPWARM_AGE_SEC = 40.0
# Only sessions with player activity inside this window are kept warm.
LIVE_KEEPWARM_IDLE_SEC = 90.0
LIVE_KEEPWARM_TICK_SEC = 5.0
# Masters refreshed per tick for live sessions nobody is watching YET (tiles).
# See `_live_keepwarm_pass`: bounded so a Channels page full of live tiles cannot
# turn the 5 s tick into an upstream storm.
LIVE_TILE_MASTER_REFRESH_PER_PASS = 2
# A session nobody has touched for longer than this is ABANDONED (popup closed
# and the reaper has not got to it yet) and must never be warmed: review
# 2026-10-30 measured the pass re-fetching a 120 s-idle session forever.
LIVE_KEEPWARM_TILE_MAX_IDLE_SEC = 600.0
# A COLD master (no cache entry at all) is retried no more often than this. A
# fetch that fails writes nothing, so without a floor the 5 s tick retries a
# dead upstream twelve times a minute per session.
LIVE_KEEPWARM_COLD_RETRY_SEC = 30.0
# session_id -> monotonic stamp of the last COLD attempt (never grows unbounded:
# one entry per live session, dropped when the session is).
_LIVE_COLD_ATTEMPTS: dict = {}
# A REFRESH THAT IS FAILING IS NOT RETRIED EVERY TICK (measured 2026-11-16).
# The watched loop below refreshes any master older than its TTL, and a FAILING
# refresh never updates that cache entry, so the entry's age only grows: four
# abandoned sessions were re-fetched every 5 s tick with `result=failed:*` for
# up to 7.9 hours straight (`age_ms=28310880` at 11:43; the 30-minute log window
# carried 635 `archive_kick SKIP` plus a `playlist_refresh result=failed` line
# per session per tick). A stamp here caps a dead session at one attempt per
# backoff instead of twelve a minute, while a healthy session is untouched: it
# pops the stamp on its next successful refresh.
LIVE_REFRESH_FAIL_BACKOFF_SEC = 120.0
# session_id -> monotonic stamp of the last FAILED refresh. One entry per live
# session, popped on success; a session that never recovers leaves one small
# entry, which is the same order as the session table itself.
_LIVE_REFRESH_FAILED: dict = {}
_LIVE_KEEPER_STARTED = threading.Event()
_LIVE_KEEPER_LOCK = threading.Lock()
# Decided at import, not per call: the tick is a daemon that outlives any one
# test, so "am I under pytest" must not depend on which test is running.
_KEEPER_DISABLED = "pytest" in sys.modules or bool(os.environ.get("VODRIP_NO_LIVE_KEEPER"))


def _url_fp(url: str) -> str:
    """Short, non-reversible fingerprint of a playlist URL.

    Playlists here carry po_tokens and edge tokens, so the URL itself must never
    reach a log; but "is the URL the keeper warmed the SAME one the click asked
    for?" is the whole question, and comparing byte sizes cannot answer it.
    """
    try:
        import hashlib

        return hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:8]
    except Exception:  # pragma: no cover - hashing a str cannot fail
        return "?"


def _note_keepwarm_refresh(session, role: str, age: float, url: str = "") -> None:
    """Receipt for the keeper's own refreshes, so they are attributable.

    Without this line a keeper-driven fetch is indistinguishable from any other
    `upstream_playlist` in the log, and "did the rung get kept warm?" could only
    be answered by inference — the same gap §19.1 closed for playlist serves.
    """
    try:
        from services.preview_timing import log_preview_timing

        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="live_keepwarm",
            server_ms=0.0,
            session_id=getattr(session, "session_id", "") or "",
            detail=f"role={role} age_ms={int(age * 1000.0)} fp={_url_fp(url)}",
        )
    except Exception:
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)


_MASTER_RUNG_ID_RE = re.compile(rb"id=([0-9a-f]{16})")


def _warm_cached_master_rung(session) -> str:
    """Warm the RUNG the cached master points at, for a tile nobody clicked yet.

    §31 refuted a keeper that re-fetched "the rung the last player asked for":
    the live rung URL is re-minted per master response, so the URL it warmed was
    never the URL the next click asked for. The fix is not to abandon rung
    warming — it is to warm the rung of the master that is ACTUALLY CACHED,
    because the click reads that same cached body (master TTL 60 s) and therefore
    asks for exactly these URLs.

    Bounded to ONE rung per call, same budget as the master refresh. Returns a
    fingerprint of the warmed URL ("" when there was nothing to do) so the
    keeper's receipt can attribute it.
    """
    master = getattr(session, "master_url", None)
    if not master:
        return ""
    entry = _playlist_cache(session).get(master)
    if not entry:
        return ""
    rmap = getattr(session, "resource_map", None) or {}
    for m in _MASTER_RUNG_ID_RE.finditer(entry[0]):
        rid = m.group(1).decode("ascii", "replace")
        upstream = rmap.get(rid)
        if not upstream or not upstream.startswith("http"):
            continue
        if upstream == master:
            continue
        existing = _playlist_cache(session).get(upstream)
        ttl = _playlist_ttl_for(session, upstream)
        if existing is not None and (time.time() - existing[1]) < ttl * 0.5:
            continue  # already fresh enough: do not spend an upstream fetch
        _refresh_playlist_async(session.session_id, upstream, touch=False)
        return _url_fp(upstream)
    return ""


def _live_keepwarm_pass() -> None:
    """One keeper pass: refresh stale live masters, watched sessions first.

    Two populations, in this order:

    1. Sessions a player is actively asking from (`live_sessions_for_keepwarm`) —
       the original behaviour, unchanged.
    2. Sessions a TILE can be clicked from (`live_sessions_by_touch`) — added
       2026-10-30 after measuring the FIRST click on an un-clicked live tile pay
       the master upstream fetch inside its 3 s budget:

           GET /api/preview/hls/<sid>/master.m3u8   click+281 -> click+3108

       2 827 ms for a body the keeper serves in ~25 ms on a watched session. The
       tile sessions exist from boot warm; nothing refreshed them because their
       `last_access` was never touched by a player.

    The tile half is capped per pass (`LIVE_TILE_MASTER_REFRESH_PER_PASS`): a
    tick is 5 s and the master TTL is 60 s, so a cap of 2 walks a dozen tiles
    inside the TTL at ≤24 upstream fetches/min instead of one per tile per tick.
    """
    from services.preview.session import _manager  # local: avoid an import cycle

    now = time.time()
    monotonic = time.monotonic()

    def cold_allowed(session) -> bool:
        """Has this session's COLD master been attempted recently?"""
        last = _LIVE_COLD_ATTEMPTS.get(session.session_id, 0.0)
        return monotonic - last >= LIVE_KEEPWARM_COLD_RETRY_SEC

    def warm(session, master, role: str, entry, *, touch: bool) -> None:
        if entry is None:
            _LIVE_COLD_ATTEMPTS[session.session_id] = monotonic
        _note_keepwarm_refresh(
            session, role, 0.0 if entry is None else now - entry[1], master
        )
        _refresh_playlist_async(session.session_id, master, touch=touch)

    live_ids = set()
    watched_sessions = _manager.live_sessions_for_keepwarm(LIVE_KEEPWARM_IDLE_SEC)
    for session in watched_sessions:
        master = getattr(session, "master_url", None)
        if not master:
            continue
        live_ids.add(session.session_id)
        # A refresh that FAILED is not retried on the next 5 s tick: its cache
        # entry never updates, so without this stamp a dead upstream is re-fetched
        # twelve times a minute forever (LIVE_REFRESH_FAIL_BACKOFF_SEC).
        if monotonic - _LIVE_REFRESH_FAILED.get(session.session_id, 0.0) < LIVE_REFRESH_FAIL_BACKOFF_SEC:
            continue
        entry = _playlist_cache(session).get(master)
        # COLD IS COVERED HERE TOO (review 2026-10-30): this loop used to refresh
        # only an entry that already existed, so a session inside its first 90 s —
        # exactly the window a fresh create lives in, when the create's own warm
        # may have failed or been cut — was warmed by NEITHER loop and the first
        # click paid the full upstream fetch.
        if entry is None:
            if cold_allowed(session):
                warm(session, master, "master", entry, touch=True)
            continue
        if now - entry[1] >= LIVE_MASTER_KEEPWARM_AGE_SEC:
            warm(session, master, "master", entry, touch=True)

    budget = LIVE_TILE_MASTER_REFRESH_PER_PASS
    for session in _manager.live_sessions_by_touch():
        if budget <= 0:
            break
        if session.session_id in live_ids:
            continue  # already handled above this pass
        if monotonic - _LIVE_REFRESH_FAILED.get(session.session_id, 0.0) < LIVE_REFRESH_FAIL_BACKOFF_SEC:
            continue  # its last refresh failed; same backoff as the watched loop
        master = getattr(session, "master_url", None)
        if not master:
            continue
        idle = now - float(getattr(session, "last_access", 0.0) or 0.0)
        if idle > LIVE_KEEPWARM_TILE_MAX_IDLE_SEC:
            _LIVE_COLD_ATTEMPTS.pop(session.session_id, None)
            continue  # abandoned: a closed popup the reaper has not reached yet
        entry = _playlist_cache(session).get(master)
        if entry is None:
            if not cold_allowed(session):
                continue
        elif now - entry[1] < LIVE_MASTER_KEEPWARM_AGE_SEC:
            continue
        # `touch=False`: the keeper is not a player. Stamping `last_access` here
        # would move this tile into the watched set and then it would be re-fetched
        # every 40 s forever, uncapped (review 2026-10-30).
        warm(session, master, "tile-master", entry, touch=False)
        budget -= 1
        # ...and the rung that master points at, so the click does not pay the
        # CDN for a ~5 KB body the keeper could have held (measured: the rung
        # fetch was 0.9-2.3 s of the arm's 3 s budget, ttfb 1484 ms).
        rung_fp = _warm_cached_master_rung(session)
        if rung_fp:
            _note_keepwarm_refresh(session, "tile-rung", 0.0, rung_fp)
        # The RUNG is deliberately NOT kept warm here. It was implemented and
        # measured on 2026-10-27 17:2x, and the measurement refuted it: the live
        # rung URL is re-minted for every master response, so a refresh of the
        # URL the last player asked for never matches the URL the next click
        # asks for. Receipts from the real app (`event=playlist_serve path=…
        # fp=<url sha256 prefix>`): a keeper refresh every 5 s produced
        # `role=rung age_ms~4900` lines for the watched session while the click
        # that followed still paid `rung 300 -> 751` and `338 -> 1 081`, and the
        # rung fingerprints differ per click (`0c9fa9c8`, `1ebee517`,
        # `2c426f6d`, `31e2207d`, `435d1299`, `6001b45a`, `973b6c93` …). Warming
        # a URL the next click will not request is load with no budget effect —
        # the same storm §15.2/§23.1 rejected on the client, reached from the
        # server side. See TC-20261027 §31.


def _start_live_keepwarm() -> None:
    """Start the keeper thread once, lazily, on the first live master served.

    Started from `proxy_master` and from the first live `create`, rather than at
    import: a box that never opens a live preview never runs the tick.

    UNDER PYTEST IT DOES NOT START AT ALL (review 2026-10-30). The event is a
    module global that outlives a test, so once any test created a live session
    the 5 s tick kept firing inside the pytest process and could land on another
    test's monkeypatched `_refresh_playlist_async` / `_manager._sessions`. The
    tests call `_live_keepwarm_pass()` directly, which is what they actually mean.
    """
    if _KEEPER_DISABLED:
        return
    with _LIVE_KEEPER_LOCK:
        if _LIVE_KEEPER_STARTED.is_set():
            return

        def _loop() -> None:
            while True:
                time.sleep(LIVE_KEEPWARM_TICK_SEC)
                try:
                    _live_keepwarm_pass()
                except Exception as _swallowed:  # noqa: BLE001 - a keeper must never die
                    logger.debug("live keepwarm pass failed: %s", _swallowed)

        # The event is set only AFTER the thread is really up: setting it first
        # meant a failed start was permanent and silent (review 2026-10-30).
        try:
            threading.Thread(target=_loop, daemon=True, name="live-master-keepwarm").start()
        except Exception as exc:  # noqa: BLE001 - a keeper must never fail a create
            logger.warning("live keepwarm thread could not start: %s", exc)
            return
        _LIVE_KEEPER_STARTED.set()


def _served_playlist_motion(session, upstream_url: str, body: Optional[bytes] = None) -> str:
    """`seq=… segs=…` for the body that was ACTUALLY served, plus the freeze flag.

    Two reasons this takes the served bytes instead of re-reading the cache: the
    entry can be replaced by `_refresh_playlist_async` between the serve decision
    and the log (printing a MEDIA-SEQUENCE the player never received - the exact
    race the line exists to adjudicate), and `session.note_live_edge_motion`
    needs those same bytes to decide that the live edge has stood still, which is
    the observation nothing in this codebase used to make.
    """
    try:
        from services.preview.playlist import _playlist_target_duration
        from services.preview.session import note_live_edge_motion

        if body is None:
            entry = _playlist_cache(session).get(upstream_url)
            if not entry:
                return ""
            body = entry[0]
        # `session.target_duration_sec` was never assigned anywhere in this repo,
        # so the documented `LIVE_EDGE_FROZEN_FACTOR x target` margin silently
        # collapsed to the 12 s floor for every stream (review, 2026-11-05). The
        # header the body itself carries is the only truthful source, and the
        # helper that reads it already exists beside `_dvr_has_stopped`.
        target = _playlist_target_duration(
            body.decode("utf-8", "replace").splitlines()
        )
        return " " + note_live_edge_motion(session, body, target)
    except Exception:  # noqa: BLE001 - timing must never fail a serve
        return ""


def _note_live_playlist_serve(
    session,
    path: str,
    started: float,
    upstream_url: str = "",
    body: Optional[bytes] = None,
) -> None:
    """One line per live playlist request, with the TOTAL time the caller waited.

    `upstream_playlist` measures only the fetch, so a request that spent 1.8 s
    waiting on a join and 0.9 s on the network read exactly like a 0.9 s fetch in
    the log — and the page's own timeline showed 2 748 ms for a rung with no line
    that could account for it (measured 2026-10-27 14:19). This closes that gap
    for lives only; VOD bulk playlists keep their existing events.
    """
    if not getattr(session, "is_live", False):
        return
    # The monotonicity floor is raised from what the PLAYER just received, and
    # every live serve arm comes through here — that is what makes "never hand
    # this URL a lower MEDIA-SEQUENCE" enforceable rather than aspirational.
    if upstream_url:
        _record_served_sequence(session, upstream_url, body)
    try:
        from services.preview_timing import log_preview_timing

        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="playlist_serve",
            server_ms=(time.monotonic() - started) * 1000.0,
            session_id=getattr(session, "session_id", "") or "",
            detail=(
                f"path={path} fp={_url_fp(upstream_url)}"
                + _served_playlist_motion(session, upstream_url, body)
            ),
        )
    except Exception:
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)


_PLAYLIST_BODY_SID_MARKER = b"/api/preview/hls/"
_PLAYLIST_BODY_SID_RE = re.compile(
    rb"/api/preview/hls/([0-9a-f]{8,})(?:/|\?|\"|$)", re.I
)
_PLAYLIST_AUDITS = 0
_PLAYLIST_FOREIGN_AUDITS = 0
_PLAYLIST_AUDIT_LOCK = threading.Lock()


def _audit_playlist_body_sids(served_for: str, body: bytes, upstream_url: str) -> None:
    """Say WHO the playlist body points at, once per serve (§56.1's settling line).

    The open question it exists to answer: a page can receive a playlist whose
    lines carry **another session's** resource ids. `_resource_id` is
    `sha256(upstream)[:16]`, so a foreign id is not random — it means the body was
    built for (or served from) a different session and the URL happens to be
    identical. That is invisible from the outside: some sessions answer 200 for it
    and some 404, and the 404 path was chased through two call sites (§56, `578bdb1`
    and `545de81`) before the *root* was recorded as UNKNOWN.

    So: one line per serve, and the foreign case at INFO because that is the one a
    human greps for. `foreign=-` means the body is entirely self-referential and
    that serve cannot produce the symptom.
    """
    marker = _PLAYLIST_BODY_SID_MARKER
    if not body or marker not in body:
        return
    here = (served_for or "").lower()
    # Fast path (PS22): the common body is entirely self-referential - 3 329 sids of
    # 16 hex chars - and the regex+set+sorted pass measured 1.517 ms per 197 KB serve,
    # on every serve including cache hits. Two bytearray.count scans answer the same
    # question in 0.088 ms. The length guard keeps it exact: `_resource_id` is always
    # 16 chars, so a fixed-length id can only be a prefix of a different id if the two
    # are equal, and the upper-case probe proves the body used the same casing the
    # case-insensitive regex would have folded.
    if len(here) == 16 and body.count(marker + here.encode()) == body.count(marker) and (
        not any(c.isalpha() for c in here) or body.count(marker + here.upper().encode()) == 0
    ):
        sids = [here]
        foreign: list[str] = []
    else:
        sids = sorted(
            {m.group(1).decode("ascii", "replace").lower() for m in _PLAYLIST_BODY_SID_RE.finditer(body)}
        )
        if not sids:
            return
        foreign = [x for x in sids if x != here]
    detail = f"sid={served_for} body_sids={','.join(sids)} foreign={','.join(foreign) or '-'}"
    # A zero is only evidence with a population attached (§57.2): "0 foreign" says
    # nothing unless you know how many serves were audited, and a silent audit and a
    # clean audit look identical from the log. Say both on the FIRST audited serve
    # (so liveness is visible inside one batch, not "eventually") and every 200th.
    global _PLAYLIST_AUDITS, _PLAYLIST_FOREIGN_AUDITS
    with _PLAYLIST_AUDIT_LOCK:
        _PLAYLIST_AUDITS += 1
        if foreign:
            _PLAYLIST_FOREIGN_AUDITS += 1
        population = (_PLAYLIST_AUDITS, _PLAYLIST_FOREIGN_AUDITS)
    if population[0] == 1 or population[0] % 200 == 0:
        try:
            logger.info(
                "preview playlist body audit: %d serves, %d with a foreign sid",
                population[0],
                population[1],
            )
        except Exception:  # noqa: BLE001
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    try:
        if foreign:
            logger.info(
                "preview playlist body foreign sid=%s body_sids=%s url_fp=%s",
                served_for,
                ",".join(sids),
                _url_fp(upstream_url),
            )
        else:
            logger.debug("preview playlist body %s", detail)
    except Exception:  # noqa: BLE001 - an audit line must never fail a serve
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)


# Once-per-(session, url, body-hash) dedupe for the warm-on-serve hook.
# These two names were REFERENCED here for weeks without ever being declared:
# every call raised NameError into the hook's own bare `except`, so the warm
# silently never ran (found 2026-11-27 by `ruff check --select F821` on this
# file). The cap is a count, not a TTL: the oldest key is dropped first.
_WARM_ON_SERVE_SEEN: dict[tuple[str, str, str], float] = {}
_WARM_ON_SERVE_SEEN_MAX = 512

# The live popup pins the highest rung once 8 s is buffered
# (LivePlayerPopup.tsx applyQualityPolicy). Any real ladder height fits here:
# `_pick_preview_variant` returns the highest variant at or below this bound.
_LIVE_PIN_RUNG_PREFER_HEIGHT = 10_000


def _warm_served_live_tail(session, upstream_url: str, served_body: bytes) -> None:
    """Warm what the player is about to ask for, from the body we just served.

    MEASURED 2026-11-11 (owner's Chrome, popup marks): a cold live open spends
    `mount -> manifest` 39-133 ms and then `manifest -> frag` **1 450-2 500 ms**.
    Two things are known the instant a playlist is served: which role it is
    (master or media) and which requests the client will make next. Starting
    them a beat early is free when the URL matches the client's byte for byte,
    which is why this reads the playlist that was just served rather than the
    moving live edge.

    Everything here is OFF the request thread and best effort: the raw read can
    go upstream (`_playlist_raw_bytes`), and a warm must never add latency or
    fail a playlist. Once per (session, upstream URL, served-content hash).

    THE RAW BODY, NOT THE SERVED ONE (review 2026-11-11): every URI in a served
    playlist is rewritten to `/api/preview/hls/<sid>/resource?id=...`, so
    `urljoin` against the CDN origin built `https://<cdn>/api/preview/...` - a
    404 that warmed nothing. The pre-existing tail warm had the same defect,
    which is why its effect was never measurable.
    """
    try:
        if not served_body:
            return
        # The role is decided on the served body: rewriting a playlist never adds
        # or removes `#EXT-X-STREAM-INF` / `#EXTINF`.
        is_master = b"#EXT-X-STREAM-INF" in served_body
        if not is_master and b"#EXTINF" not in served_body:
            return
        key = (
            session.session_id,
            upstream_url,
            hashlib.sha256(served_body).hexdigest()[:12],
        )
        if key in _WARM_ON_SERVE_SEEN:
            return
        _WARM_ON_SERVE_SEEN[key] = time.time()
        if len(_WARM_ON_SERVE_SEEN) > _WARM_ON_SERVE_SEEN_MAX:
            # Drop the OLDEST entry, not the whole map: a busy session's changing
            # live bodies used to clear every other session's dedupe with it.
            oldest = min(_WARM_ON_SERVE_SEEN, key=_WARM_ON_SERVE_SEEN.__getitem__)
            _WARM_ON_SERVE_SEEN.pop(oldest, None)
        want_master = is_master

        def _run() -> None:
            try:
                # READ THE CACHE, NEVER GO UPSTREAM: a served playlist that was a
                # cache hit has no fresh raw body, and fetching one here doubles
                # the upstream traffic of every live reload (measured 2026-11-11:
                # the hover arm went from 88 ms to 5 081 ms while every serve
                # spawned an extra rung fetch).
                raw = _read_raw_playlist(
                    session, upstream_url, _playlist_ttl_for(session, upstream_url)
                )
                if not raw:
                    return
                if want_master:
                    # The player opens on the LOWEST rung (`startLevel: 0`,
                    # hls.js sorts levels ascending - LivePlayerPopup.tsx), so the
                    # highest-bitrate line at the top of the master is not the one
                    # the first frame waits for. prefer_height=0 returns the
                    # smallest variant, which is what the player will fetch.
                    raw_text = raw.decode("utf-8", errors="replace")
                    target = _pick_preview_variant(
                        raw_text, upstream_url, prefer_height=0,
                    )
                    if target:
                        proxy_playlist(session.session_id, target)
                    # THE HANDOVER SEAM (measured 2026-11-27, live#1:buffer):
                    # the popup pins the SOURCE rung a beat after the first
                    # frame, and that rung's playlist was a COLD upstream fetch
                    # (765 ms) even though the lowest rung was warm. Warm it
                    # from the SAME master body before the switch.
                    pin = _pick_preview_variant(
                        raw_text, upstream_url,
                        prefer_height=_LIVE_PIN_RUNG_PREFER_HEIGHT,
                    )
                    if pin and pin != target:
                        proxy_playlist(session.session_id, pin)
                    return
                text = raw.decode("utf-8", errors="replace")
                inits, segments = _live_prewarm_targets(text, upstream_url)
                for url in list(inits[:1]) + list(segments[:2]):
                    try:
                        proxy_segment(session.session_id, url, allow_refresh=False)
                    except Exception:  # noqa: BLE001 - a warm must never raise
                        break
            except Exception:  # noqa: BLE001 - a warm must never raise
                logger.debug("hls: warm-on-serve skipped", exc_info=True)

        threading.Thread(target=_run, name="live-warm-on-serve", daemon=True).start()
    except Exception:  # noqa: BLE001 - never fail the playlist
        logger.debug("hls: warm-on-serve skipped", exc_info=True)


def proxy_playlist(
    session_id: str,
    upstream_url: str,
    position_sec: Optional[float] = None,
) -> Tuple[bytes, str, dict, int]:
    """Serve one playlist. ``position_sec`` moves a long-VOD window (a seek).

    The window is applied HERE, around `_proxy_playlist_inner`, so every arm that
    can produce a body (cache hit, stale rung, prefetch, fresh fetch) is windowed
    by one rule and `_proxy_playlist_inner` keeps the signature its callers and
    their tests already use.
    """
    session = get_session(session_id)
    if session is not None and position_sec is not None:
        long_vod_window.set_window_position(session, position_sec)
    out = _proxy_playlist_inner(session_id, upstream_url)
    if session is not None and getattr(session, "is_live", False):
        _warm_served_live_tail(session, upstream_url, out[0])
        # Temporary live replay (owner order 2026-11-19): the SERVED body is the
        # only place that covers every arm (fresh fetch, cache hit, warm, async
        # refresh), and its `resource?id=` URIs resolve back to the CDN URLs that
        # `proxy_segment`/`open_segment_proxy` record.
        try:
            from services.preview import live_dvr

            live_dvr.remember_segments(session, bytes(out[0]).decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            logger.debug("live_dvr: swallowed in a best-effort path", exc_info=True)
    if session is not None:
        body = _long_vod_window_body(session, upstream_url, out[0])
        if body is not out[0]:
            out = (body, out[1], out[2], out[3])
    try:
        _audit_playlist_body_sids(session_id, out[0], upstream_url)
    except Exception:  # noqa: BLE001
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    return out


def long_vod_window_seek(session_id: str, position_sec: float) -> bool:
    """Move the long-VOD window to *position_sec*; False when not applicable.

    Call site: ``POST /api/preview/session/{id}/seek``. Sliding the window needs
    no new session — the client's next playlist GET (same resource id) comes back
    as the window containing this position, the shape `window_hls` already uses
    for YouTube (session state + playlist reload).
    """
    session = get_session(session_id)
    if not session:
        return False
    # Stored unconditionally: a seek can arrive before the player's playlist GET
    # (the client POSTs /seek then reloads), and the next GET must already land
    # on the new window. Sessions whose playlist is not windowed simply never
    # read it.
    long_vod_window.set_window_position(session, position_sec)
    # True once this session has actually been served a window, so the caller
    # knows a slide happened rather than a no-op on a whole-playlist session.
    return long_vod_window.was_served(session)


def _prefetch_window_head(session, windowed: str) -> None:
    """Fetch the new window's FIRST segment in the background, at serve time.

    The client's very next request after a window move is the segment at the
    target, and it was a cold upstream fetch every time: measured 2026-11-11 on
    the 8 h Twitch VOD `2918670556`, `first segment 246-1027 ms` (369 KB from
    Twitch) while `seek POST 4 ms` and `playlist 32 ms`. The body is served by
    THIS function at the moment the window moves, so the target segment's URL is
    already known here — fetching it now and storing it in the session's own
    fragment cache turns the client's request into `path=cache_hit` (8-19 ms
    measured on a repeat fetch of the same URL).

    Bounded on purpose: one in-flight prefetch per session, only when a seek is
    recent, and every failure is swallowed (a prefetch must never cost a serve).
    """
    import os
    import time as _time

    if os.environ.get("VODRIP_SEEK_PREFETCH", "1") == "0":
        return
    seek_mono = float(getattr(session, "timing_last_seek_mono", 0.0) or 0.0)
    if seek_mono <= 0 or (_time.monotonic() - seek_mono) > 20.0:
        return
    if getattr(session, "_seek_prefetch_busy", False):
        return
    rid = ""
    for line in windowed.splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            marker = "id="
            at = text.find(marker)
            if at >= 0:
                rid = text[at + len(marker):].split("&", 1)[0]
            break
    if not rid:
        return
    resource_map = getattr(session, "resource_map", None)
    if not isinstance(resource_map, dict):
        return
    upstream = resource_map.get(rid)
    if not isinstance(upstream, str) or not upstream.startswith("http"):
        return
    if _read_cache(session, upstream) is not None:
        return
    session._seek_prefetch_busy = True
    target_pos = float(getattr(session, "timing_last_seek_pos", 0.0) or 0.0)

    def _run() -> None:
        try:
            data, _status, _ctype, _headers = _http_get_bytes(session, upstream)
            if not data:
                return
            _write_cache(session, upstream, data)
            # The server half of the seek ledger: the target's bytes are in the
            # cache, so the client's own request costs a local read. This is the
            # line `seek_seg0_ready` was written for and that the Twitch/Kick path
            # never reached (its only caller sat behind the YouTube `dash_window_hls`
            # gate).
            try:
                from services.preview_timing import log_server_seek_seg0

                log_server_seek_seg0(
                    session,
                    since_seek_ms=(_time.monotonic() - seek_mono) * 1000.0,
                    position_sec=target_pos,
                )
            except Exception:  # noqa: BLE001 - timing never fails a serve
                logger.debug("hls: swallowed in a best-effort path", exc_info=True)
        except Exception:  # noqa: BLE001 - a prefetch must never raise
            logger.debug("hls: seek prefetch swallowed", exc_info=True)
        finally:
            session._seek_prefetch_busy = False

    import threading

    threading.Thread(target=_run, name="seek-prefetch", daemon=True).start()


def _long_vod_window_body(session, upstream_url: str, body: bytes) -> bytes:
    """Window a served long-VOD media playlist; the body unchanged otherwise.

    Applied at THIS chokepoint — after the rewrite, whatever path produced it —
    so the cache-hit, stale-rung, prefetch and fresh-fetch arms are all covered
    by one rule, and playlists at or below the threshold keep their bytes.
    """
    if not long_vod_window.windowable(session, upstream_url):
        return body
    position = long_vod_window.window_position(session)
    served = long_vod_window.window_body(body, position)
    if served is None:
        return body
    windowed_bytes, windowed_start, upstream_entries, served_entries = served
    long_vod_window.mark_served(session)
    _prefetch_window_head(session, windowed_bytes.decode("utf-8", "replace"))
    try:
        from services.preview_timing import log_preview_timing

        log_preview_timing(
            platform=getattr(session, "platform", "") or "",
            surface="server",
            event="long_vod_window",
            server_ms=0.0,
            session_id=getattr(session, "session_id", "") or "",
            detail=(
                f"pos={position:.1f} "
                f"window_start={windowed_start:.1f} "
                f"upstream_entries={upstream_entries} "
                f"served_entries={served_entries} "
                f"upstream_bytes={len(body)} served_bytes={len(windowed_bytes)}"
            ),
        )
    except Exception:  # noqa: BLE001 - timing must never fail a serve
        logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    return windowed_bytes


def _proxy_playlist_inner(session_id: str, upstream_url: str) -> Tuple[bytes, str, dict, int]:
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")

    _started = time.monotonic()

    hit = _playlist_cached(session, upstream_url)
    if hit is not None:
        _note_live_playlist_serve(session, "cache_hit", _started, upstream_url, hit)
        return (
            hit,
            "application/vnd.apple.mpegurl",
            {"Cache-Control": "no-cache"},
            200,
        )

    # Stale-but-usable: a live rung playlist a few seconds past its TTL is still
    # the fastest correct answer, and the refresh runs behind this request. But it
    # is a bridge, not an answer — the refresh it kicks normally lands inside
    # LIVE_STALE_HEDGE_SEC and carries a NEWER `#EXT-X-MEDIA-SEQUENCE`. Handing the
    # player the generation it already holds (measured 2026-11-26 15:17:35:
    # `age_ms=5011`, seq 1156, while the CDN was on 1158 and the refresh landed
    # 107 ms later) freezes the edge the reload was asking to advance.
    stale = _live_stale_rung(session, upstream_url)
    if stale is not None:
        fresh = _await_fresh_live_playlist(session, upstream_url, LIVE_STALE_HEDGE_SEC)
        if fresh is not None:
            _note_live_playlist_serve(session, "join_hit", _started, upstream_url, fresh)
            return (
                fresh,
                "application/vnd.apple.mpegurl",
                {"Cache-Control": "no-cache"},
                200,
            )
        _note_live_playlist_serve(session, "stale_rung", _started, upstream_url, stale)
        return (
            stale,
            "application/vnd.apple.mpegurl",
            {"Cache-Control": "no-cache"},
            200,
        )

    # Someone is already fetching this exact URL: wait for them instead of
    # paying for the same cold upstream fetch twice.
    key = _inflight_key(session, upstream_url)
    event, is_leader = _inflight_begin(key)
    if not is_leader:
        event.wait(
            LIVE_UPSTREAM_JOIN_WAIT_SEC
            if getattr(session, "is_live", False)
            else _UPSTREAM_JOIN_TIMEOUT_SEC
        )
        hit = _playlist_cached(session, upstream_url)
        if hit is not None:
            _note_live_playlist_serve(session, "join_hit", _started, upstream_url, hit)
            return (
                hit,
                "application/vnd.apple.mpegurl",
                {"Cache-Control": "no-cache"},
                200,
            )
        # The leader failed or was too slow: fall through and fetch our own.
        event, is_leader = _inflight_begin(key)
        if not is_leader:
            return _proxy_playlist_fetch(session, upstream_url)

    try:
        out = _proxy_playlist_fetch(session, upstream_url)
        _note_live_playlist_serve(session, "fetched", _started, upstream_url, out[0])
        return out
    except UpstreamTtfbTimeout as exc:
        # The upstream stalled before sending any headers. A live rung a few
        # seconds old is still playable (the CDN keeps 5-8 target durations), and
        # a concurrent `_refresh_playlist_async` may also have filled the cache
        # while this request waited — try both before failing.
        hit = _playlist_cached(session, upstream_url)
        if hit is not None:
            _note_live_playlist_serve(session, "cache_hit_after_ttfb", _started, upstream_url, hit)
            return (
                hit,
                "application/vnd.apple.mpegurl",
                {"Cache-Control": "no-cache"},
                200,
            )
        stale = _live_stale_rung(session, upstream_url)
        if stale is not None:
            _note_live_playlist_serve(session, "stale_rung_after_ttfb", _started, upstream_url, stale)
            return (
                stale,
                "application/vnd.apple.mpegurl",
                {"Cache-Control": "no-cache"},
                200,
            )
        # Nothing usable to serve: tell the player to retry promptly instead of
        # leaving it on a request that will time out at its own 10 s budget.
        try:
            from services.preview_timing import log_preview_timing

            log_preview_timing(
                platform=getattr(session, "platform", "") or "",
                surface="server",
                event="playlist_ttfb_timeout",
                server_ms=(time.monotonic() - _started) * 1000.0,
                session_id=getattr(session, "session_id", "") or "",
                detail=f"fp={_url_fp(upstream_url)} no_stale_rung",
            )
        except Exception:
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)
        raise RuntimeError(
            f"Upstream playlist stalled: {exc}"
        ) from exc
    finally:
        _inflight_finished(key, event)


def _proxy_playlist_fetch(session, upstream_url: str) -> Tuple[bytes, str, dict, int]:
    """The actual upstream fetch + cache write for one playlist URL."""
    now = time.time()
    cache = _playlist_cache(session)

    # Twitch/Kick VOD head: the warm already paid for the master and the open
    # rung's media playlist (measured 250-437 ms upstream on this box). Serve
    # the per-session rewrite from disk. The head's own gate
    # (`vod_head._playlist_servable`) decides freshness for both the complete
    # and the open DVR-shaped body - Twitch serves a COMPLETED VOD without
    # `#EXT-X-ENDLIST` - and anything it refuses still goes upstream below.
    from services.preview.vod_head import lookup_playlist

    head_pl = lookup_playlist(session, upstream_url)
    if head_pl is not None:
        _cache_playlist(session, upstream_url, head_pl, now)
        return (
            head_pl,
            "application/vnd.apple.mpegurl",
            {"Cache-Control": "no-cache"},
            200,
        )

    # Instant-preview prefetch: media playlists of COMPLETED VODs are stored
    # verbatim (a multi-hour VOD playlist is 0.5-2MB — the dominant first-play
    # cost once the segments are cached); serve the per-session rewrite, no
    # upstream fetch. Growing/incomplete VODs are never stored, so a hit is
    # immutable and safe. (services/prefetch_cache.py)
    from services.prefetch_cache import lookup_prefetched_playlist

    prefetched_pl = lookup_prefetched_playlist(session, upstream_url)
    if prefetched_pl is not None:
        _log_prefetch_hit(session, "playlist")
        _cache_playlist(session, upstream_url, prefetched_pl, now)
        return (
            prefetched_pl,
            "application/vnd.apple.mpegurl",
            {"Cache-Control": "no-cache"},
            200,
        )

    if _is_playlist_url(upstream_url):
        data, status = _fetch_and_rewrite_playlist_streaming(session, upstream_url)
        if not data.lstrip().startswith(b"#EXTM3U"):
            raise RuntimeError("Upstream playlist body is not HLS m3u8")
        # Stamp with the clock AFTER the fetch, not before it. A live master
        # fetch on this box takes 0.5-3.9 s, and the TTL it must survive is
        # 2 s (PLAYLIST_REWRITE_TTL_SEC): stamped from the pre-fetch clock the
        # entry was born already expired, so the background prewarm could never
        # be reused by the player's own request and both paid a cold fetch.
        # Measured 2026-10-26: cache age immediately after a 559 ms fetch was
        # 559 ms — the whole fetch duration — against a 2 s TTL.
        _cache_playlist(session, upstream_url, data, time.time())
        return (
            data,
            "application/vnd.apple.mpegurl",
            {"Cache-Control": "no-cache"},
            status,
        )

    # A master URL that is not a playlist is a MEDIA file. Fetching it here
    # buffers the whole thing into RSS and then hands it to FastAPI as
    # Response(content=...) - it is held twice. Measured 2026-10-20: a GET
    # /master.m3u8 answered with a 92MB MP4. Media has its own route
    # (/stream.mp4) which is Range-capable and streams; buffering it on the
    # manifest route is a defect, not a fallback.
    if _MEDIA_FILE_RE.search(upstream_url):
        raise ValueError(
            "Preview master is a media file, not a playlist - use /stream.mp4"
        )
    data, _, _, status = _http_get_bytes(session, upstream_url)
    if not data:
        raise RuntimeError("Upstream playlist is empty")
    if len(data) > _MAX_PLAYLIST_CACHE_BYTES:
        raise RuntimeError(
            f"Upstream master is {len(data)} bytes - not an HLS playlist"
        )
    ctype = _guess_content_type(upstream_url)
    return data, ctype, {"Cache-Control": "no-cache"}, status


def proxy_segment(
    session_id: str,
    upstream_url: str,
    range_header: Optional[str] = None,
    join_wait: Optional[float] = None,
    *,
    allow_refresh: bool = True,
) -> Tuple[bytes, str, dict, int]:
    """Fetch a segment/key/init file (buffered — typical HLS segments are a few MB).

    ``join_wait`` is how long a caller that lost the single-flight race waits for
    the leader. The player passes a short one (a stuck leader must not become the
    first frame); a background warm leaves it at the patient default.

    ``allow_refresh=False`` keeps a BACKGROUND warm from re-resolving the whole
    session on an expired URL (see ``_http_get_bytes``).
    """
    session = get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")

    import time as _time

    _seg_t0 = _time.monotonic()

    def _note_seg(path: str, extra: str = "") -> None:
        """STAGE TIMING: which path served this segment, and how long it took.

        This is the segment half of the two-axis split. It also labels the four
        cache buckets with a `path=` value, so a rep can be stated rather than
        guessed: prefetch_hit / cache_hit / upstream.
        """
        try:
            from services.preview_timing import log_preview_timing

            log_preview_timing(
                platform=getattr(session, "platform", "") or "",
                surface="server",
                event="segment_serve",
                server_ms=(_time.monotonic() - _seg_t0) * 1000.0,
                session_id=session_id or "",
                detail=f"path={path} {extra}".strip(),
            )
        except Exception:
            # Timing must never fail a request that already succeeded.
            logger.debug("hls: swallowed in a best-effort path", exc_info=True)
    # Twitch/Kick VOD head: the warm stored the init + leading segments of the
    # open rung on disk, mapped by exact upstream URL. Those URLs are the HEAD of
    # the playlist this player was served, so they are the first bytes the click
    # asks for — measured 2026-11-08: 50 requests whose URL was byte-identical to
    # a warmed segment still read `path=upstream` here, because this function
    # (the route the browser actually uses, `/api/preview/hls/<sid>/resource`)
    # had no head lookup while `proxy.open_segment_proxy` did.
    # A head is a PREFIX of the stream: a range past the cached block is not
    # servable from it, so it falls through instead of truncating.
    from services.preview.vod_head import lookup_segment

    head_bytes = lookup_segment(session, upstream_url)
    if head_bytes is not None and _range_satisfiable(head_bytes, range_header):
        body, hdrs, status = _bytes_response_for_range(head_bytes, range_header)
        _note_seg(
            "vod_head",
            f"bytes={len(body)} fp={_segment_url_fp(upstream_url)}",
        )
        return body, _guess_content_type(upstream_url), hdrs, status

    # Instant-preview prefetch: the first ~8s segments of the 5 newest VODs
    # per (channel, platform) are served from the cross-session prefix cache
    # (raw bytes, byte-identical to upstream — see services/prefetch_cache.py).
    # Everything past the prefix falls through to the normal path below.
    from services.prefetch_cache import lookup_prefetched_segment

    prefetched = lookup_prefetched_segment(session, upstream_url)
    if prefetched is not None:
        _log_prefetch_hit(session, "segment")
        body, hdrs, status = _bytes_response_for_range(prefetched, range_header)
        _note_seg("prefetch_hit", f"bytes={len(body)}")
        return body, _guess_content_type(upstream_url), hdrs, status

    cached = _read_cache(session, upstream_url)
    if cached is not None:
        body, hdrs, status = _bytes_response_for_range(cached, range_header)
        _note_seg("cache_hit", f"bytes={len(body)}")
        return body, _guess_content_type(upstream_url), hdrs, status

    # The prewarm thread and the player regularly ask for the SAME fragment at
    # the same moment (the prewarm warms the tail the player is about to open).
    # Let the second caller wait for the first and read its cache write instead
    # of racing it for the same 1 MB+ over the same CPU clamp.
    key = _inflight_key(session, upstream_url)
    event, is_leader = _inflight_begin(key)
    if not is_leader:
        # Same bound as a live playlist, one size larger: a prewarmed fragment is
        # there in well under a second, so past 1.5 s the leader is stuck and this
        # caller fetches its own copy instead of becoming the player's stall.
        event.wait(
            join_wait
            if join_wait is not None
            else (
                SEGMENT_JOIN_WAIT_BACKGROUND_SEC
                if getattr(session, "is_live", False)
                else _UPSTREAM_JOIN_TIMEOUT_SEC
            )
        )
        cached = _read_cache(session, upstream_url)
        if cached is not None:
            body, hdrs, status = _bytes_response_for_range(cached, range_header)
            return body, _guess_content_type(upstream_url), hdrs, status
        # Leader failed or was too slow: fetch our own, outside the key.
        event, is_leader = _inflight_begin(key)
        if not is_leader:
            event = None

    try:
        _seg_timing: dict = {}
        data, ctype, headers, status = _http_get_bytes(
            session, upstream_url, range_header=range_header, timing=_seg_timing,
            allow_refresh=allow_refresh,
        )
        if len(data) > MAX_SEGMENT_BYTES:
            raise RuntimeError("Preview segment exceeds size limit")

        if range_header is None and data and not _is_playlist_url(upstream_url):
            _write_cache(session, upstream_url, data)
            headers["Cache-Control"] = "public, max-age=3600"
            # Temporary live replay (owner order 2026-11-19): the fragment we just
            # handed the player is also the fragment he watched, so it is the one
            # worth replaying. Recording is best-effort and never a serve gate.
            if getattr(session, "is_live", False):
                try:
                    from services.preview import live_dvr

                    live_dvr.record(session, upstream_url, data)
                except Exception:  # noqa: BLE001
                    logger.debug("live_dvr: swallowed in a best-effort path", exc_info=True)

        _note_seg(
            "upstream",
            # `fp` is the segment's identity, so a "the warm stored 5/5 and the
            # click still paid the CDN" claim can be checked against the warm's
            # own `sync_fp=` line instead of argued from timings.
            "fp=%s bytes=%d status=%s ttfb_ms=%.0f body_ms=%.0f"
            % (
                _segment_url_fp(upstream_url),
                len(data),
                status,
                _seg_timing.get("ttfb_ms", 0.0),
                _seg_timing.get("body_ms", 0.0),
            ),
        )
        return data, ctype, headers, status
    except UpstreamTtfbTimeout as exc:
        # Same contract as the playlist path: a stall with no bytes is a
        # retry-me condition, not a broken segment. hls.js retries a 5xx
        # fragment promptly; before this, the caller waited out the full body
        # deadline (measured 5.8-6.5 s per stalled segment).
        _note_seg("upstream_ttfb_timeout")
        try:
            from services.preview_timing import log_preview_timing

            log_preview_timing(
                platform=getattr(session, "platform", "") or "",
                surface="server",
                event="segment_fail",
                server_ms=0.0,
                session_id=session_id or "",
                detail=f"upstream_ttfb_timeout key={str(key)[:24]}",
            )
        except Exception as _swallowed:
            logger.debug("timing ledger write skipped: %s", _swallowed)  # the timing ledger never blocks a serve path
        raise RuntimeError(f"Upstream segment stalled: {exc}") from exc
    finally:
        if event is not None:
            _inflight_finished(key, event)


if __name__ == "__main__":
    import sys as _sys
    import unittest.mock as _um

    # services.preview/__init__.py pre-imports hls, so when runpy re-executes
    # this file as __main__ the bare names here belong to a *separate* module
    # dict from the one in sys.modules. Route through sys.modules so the
    # patch (which targets the sys.modules path) hits the function we call.
    with _um.patch(
        "services.preview.hls._twitch_refresh_and_remap",
        return_value="https://new.example/seg.ts",
    ) as _m:
        out = _sys.modules["services.preview.hls"].__dict__[
            "_twitch_refresh_and_remap"
        ](
            _um.MagicMock(
                session_id="s1",
                platform="Twitch",
                vod_url="https://twitch.tv/videos/1",
                prefer_height=720,
                # A bare MagicMock answers EVERY attribute with a truthy Mock,
                # `is_live` included — that would route this VOD arm through
                # the live re-sign, so the flag is pinned here.
                is_live=False,
            ),
            "https://old.example/seg.ts",
        )
    print("cobalt-transplant: ok")

