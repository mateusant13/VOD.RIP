"""HTTP proxy / serving layer for the preview subsystem.

Everything that answers "given a resource id or a URL, fetch it upstream and
stream the bytes back with the right headers" lives here: the upstream opener
and its retry/clamp logic, the local-file and in-memory responses, the playlist
fetch + rewrite-and-stream path, the progressive/segment/window-HLS/replay
entry points, and the resource-id resolver the router calls before them.

The session layer stays in `services.preview.session` — the `PreviewSession`
lifecycle, platform resolution, the mux jobs and the window-HLS orchestration
that these paths only *start*. So the dependency is one-way: this module NEVER
imports `session.py` at runtime (`PreviewSession` is a TYPE_CHECKING import).
What the serving paths need from the session layer — the session lookup, the
host allowlist, the byte cache, the mux kickoffs — arrives as the frozen
`ProxyDeps` bundle that `session._proxy_deps()` builds at CALL time, so a seam
monkeypatched in that module still takes effect (`session._open_upstream_stream`,
`session.get_session`, ...).

Extracted verbatim from `services/preview/session.py` (report.md #7).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple
from urllib.parse import urlparse

from services.http_fingerprint import BROWSER_USER_AGENT
from services.preview._state import _validate_proxy_url
from services.preview.long_vod_window import set_window_position as _set_window_position
from services.preview.playlist import (
    _ORIGIN_RE,
    _install_playlist_body,
    _normalize_live_target_duration,
    _playlist_motion,
    _playlist_total_duration,
    _rewrite_playlist,
    _rewrite_playlist_line,
    _trim_live_dvr_playlist,
)
from services.preview.window_hls import (
    USE_FMP4,
    WINDOW_HLS_HD_PLAYLIST_RESOURCE,
    WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX,
    WINDOW_HLS_INIT_RESOURCE,
    WINDOW_HLS_MARKER,
    WINDOW_HLS_PLAYLIST_RESOURCE,
    WINDOW_HLS_SEGMENT_RESOURCE_PREFIX,
    _build_youtube_window_hls_media_playlist,
    _register_and_build,
    _register_youtube_window_hls_hd_resources,
    _register_youtube_window_hls_resources,
    _window_hls_dir,
    _window_hls_hd_dir,
    _window_hls_hd_ready,
    _window_hls_segment_path,
)
from services.ytdlp_service import MIN_VALID_OUTPUT_BYTES

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProxyDeps:
    """The session-layer callables these serving paths borrow.

    Every one of them lives in `session.py`, which imports this module: reaching
    them any other way would be an import cycle. `session._proxy_deps()` builds
    the bundle at call time, so patching one of those names in
    `services.preview.session` still changes what the proxy does.
    """

    # session lookup: session id -> PreviewSession, None when expired
    get_session: Callable[[str], Optional["PreviewSession"]]
    # live-DVR archive probe (GQL/Kick), kept off the playback critical path
    ensure_live_archive: Callable[["PreviewSession"], bool]
    # re-register the synthetic master's resource ids after a re-resolve
    rebuild_synthetic_resource_map: Callable[["PreviewSession"], None]
    current_variant: Callable[["PreviewSession", str], Optional[str]]
    is_synthetic_resource_id: Callable[[str], bool]
    # host allowlist: the session's own hosts, never a global list
    host_allowed: Callable[[str, "PreviewSession"], bool]
    hosts_for_url: Callable[[str], set]
    # YouTube URL-expiry recovery (re-resolve + remap), Twitch master re-probe
    youtube_refresh_and_remap: Callable[["PreviewSession", str], Optional[str]]
    # per-session segment byte cache
    read_cache: Callable[["PreviewSession", str], Optional[bytes]]
    write_cache: Callable[..., object]
    # progressive-head splice (ftyp+moov served from the prog_head cache)
    prog_head_splice: Callable[..., Optional[tuple]]
    # mux orchestration these paths only start or observe
    active_height: Callable[["PreviewSession"], int]
    entry_needs_mux: Callable[["PreviewSession"], bool]
    mux_file_if_ready: Callable[["PreviewSession"], Optional[Path]]
    ensure_preview_mux: Callable[..., Path]
    best_muxed_variant_url: Callable[["PreviewSession"], Optional[str]]
    recover_progressive_session: Callable[["PreviewSession"], bool]
    refresh_youtube_preview_urls: Callable[..., None]
    schedule_window_hls_mux: Callable[[str], None]
    schedule_window_hls_hd_mux: Callable[[str], None]
    # the upstream opener, indirected so `session._open_upstream_stream` stays
    # the patchable seam for every fetch that starts here
    open_upstream: Callable[..., object]


# --- constants that came with the serving paths -----------------------------
# 32 MiB: long YouTube VOD media playlists are MBs of text; this cap turns a
# runaway upstream body into an honest RuntimeError instead of resident memory.
_MAX_REWRITTEN_PLAYLIST_BYTES = 32 * 1024 * 1024
# REPLAY (DVR): the live popup plays the channel's in-progress VOD via an
# ENDLIST snapshot of the archive media playlist — the same resource pattern as
# window-playlist (a marker URL in resource_map + a dedicated open_*_proxy).
REPLAY_PLAYLIST_RESOURCE = "replay-playlist"  # archive snapshot media playlist
# How long a waiter rides a concurrent archive fetch before fetching itself.
#
# A seek asks for the rail warm AND the seek itself within one gesture, and the
# upstream fetch cost 994 ms of a 3 429 ms seek (measured 2026-11-15). The
# coalescing below publishes ONE leader's body to the callers already waiting;
# it is not a cache, so a later sequential request still re-fetches and still
# picks up segments appended upstream (that is a pinned contract of
# `test_replay_snapshot_endpoint`).
_REPLAY_SNAPSHOT_JOIN_SEC = 10.0
MAX_SEGMENT_BYTES = 100 * 1024 * 1024
_UPSTREAM_CHUNK_BYTES = 64 * 1024
_UPSTREAM_CONNECT_TIMEOUT_SEC = 15
_DEFAULT_UA = BROWSER_USER_AGENT
_AUTH_ERROR_CODES = frozenset({403, 404, 410})

# A googlevideo playback URL is SINGLE-USE. Measured 2026-11-08 in one process, two
# seconds apart, on the same unexpired URL (expire +18 547 s): the first playback
# fetch answered 200 with an `ftyp` box in 2.13 s, the second answered HTTP 403 in
# 1.93 s. The preview resolve cache hands the same URL to successive sessions, so a
# warmed row produced a session whose URL had already been spent — and the owner's
# click then 403'd into the player's retry loop, which is the "loading forever" he
# reported while every fresh-session probe stayed green.
# So: remember the playback URLs this process has already handed upstream, and
# refresh BEFORE spending a spent one.
_SPENT_ENTRY_LIMIT = 512
_SPENT_ENTRY_URLS: "OrderedDict[str, float]" = OrderedDict()


def _mark_entry_spent(url: str) -> None:
    if not url:
        return
    try:
        _SPENT_ENTRY_URLS[url] = time.monotonic()
        _SPENT_ENTRY_URLS.move_to_end(url)
        while len(_SPENT_ENTRY_URLS) > _SPENT_ENTRY_LIMIT:
            _SPENT_ENTRY_URLS.popitem(last=False)
    except Exception:  # noqa: BLE001 - bookkeeping must never break playback
        logger.debug("proxy: spent-entry bookkeeping failed", exc_info=True)


def _entry_is_spent(url: str) -> bool:
    if not url:
        return False
    try:
        return url in _SPENT_ENTRY_URLS
    except TypeError:
        return False


def _open_local_mux_if_ready(
    deps: "ProxyDeps", session: "PreviewSession", range_header: Optional[str]
) -> Optional[tuple]:
    """Serve the muxed file already on disk, or None.

    A refresh is a NETWORK operation and can fail for reasons that say nothing
    about the media this session already holds (upstream resolve down, a row
    that went private since the resolve, a bot wall on the extract). The file on
    disk was proven playable when it was written, so it is the answer that keeps
    a PREVIEW PLAYING through that failure. Measured 2026-11-22: `stream.mp4`
    answered
    `500 {"detail":"YouTube preview unavailable for this video: lanes=ytdlp:... "
    "Esse conteúdo não está disponível."}`
    on a session whose mux was `mux_ready=true` — a working preview turned into a
    dead one by a refresh that had no business being fatal.
    """
    try:
        ready = deps.mux_file_if_ready(session)
    except Exception:  # noqa: BLE001 - a lookup must never be the failure
        logger.debug("proxy: mux readiness lookup failed", exc_info=True)
        return None
    if not ready:
        return None
    return _open_local_file_proxy(ready, range_header)


KNOWN_STALE_HTTP = frozenset({404, 410})


class UpstreamPreviewUnavailable(RuntimeError):
    """Upstream responded with a permanent 404/410 — proxy as 503 Retry-After."""


class StalePreviewUrls(RuntimeError):
    """YouTube googlevideo URLs expired — client must reload the preview manifest."""


class PreviewMuxPending(RuntimeError):
    """YouTube DASH mux in progress — poll /status then retry stream.mp4."""


class PreviewMasterUnavailable(RuntimeError):
    """The session exists but cannot serve a master right now — retryable.

    The master route rebuilds the missing playback state before raising this;
    it only escapes when the rebuild itself failed (upstream resolve down).
    A 404 here would tell the player the SESSION is gone, which is false and
    makes the client destroy a session it could have kept.
    """


class PreviewProgressiveReady(RuntimeError):
    """A local MP4 is playable NOW and no HLS master can be served yet.

    MEASURED 2026-11-08 (`verify-warm-instant.mjs --phase`, warm YouTube rows):
    `master.m3u8` answered **404 in 5-6 ms, ten to eleven times** over 527-577 ms
    before the player fell back to `stream.mp4`, and the first frame landed at
    1 250-1 331 ms against a 400 ms budget. The warm clip was on disk the whole
    time (`ready=true seconds=6`). A 404 tells hls.js "retry this route"; 409
    tells OUR OWN player "this session is progressive — use stream.mp4", which
    both players already handle with exactly one flip
    (`App.tsx:3003-3027`, `ChannelExplorePopup.tsx:1677-1700`).
    """


# Twitch usher master URL shape — same pattern the live-rotation endpoint
# matches (routers/preview.py) to pull the channel login out of a master URL.
_TWITCH_USHER_CHANNEL_RE = re.compile(r"/api/channel/hls/([A-Za-z0-9_]+)\.m3u8")


_UPSTREAM_CFFI_SESSION = None
_UPSTREAM_CFFI_LOCK = threading.Lock()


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


def _segment_url_fp(url: str) -> str:
    """8-hex fingerprint of a SEGMENT url (identity only, never logged as a URL).

    The warm's own targets and the player's requested fragment must be compared
    by identity to answer "did the warm hold the fragment the click paid for?".
    A playlist fingerprint is too coarse (it names the host and the tail), so the
    segment path gets its own: the whole URL, which is what the cache keys on.
    """
    return hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:8]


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
    _reopened: bool = False,
    deps: "ProxyDeps",
):
    """Open a streaming HTTP GET to *url*; caller must close the response."""
    host = urlparse(url).hostname or ""
    if not deps.host_allowed(host, session):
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
        # ONLY A REFUSAL MEANS THE URL IS SPENT. The mark used to be
        # unconditional, so every SUCCESSFUL open poisoned the URL: the browser's
        # next range request took the `_entry_is_spent` branch and paid a full
        # `force_fresh=True` re-resolve. Measured 2026-11-22: `preview entry URL
        # was spent - refreshed before playback` on every second `stream.mp4`
        # request, 1.4-2.4 s each, and a player that had already been served
        # bytes got `500 upstream HTTP 403` from the re-resolved URL — the
        # googlevideo CDN answers the SAME freshly signed URL 403 once and then
        # 206 for the rest of the burst (11 of 12 attempts in a measured run).
        _mark_entry_spent(url)
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if not _retried and session.platform == "YouTube" and not _reopened:
            # THE CDN REFUSES A SIGNED URL ONCE AND SERVES IT AFTER. Measured
            # 2026-11-22 on one freshly signed progressive URL: attempt 1 ->
            # `403`, attempts 2-12 -> `206` (11 of 12). A re-resolve costs a
            # `force_fresh=True` extract (~1.1 s) and returns a DIFFERENT
            # signature that fails the same way on its own first attempt, so the
            # player paid the resolve and still got a 403. One same-URL reopen is
            # 100-800 ms and is what the CDN actually wants.
            logger.info(
                "preview upstream 403 - reopening the same URL once session=%s",
                session.session_id[:8],
            )
            return _open_upstream_stream(
                session,
                url,
                range_header,
                _reopened=True,
                deps=deps,
            )
        if not _retried and session.platform == "YouTube":
            new_url = deps.youtube_refresh_and_remap(session, url)
            # THE REMAP CAN RETURN NOTHING and that was the hole: the refresh
            # re-resolves the session in place, but `_remap_youtube_url_after_refresh`
            # only answers when the FAILED url is one of the new variant entries.
            # A progressive session has one entry, so a fresh resolve with a new
            # itag/signature shape left `new_url` None, the 403 was raised, and the
            # player retried the same dead session forever - the owner's "YouTube
            # is the only one that loads forever, Kick and Twitch work" (2026-11-08).
            # Fall back to the session's refreshed entry when it is a different URL.
            if not new_url:
                refreshed = getattr(session, "entry_url", "") or ""
                if refreshed and refreshed != url and not _entry_is_spent(refreshed):
                    new_url = refreshed
            if new_url:
                return _open_upstream_stream(
                    session,
                    new_url,
                    range_header,
                    _retried=True,
                    deps=deps,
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
                    session.allowed_hosts.update(deps.hosts_for_url(probed["url"]))
                    session.twitch_player_type = probed["player_type"]
                    return _open_upstream_stream(
                        session,
                        probed["url"],
                        range_header,
                        _retried=True,
                        deps=deps,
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
                probe = _open_upstream_stream(
                    session, url, "bytes=0-0", _retried=True, deps=deps
                )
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
            return _open_upstream_stream(
                session, url, clamped, _retried=True, deps=deps
            )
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
    *,
    deps: "ProxyDeps",
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Return (chunk_generator, content_type, response_headers, status, cleanup)."""
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if session.kind != "progressive":
        # A WARM YOUTUBE ROW IS PLAYABLE BEFORE ITS RESOLVE LANDS. The create
        # registers the session immediately and resolves on its own pool, so for
        # the first second this session has no entry URL, no master, and
        # kind="hls" — `/master.m3u8` answered 503 "no upstream master yet",
        # hls.js retried 1 004 ms later, and only then did the kind flip to
        # progressive. The head (ftyp+moov+opening media) was on disk the whole
        # time. Measured 2026-11-09 (`verify-warm-instant.mjs --phase`): youtube
        # row1 `master 1371ms[s=503] x2` → frame 4 086 ms; row2 → frame
        # 8 398 ms, while the head itself served in 25-33 ms.
        #
        # Serve it when it is the only thing that exists: the player decodes at
        # once, and as soon as the resolve lands the normal progressive path
        # (with the live upstream spliced past the head) takes the next request.
        #
        # A PLAYLIST ENTRY IS THE SAME CASE (measured 2026-11-09, youtube row1
        # wqjecNJPAnU): the warm snapshot's `entry_url` is a media playlist, so
        # `master.m3u8` cannot serve it and this route is the fallback — it used
        # to refuse because `entry_url` was merely non-empty. The cached head is
        # the local MP4 prefix either way; `prog_head` now stops the response at
        # the head instead of appending playlist text.
        entry = (getattr(session, "entry_url", "") or "").lower()
        if session.platform == "YouTube" and (not entry or ".m3u8" in entry):
            spliced = deps.prog_head_splice(session, range_header)
            if spliced is not None:
                return spliced
        raise ValueError("Preview session is not progressive")
    # Warmed head cache: serve ftyp+moov+opening media from disk (moov on
    # multi-hour VODs is 8+ MB — the dominant canplay cost after a warm).
    if session.platform == "YouTube":
        spliced = deps.prog_head_splice(session, range_header)
        if spliced is not None:
            return spliced
    elif session.platform in ("Twitch", "Kick"):
        # Same contract for the progressive Twitch/Kick sources (clips): the
        # head is served from disk and the live upstream is spliced in on the
        # first byte past it.
        from services.preview.vod_head import try_vod_head_proxy

        spliced = try_vod_head_proxy(session, range_header, deps.open_upstream)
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
    if deps.entry_needs_mux(session):
        from services.youtube_diag import log as yt_log

        ready = deps.mux_file_if_ready(session)
        if ready:
            return _open_local_file_proxy(ready, range_header)
        if session.mux_status == "pending":
            # A 503 with no reason in the log cost an hour on 2026-10-31: the
            # client retried into a status nobody was clearing. Name the state.
            logger.info(
                "preview stream 503: mux pending session=%s h=%s map=%s audio=%s",
                session_id[:8],
                deps.active_height(session),
                session.variant_muxed,
                bool(session.preview_audio_url),
            )
            raise PreviewMuxPending("YouTube preview mux in progress")
        try:
            mux_path = deps.ensure_preview_mux(session, fast=True)
            yt_log.info(
                "preview muxed dash session=%s height=%s bytes=%d",
                session_id[:8],
                deps.active_height(session),
                mux_path.stat().st_size,
            )
            return _open_local_file_proxy(mux_path, range_header)
        except Exception as exc:
            fallback = deps.best_muxed_variant_url(session)
            if fallback:
                yt_log.warning(
                    "preview dash mux failed session=%s (%s) — falling back to muxed tier",
                    session_id[:8],
                    exc,
                )
                session.entry_url = fallback
                session.allowed_hosts.update(deps.hosts_for_url(fallback))
            elif deps.recover_progressive_session(session):
                if session.kind == "hls":
                    raise StalePreviewUrls(
                        "YouTube preview switched to HLS — reload preview",
                    )
                if not deps.entry_needs_mux(session):
                    pass  # fall through to direct upstream proxy
                else:
                    try:
                        mux_path = deps.ensure_preview_mux(session)
                        yt_log.info(
                            "preview muxed dash (recovered) session=%s height=%s bytes=%d",
                            session_id[:8],
                            deps.active_height(session),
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
    # SPEND CHECK. A warmed session's entry URL was very often already used (the
    # resolve snapshot is shared, and a googlevideo URL dies on its second fetch),
    # so playing it is a guaranteed 403 that the player can only retry. Refresh
    # first - one resolve - instead of paying 403 + refresh + retry.
    if _entry_is_spent(upstream) and session.platform == "YouTube":
        # LOCAL FIRST. A spent googlevideo URL means the media was already pulled
        # once (the warm wave, a full-VOD mux, an earlier playback). Re-resolving
        # costs 7-15 s of resolve before a single byte reaches the player, while
        # the muxed file - or its ready head - is already on disk. Measured
        # 2026-11-08: four spent-URL playbacks cost 15.4 / 7.5 / 2.3 / 12.1 s with
        # a resolve, and the player's own 5 s budget dies at the first two.
        try:
            ready = deps.mux_file_if_ready(session)
            if ready:
                logger.info(
                    "preview entry URL was spent - serving the muxed file session=%s",
                    session_id[:8],
                )
                return _open_local_file_proxy(ready, range_header)
        except Exception:  # noqa: BLE001 - fall through to the refresh
            logger.debug("preview spent-entry mux lookup failed", exc_info=True)
        try:
            deps.refresh_youtube_preview_urls(session, prefer_height=prefer_h or 720)
            refreshed = session.entry_url
            if refreshed and refreshed != upstream and not _entry_is_spent(refreshed):
                logger.info(
                    "preview entry URL was spent - refreshed before playback session=%s",
                    session_id[:8],
                )
                upstream = refreshed
        except Exception:  # noqa: BLE001 - fall through to the normal open path
            logger.debug("preview spent-entry refresh failed", exc_info=True)
    try:
        resp = deps.open_upstream(session, upstream, range_header)
    except Exception as first_exc:
        if session.platform != "YouTube":
            raise
        logger.debug(
            "progressive proxy refresh after error session=%s: %s",
            session_id[:8],
            first_exc,
        )
        try:
            deps.refresh_youtube_preview_urls(session, prefer_height=prefer_h or 720)
            upstream = session.entry_url
            resp = deps.open_upstream(session, upstream, range_header)
        except Exception:
            # THE RE-OPEN IS THE ONE THAT MATTERS, AND ITS FAILURE MUST NOT
            # OUTRANK A FILE THAT ALREADY PLAYS. See
            # `_open_local_mux_if_ready`: measured 2026-11-22, a resolve that
            # answered "preview unavailable" turned a `mux_ready=true` session
            # into a 500 for the player that was already streaming it.
            logger.info(
                "progressive proxy refresh failed session=%s (%s) - serving local media",
                session_id[:8],
                first_exc,
            )
            local = _open_local_mux_if_ready(deps, session, range_header)
            if local is not None:
                return local
            raise
    if resp.status_code in (403, 404, 410) and session.platform == "YouTube":
        resp.close()
        try:
            deps.refresh_youtube_preview_urls(session, prefer_height=prefer_h or 720)
            upstream = session.entry_url
            resp = deps.open_upstream(session, upstream, range_header)
        except Exception:
            logger.info(
                "progressive proxy refresh after %d failed session=%s - serving local media",
                resp.status_code,
                session_id[:8],
            )
            local = _open_local_mux_if_ready(deps, session, range_header)
            if local is not None:
                return local
            raise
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
    *,
    deps: "ProxyDeps",
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Stream a segment/init/key through the preview proxy (Range-aware)."""
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    _seg_t0 = time.monotonic()

    # Twitch/Kick VOD head: the SAME "first seconds from disk" contract as the
    # prog_head, in HLS units. `vod_head` caches the init + leading segments of
    # the picked variant as raw bytes and maps them back by upstream URL, so the
    # segments this player asks for first are answered from disk. A range past
    # the cached bytes falls through, exactly like the prefetch lane below.
    from services.preview.vod_head import lookup_segment

    head_bytes = lookup_segment(session, upstream_url)
    if head_bytes is not None and _range_satisfiable(head_bytes, range_header):
        _note_proxied_segment(
            session,
            session_id,
            "vod_head",
            started=_seg_t0,
            total_bytes=len(head_bytes),
            extra=f"fp={_segment_url_fp(upstream_url)}",
        )
        return _open_memory_bytes_proxy(
            head_bytes,
            _guess_content_type(upstream_url),
            range_header,
        )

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
            session,
            session_id,
            "prefetch",
            started=_seg_t0,
            total_bytes=len(prefetched),
            # Same identity rule on the hit branches: a HIT is the warm's own
            # bytes, and naming them is what closes the loop.
            extra=f"fp={_segment_url_fp(upstream_url)}",
        )
        return _open_memory_bytes_proxy(
            prefetched,
            _guess_content_type(upstream_url),
            range_header,
        )

    cached = deps.read_cache(session, upstream_url)
    if cached is not None:
        # "memory" was indistinguishable from a session-store read for anyone
        # grepping path=cache_hit (PS03's ruler read 0.1 % where the real figure
        # is 0.30 %): this branch IS the fragment cache, and via=session_proxy is
        # appended downstream by _note_proxied_segment's caller.
        _note_proxied_segment(
            session,
            session_id,
            "cache_hit",
            started=_seg_t0,
            total_bytes=len(cached),
            # Same identity rule on the hit branches: a HIT is the warm's own
            # bytes, and naming them is what closes the loop.
            extra=f"fp={_segment_url_fp(upstream_url)}",
        )
        return _open_memory_bytes_proxy(
            cached,
            _guess_content_type(upstream_url),
            range_header,
        )

    resp = deps.open_upstream(session, upstream_url, range_header)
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
            live_first_byte_budget,
        )

        buf = bytearray()
        ttfb: Optional[float] = None
        sent = 0
        completed = False
        # Identity of the bytes actually handed to the player. The verifier
        # hashes the response body on the browser side; without this hash on the
        # server side a byte gap can only be blamed on a guess.
        digest = hashlib.sha256()
        try:
            # Wall-clock watchdog: 0 B/s upstream (stalled usher/CDN) aborts
            # after 15s instead of pinning a PREVIEW_EXECUTOR worker for the
            # whole 3600s libcurl low-speed window (see hls._iter_upstream_bounded).
            # A live first byte that has not arrived in ~2.5 s is a stalled
            # connection; the player retries a missing fragment but cannot
            # recover from one it is still waiting for at the 12 s ceiling.
            first_byte_budget = (
                live_first_byte_budget()
                if getattr(session, "is_live", False)
                else None
            )
            for chunk in _iter_upstream_bounded(
                resp,
                _UPSTREAM_SEGMENT_DEADLINE_SEC,
                upstream_url[:80],
                first_byte_budget,
            ):
                if not chunk:
                    continue
                digest.update(chunk)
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
                # THE FRAGMENT'S IDENTITY, so "the warm stored 5/5 and the click
                # still paid the CDN" is checkable instead of argued from
                # timings. This is the emitter the BROWSER's fragments actually
                # use (`hls._note_seg` is the warm's own caller), and a
                # fingerprint on only one side of the seam answers nothing:
                # measured 2026-11-07, the 298 KB fragment that gated the live
                # click logged here with no `fp=` to compare against the warm's
                # `sync_fp=`.
                + f" fp={_segment_url_fp(upstream_url)}"
                + f" sha={digest.hexdigest()[:16]} url={upstream_url[:60]}"
                # A body that stopped early (upstream deadline, reset, client
                # hangup) used to log exactly like a complete one: `status=200
                # bytes=102400` for a 1 MB segment. The line exists to catch a
                # stalled body, so the truncated case must name itself.
                + ("" if completed else " aborted=1"),
            )
            if range_header is None and buf and not _is_playlist_url(upstream_url):
                # `bytes(buf)` was a second full copy of the body held at the
                # moment of the write (buf + copy, up to 2 x MAX_SEGMENT_BYTES).
                # _write_cache only does len(data) and path.write_bytes(data), both
                # of which take a bytearray, and buf is not touched afterwards.
                deps.write_cache(session, upstream_url, buf)
                # Temporary live replay (owner order 2026-11-19): this buffered
                # body is exactly what the player just watched, so it is what he
                # can scrub back to. `buf` is reused by `write_cache` already, so
                # recording shares that copy instead of taking a third one.
                if getattr(session, "is_live", False):
                    try:
                        from services.preview import live_dvr

                        live_dvr.record(session, upstream_url, buf)
                    except Exception:  # noqa: BLE001
                        logger.debug("live_dvr: swallowed in a best-effort path", exc_info=True)

    return _generate, ctype, hdrs, status, _close_upstream


def open_youtube_window_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
    *,
    deps: "ProxyDeps",
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve either the window-playlist or a window-seg-NNN resource."""
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not getattr(session, "dash_window_hls", False):
        raise ValueError("Not a window HLS preview session")
    if resource_id in (WINDOW_HLS_PLAYLIST_RESOURCE, WINDOW_HLS_HD_PLAYLIST_RESOURCE):
        hd = resource_id == WINDOW_HLS_HD_PLAYLIST_RESOURCE
        if hd:
            deps.schedule_window_hls_hd_mux(session_id)
            if _window_hls_hd_ready(session):
                body = _register_and_build(session, hd=True)
            else:
                # The engaged tier is not muxed yet. Hand back the SMALL
                # tier's playlist instead of an empty one: hls.js must keep
                # playing through the level change, and a playlist with no
                # segments is a hard error, not a graceful degrade.
                deps.schedule_window_hls_mux(session_id)
                body = _register_and_build(session, hd=False)
        else:
            # make sure mux is running even if client beats the warm thread to it
            deps.schedule_window_hls_mux(session_id)
            body = _register_and_build(session, hd=False)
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
            deps.schedule_window_hls_hd_mux(session_id)
            raise PreviewMuxPending("window HLS hd init.mp4 not ready")
        hd_gen, _hdc, hdh, hds, hdclean = _open_local_file_proxy(hd_init, range_header)
        return hd_gen, "video/mp4", hdh, hds, hdclean
    # fMP4 init segment (init.mp4) — served either via the window-init resource
    # id or the literal "init.mp4" URI referenced by the playlist's EXT-X-MAP.
    if resource_id == WINDOW_HLS_INIT_RESOURCE or resource_id == "init.mp4":
        init_path = _window_hls_dir(session) / "init.mp4"
        if not init_path.is_file():
            deps.schedule_window_hls_mux(session_id)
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
            deps.schedule_window_hls_hd_mux(session_id)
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
        deps.schedule_window_hls_mux(session_id)
        raise PreviewMuxPending(
            f"window HLS segment seg_{idx:03d}{'.m4s' if USE_FMP4 else '.ts'} not ready"
        )
    return _open_local_file_proxy(path, range_header)


def open_replay_hls_proxy(
    session_id: str,
    resource_id: str,
    range_header: Optional[str] = None,
    *,
    deps: "ProxyDeps",
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """Serve a VOD-typed snapshot of the live session's archive media playlist.

    The archive playlist of an in-progress VOD has no #EXT-X-ENDLIST, so
    hls.js would run it in LIVE mode (duration=Infinity, live-sync yank). Each
    request re-fetches the archive media playlist upstream, rewrites segment
    URIs through the session proxy, and appends #EXT-X-ENDLIST — hls.js treats
    the snapshot as a finished VOD and can seek anywhere in it. The frontend
    re-snapshots on demand with a cache-busted URL while parked in REPLAY.
    """
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if resource_id != REPLAY_PLAYLIST_RESOURCE:
        raise ValueError("Invalid replay resource id")
    if not session.archive_entry_url:
        raise ValueError("No archive for this preview session")
    from services.preview.hls import _http_get_bytes

    # THE RAIL ASKS FOR THIS TWICE IN ONE GESTURE, AND EACH ASK RE-FETCHED.
    #
    # MEASURED 2026-11-15 by the preview audit: a Twitch live DVR seek cost
    # 3 429 ms against a 3 000 ms budget, and its phase trace put **994 ms** in
    # this upstream fetch alone — the frontend warms the rail and then seeks, so
    # the same archive playlist was fetched twice within one gesture.
    #
    # This is COALESCING, not caching, and the distinction IS the contract:
    # `test_replay_snapshot_endpoint` requires that a LATER snapshot picks up
    # segments appended upstream, so a snapshot must never be served from a
    # memo keyed on time. What is useless is fetching the same bytes twice
    # CONCURRENTLY. A leader fetches and PUBLISHES its body; concurrent callers
    # read that published body; a sequential request starts a new flight and
    # still sees growth.
    flight = getattr(session, "_replay_inflight", None)
    if flight is not None:
        done, holder = flight
        done.wait(_REPLAY_SNAPSHOT_JOIN_SEC)
        shared = holder[0]
        if shared is not None:
            return _open_memory_bytes_proxy(
                shared, "application/vnd.apple.mpegurl", range_header
            )
    done = threading.Event()
    holder: list = [None]
    session._replay_inflight = (done, holder)
    try:
        try:
            data, _, _, _ = _http_get_bytes(session, session.archive_entry_url)
        except StalePreviewUrls:
            # Long-parked REPLAY: the archive media playlist's usher token
            # expired (409 upstream). Re-resolve the DVR archive ONCE and retry
            # the snapshot fetch transparently — the frontend gets a normal 200
            # and playback continues instead of an endless 409 retry loop.
            session.archive_url = None
            session.archive_entry_url = None
            session.resource_map.pop(REPLAY_PLAYLIST_RESOURCE, None)
            if not deps.ensure_live_archive(session):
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
        holder[0] = body
    finally:
        session._replay_inflight = None
        done.set()
    return _open_memory_bytes_proxy(body, "application/vnd.apple.mpegurl", range_header)


def _legacy_proxy_window_hls_playlist(
    session_id: str, *, deps: "ProxyDeps"
) -> Tuple[bytes, str, dict, int]:
    """Dispatch window.m3u8 requests to the new resource-based path."""
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not getattr(session, "dash_window_hls", False):
        raise ValueError("Not a window HLS preview session")
    deps.schedule_window_hls_mux(session_id)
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
    *,
    deps: "ProxyDeps",
) -> Tuple[Callable[[], object], str, dict, int, Callable[[], None]]:
    """legacy alias — prefer ``open_youtube_window_hls_proxy`` via /resource."""
    session = deps.get_session(session_id)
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


def _fetch_and_rewrite_playlist_streaming(
    session: PreviewSession,
    upstream_url: str,
    *,
    deps: "ProxyDeps",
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
        lambda: deps.open_upstream(session, upstream_url),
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
    # THE PLAYER'S OWN MEDIA-PLAYLIST PATH IS THIS ONE, so the honest
    # TARGETDURATION has to be applied here as well as in
    # `playlist._rewrite_playlist` (masters, cached bodies). See
    # `_normalize_live_target_duration` for why the tag matters: hls.js starts
    # at `edge - TARGETDURATION` and reloads every `TARGETDURATION / 2`, and
    # both platforms declare 6 s over 2 s segments.
    body_lines = trimmed.splitlines()
    if getattr(session, "is_live", False) and not any(
        line.strip() == "#EXT-X-ENDLIST" for line in body_lines
    ):
        body_lines = _normalize_live_target_duration(body_lines)
    out = bytearray()
    # This path — not `_rewrite_playlist` — is what the PLAYER's media-playlist
    # requests go through, so it is the one that has to supersede the previous
    # body of this url (playlist._install_playlist_body).
    minted: dict = {}
    for line in body_lines:
        row = (
            _rewrite_playlist_line(
                line, session, upstream_url, base, base_host, None, minted
            )
            + "\n"
        ).encode("utf-8")
        if len(out) + len(row) > _MAX_REWRITTEN_PLAYLIST_BYTES:
            raise RuntimeError(
                f"Rewritten playlist exceeds {_MAX_REWRITTEN_PLAYLIST_BYTES} byte cap",
            )
        out.extend(row)
    _install_playlist_body(session, upstream_url, minted)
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
                f"sha={hashlib.sha256(out).hexdigest()[:16]} "
                f"{_playlist_motion(trimmed)} "
                f"url={upstream_url[:60]}"
            ),
        )
    except Exception:
        # Timing must never fail a fetch that already succeeded.
        logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return bytes(out), status


