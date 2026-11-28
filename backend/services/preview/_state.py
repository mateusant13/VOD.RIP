"""Shared mutable state for the preview package — extracted from session.py and warm.py.

These were all in the same module scope in the original monolithic preview_service.py.
After the split, they must live in a module both session.py and warm.py can import
without circular dependencies. Neither session.py nor warm.py imports from this module;
they import the names directly from the preview package.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


def preview_root() -> Path:
    """Root of the kd_preview temp/media cache.

    Routed through the data root (fastest usable drive) so live preview media
    is read/written on quick storage; the data root itself defaults to the
    fastest drive and falls back to the app-data drive when none exists. Lazy
    (not a module constant) so a data_dir change is picked up at
    session-create time and tests can pin it via VODRIP_DATA_DIR / settings.
    """
    from services.disk_hygiene import data_dir

    return data_dir() / "kd_preview"


# --- Resolved stream cache ---
_RESOLVED_STREAM_TTL_SEC: int = 3600
_RESOLVED_STREAM_MAX: int = 256
_RESOLVED_STREAM_CACHE: Dict[str, Tuple[float, Tuple]] = {}
_RESOLVED_STREAM_LOCK = threading.Lock()

# --- Session snapshot cache ---
_SESSION_SNAPSHOT_TTL_SEC: int = _RESOLVED_STREAM_TTL_SEC  # type: ignore[misc]
_SESSION_SNAPSHOT_MAX: int = 256
_SESSION_SNAPSHOT: Dict[Tuple[str, int], Tuple[float, dict]] = {}
_SESSION_SNAPSHOT_LOCK = threading.Lock()

# --- YouTube warm inflight dedup ---
_YOUTUBE_WARM_INFLIGHT: Dict[str, threading.Event] = {}

# --- YouTube warm cache ---
# THE PER-CHANNEL SLOT CAP DOES NOT COVER A WARM WITHOUT A CHANNEL. The slot
# list is only touched when `channel_key` is truthy, so a warm that arrives
# without one inserted here and nothing ever evicted it. This is the global
# backstop: 128 entries is the frontend's 8-per-channel horizon times sixteen
# channels still in play - past that the oldest insert goes, FIFO.
_YOUTUBE_WARM_CACHE_MAX: int = 128
_YOUTUBE_WARM_CACHE: dict[str, Any] = {}

# --- Channel warm slots ---
# How many videos per channel stay warm. The OWNER'S NUMBER: "if top 8 videos
# from each channel/platform, they should be warm". The frontend's
# YOUTUBE_WARM_VOD_LIMIT must equal this - when the two disagree the backend
# evicts an entry the frontend still believes is warm, and that click pays a
# cold extract.
_CHANNEL_WARM_SLOTS_MAX: int = 8
_CHANNEL_WARM_SLOTS: dict[str, list[str]] = {}

# --- YouTube warm cooldown ---
_YOUTUBE_WARM_COOLDOWN_UNTIL: float = 0  # time.monotonic() threshold

# --- Active YouTube preview ---
_ACTIVE_YOUTUBE_PREVIEW_KEY: Optional[str] = None
_ACTIVE_YOUTUBE_PREVIEW_LOCK = threading.Lock()

# --- Preflight mux ---
_PREFLIGHT_MUX_INFLIGHT: Dict[str, threading.Event] = {}
# RUNNING, not merely queued. `_PREFLIGHT_MUX_INFLIGHT` is registered at ENQUEUE
# time, and every preflight mux runs on GESTURE_WARM_EXECUTOR (2 workers) — so a
# row whose mux is only queued looks identical to one being remuxed right now,
# and a click that "joins" the queued one waits behind two other rows' work.
# Measured 2026-11-09: youtube warm row 8 opened at 4013 ms while kick/twitch,
# which never pay this mux, opened at 371-1006 ms; the join was waiting on a
# preflight that had not started. This event tells the two apart.
_PREFLIGHT_MUX_STARTED: Dict[str, threading.Event] = {}
# ABANDONED preflights: a click that found its preflight still queued takes the
# work itself, so the queued job must NOT run when its turn comes — two ffmpeg
# muxes for one row is the load the conflict is about (measured 2026-11-09: the
# click muxed on the interactive lane while the queued preflight muxed again).
_PREFLIGHT_MUX_ABANDONED: "set[str]" = set()
_PREFLIGHT_MUX_LOCK = threading.Lock()

# --- Cold create dedup (Gap 1) ---
# Leader/follower registry for concurrent cold create_session calls on the
# same YouTube video: the first click resolves, later clicks wait on the
# event and reuse the snapshot instead of stampeding the extract chain.
_CREATE_INFLIGHT: Dict[str, threading.Event] = {}
_CREATE_INFLIGHT_LOCK = threading.Lock()

# --- Warm rate limiter ---
_MAX_WARM_FAILURES: int = 3
_WARM_COOLDOWN_SEC: int = 120  # 2 minutes
_YOUTUBE_WARM_RATE_LIMIT_LOCK = threading.Lock()

# --- Warmed URLs dedup ---
# url -> monotonic insert time. It was a plain `set` that only ever grew: one
# entry per URL the boot wave and every periodic prewarm touched, for the
# process lifetime (audit 2026-11-01, P2). Bounded by insertion age now — an
# entry aging out only means a later wave may warm that URL again, which costs
# one warm pass and is the dedup's whole purpose, not its safety.
_WARMED_URLS: dict = {}
_WARMED_URLS_MAX: int = 2000
# An entry older than this is dropped: a URL warmed six hours ago has been
# re-resolved by the app's own caches since, so keeping its dedup slot only
# grows the map. Bound AND age, or the comment above is a lie (review 2026-11-01).
_WARMED_URLS_TTL_SEC: float = 6 * 3600.0
_WARMED_URLS_LOCK = threading.Lock()


def mark_warmed(url: str) -> bool:
    """Record `url` as warmed. True when it was not already known."""
    with _WARMED_URLS_LOCK:
        now = time.monotonic()
        stale = [k for k, t in _WARMED_URLS.items() if now - t >= _WARMED_URLS_TTL_SEC]
        for k in stale:
            _WARMED_URLS.pop(k, None)
        if url in _WARMED_URLS:
            return False
        while len(_WARMED_URLS) >= _WARMED_URLS_MAX:
            _WARMED_URLS.pop(min(_WARMED_URLS, key=_WARMED_URLS.get), None)
        _WARMED_URLS[url] = now
        return True

# --- YouTube warm locks ---
_YOUTUBE_WARM_LOCK = threading.Lock()
_YOUTUBE_WARM_CACHE_LOCK = threading.Lock()
_CHANNEL_WARM_SLOTS_LOCK = threading.Lock()

# --- Warm consecutive failure state ---
_YOUTUBE_WARM_CONSECUTIVE_FAILURES: int = 0
_PRINTED_COOLDOWN: bool = False

# --- Per-video warm dead-skip ---
# A video whose FULL warm extract chain failed as "preview unavailable"
# (members-only / age-gated / region-blocked / deleted-but-listed) is skipped
# by WARM passes for this long. One dead row in a channel's recent list must
# never re-grind ~20s per warm attempt — and must never arm the global
# bot-gate pause that kills warm for EVERY video (observed: one dead VOD
# re-armed the 2h pause 14 times in a 12h window; warm was dead the whole
# session and every preview open went cold).
_WARM_DEAD_VID_TTL_SEC: int = 6 * 3600
_WARM_DEAD_VIDS: dict[str, float] = {}  # video_id -> time.monotonic() until
_WARM_DEAD_VIDS_LOCK = threading.Lock()

# --- Full warm dedup set ---
_full_warm_queued: set = set()


def _address_is_public(raw: str) -> bool:
    """True only for a globally routable address (both families).

    ``is_global`` is the whole predicate: it already excludes RFC 1918, CGNAT
    (100.64/10), loopback, link-local, unspecified, multicast, documentation
    and reserved space, for IPv4 and IPv6 alike. An IPv4-mapped IPv6 address
    is judged as the IPv4 it carries, so ``::ffff:10.0.0.1`` is refused.
    """
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])  # drop a %zone suffix
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(ip.is_global)


def _validate_proxy_url(url: str) -> bool:
    """Return True if the URL is safe to proxy: EVERY address the host resolves
    to must be globally routable.

    The old check asked ``getaddrinfo(host, AF_INET)[0]`` — the FIRST IPv4
    address only. Two holes followed from that: a dual-stack name whose AAAA
    record points inside the LAN passed (the IPv4 answer was public, and the
    client may connect over IPv6), and a round-robin name whose second IPv4
    answer was private passed because only the first was read. Both are SSRF
    bypasses of the guard this function exists to be; measured 2026-11-05 by
    patching getaddrinfo in tests/test_ssrf_guard.py (the AAAA case returned
    True before the fix, False after).

    Fail closed: no resolvable address means no proxy.
    """
    parsed = urlparse(url)
    host = parsed.hostname
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except (socket.gaierror, IndexError, UnicodeError):
        return False
    if not infos:
        return False
    return all(_address_is_public(info[4][0]) for info in infos)