def _split_window_position(resource_id: str) -> Tuple[str, Optional[float]]:
    """``<rid>@<sec>`` -> (rid, sec). Any other id is returned untouched.

    The suffix is how a long-VOD window slide reaches the server on the
    playlist request itself (see ``resolve_upstream``). Resource ids are
    8-hex digests, so ``@`` cannot occur upstream and an id that happens to
    carry one is still resolved verbatim when the tail is not a number.
    """
    rid, sep, pos = resource_id.rpartition("@")
    if not sep or not rid:
        return resource_id, None
    try:
        return rid, max(0.0, float(pos))
    except ValueError:
        return resource_id, None


def resolve_upstream(
    session_id: str, resource_id: Optional[str], *, deps: "ProxyDeps"
) -> str:
    """Resolve a preview resource URL — only IDs registered in session.resource_map.

    For window HLS resource IDs (``window-playlist``, ``window-seg-NNN``) we
    lazily re-register before lookup so hot-mux or refresh paths don't 404 on
    stale IDs.
    """
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    if not resource_id:
        raise ValueError("Missing preview resource id")
    # Long-VOD window slide rides the SAME request as the playlist: the client
    # suffixes the media-playlist id (`<rid>@<sec>`) so one GET both asks for
    # the new window and fetches it - no extra round trip, no new route, and
    # no re-created session. Segment ids never carry a suffix, so they resolve
    # exactly as before.
    resource_id, window_pos = _split_window_position(resource_id)
    if window_pos is not None:
        _set_window_position(session, window_pos)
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
        # THE REPLAY SNAPSHOT IS OPTIONAL BY CONTRACT, NOT A BROKEN RESOURCE.
        #
        # Nothing in the master advertises this id: the POPUP asks for it
        # itself (`probeLiveArchive`, LivePlayerPopup.tsx) on `playing` or 4 s
        # later, and discards any non-ok answer. A session with no archive is
        # therefore the NORMAL answer for YouTube live (its `_resolve_live_archive`
        # refuses the platform outright) and it was reported as
        #     WARNING preview resource 'replay-playlist' is not registered
        # on every probe — four of them in the 2026-11-26 lane log, all on a
        # stream that played. The rail state is carried by the answer, so name
        # the absence and answer 404 without the "unregistered resource" alarm
        # and without resolving an archive the platform can never have.
        if (getattr(session, "platform", "") or "").lower() == "youtube":
            logger.info(
                "preview replay snapshot requested for session %s - YouTube live "
                "has no DVR archive; the rail stays off",
                session_id[:8],
            )
            raise ValueError(
                "No live DVR archive for this session (YouTube live has none)"
            )
        # Live DVR archives resolve lazily — the first replay request (the
        # frontend's rail warm) triggers the GQL/Kick probe off the playback
        # critical path. No archive → 404 → the rail stays off, as before.
        if not deps.ensure_live_archive(session):
            logger.info(
                "preview replay snapshot requested for session %s - this channel "
                "has no in-progress VOD archive; the rail stays off",
                session_id[:8],
            )
            raise ValueError("No live DVR archive for this session")
    upstream = session.resource_map.get(resource_id)
    if not upstream and session.custom_master:
        deps.rebuild_synthetic_resource_map(session)
        upstream = session.resource_map.get(resource_id)
    if not upstream and deps.is_synthetic_resource_id(resource_id):
        # MEASURED (2026-10-12): the player was handed a master whose variant URI
        # is a resource id from an OLD extract. The id is a sha256 prefix of the
        # upstream URL, so every fresh extract (stale-URL recovery, the window-HLS
        # fallback, a re-resolve on a rehydrated session) invalidates the IDs in a
        # master the browser already fetched - and every segment then 404s
        # "Unknown preview resource". That is the user-facing failure: the preview
        # loads nothing, forever. A stale synthetic id is a RE-RESOLVE, not a dead
        # player: serve the session's current variant so the segment the player
        # asked for actually streams.
        current = deps.current_variant(session, resource_id)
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
        # COUNTED, NOT SILENT: the adversarial review of 2026-11-26 found 18 live
        # segment 502s in api-seat.log and ZERO ledger rows for them, so every
        # segment latency row measured survivors only. A dead resource is now its
        # own event and `subsystem.segment_fail_rows` fails on the first one in
        # the window - a failure is a rate, never a latency sample.
        try:
            from services.preview_timing import log_preview_timing

            log_preview_timing(
                platform=getattr(session, "platform", "") or "",
                surface="server",
                event="segment_fail",
                server_ms=0.0,
                session_id=session_id or "",
                detail=(f"unregistered id={str(resource_id)[:24]} "
                        f"kind={getattr(session, 'kind', '?')} "
                        f"live={bool(getattr(session, 'is_live', False))} "
                        f"window_hls={bool(getattr(session, 'dash_window_hls', False))}"),
            )
        except Exception:
            logger.debug("proxy: swallowed in a best-effort path", exc_info=True)
        raise ValueError(f"Unknown preview resource: {resource_id}")
    return upstream


def get_master_playlist(session_id: str, *, deps: "ProxyDeps") -> str:
    session = deps.get_session(session_id)
    if not session:
        raise ValueError("Preview session not found or expired")
    from services.preview.hls import proxy_playlist

    if session.custom_master:
        return session.custom_master
    body, _, _, _ = proxy_playlist(session_id, session.master_url)
    return body.decode("utf-8")
