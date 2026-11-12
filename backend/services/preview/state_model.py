"""The preview session data MODEL — extracted from session.py (report.md #7).

This is the shape of a preview session and the policy that belongs TO that
shape: the lifecycle constants that decide when a session dies, its bounded
host allowlist and the allowlist rule, the resource-id / variant readers over
its own fields. Orchestration (create/delete/cleanup, resolve, mux scheduling,
prewarm) stays in `session.py`.

WHY NOT `_state.py`: that module is process-wide MUTABLE CACHE state shared by
`session.py` and `warm.py` (resolved-stream cache, warm inflight sets, the SSRF
guard) — it holds things, not the model of a session. A session object is not
shared bookkeeping; it is the datum the whole subsystem is about.

The dependency runs ONE WAY: this module imports nothing from
`services.preview.session` at runtime, so `session.py` can import it at module
scope without a cycle.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# --- Lifecycle policy --------------------------------------------------------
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
_MAX_SESSIONS = 20

# --- Host allowlist ----------------------------------------------------------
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
# The one playlist-line regex this model reads (a stale master's advertised
# height). The other two playlist regexes stay with session's playlist parsing.
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")


def _hosts_for_url(url: str) -> Set[str]:
    host = urlparse(url).hostname
    return {host} if host else set()


def is_host_allowed(host: str, session: Optional["PreviewSession"] = None) -> bool:
    """Check if host is allowed for upstream proxying.

    Tier 1: session-scoped whitelist — the hosts THIS session learned from its
    own entry/variant URLs, playlist bodies and auth refreshes.
    Tier 2: the CDN suffix allowlist, applied ONLY when the session has not
    learned anything yet, or when there is no session at all (the cold path the
    server itself opens from a user-supplied URL, SSRF-guarded separately by
    ``preview._state._validate_proxy_url``).

    Tier 2 used to apply to every session, which made it a blanket permission:
    ANY host under ``*.cloudfront.net`` / ``*.akamaized.net`` / ... was proxyable
    for the whole life of the session, whatever the session's own playlists
    named (report §29). Once a session has learned its hosts, membership in that
    set is the only way in — and it is populated before the first segment
    request: the entry URL's host at construction, every playlist/segment host
    in ``playlist._rewrite_playlist_line`` in the same pass that mints the
    resource id the player will request.
    """
    if not host:
        return False
    if session is not None:
        if host in session.allowed_hosts:
            return True
        if session.allowed_hosts:
            return False
    return any(
        host == suffix or host.endswith(f".{suffix}")
        for suffix in _ALLOWED_HOST_SUFFIXES
    )


def _host_allowed(host: str, session: "PreviewSession") -> bool:
    """Internal wrapper; prefer the public is_host_allowed for external callers."""
    return is_host_allowed(host, session)


# Cap on the per-session learned host set. A healthy session learns a handful of
# names: the entry (and variant) hosts, then one per distinct CDN host its own
# playlists name — a master plus a media playlist name a few, not a few hundred.
# 256 is ~2 orders of magnitude above that and still bounds the only unbounded
# growth this set has: a playlist that rotates its segment host per line. Each
# entry is a short hostname, so the worst case is a few tens of KB per session.
_MAX_LEARNED_HOSTS = 256


class _LearnedHosts(set):
    """Session host allowlist: insertion-ordered, hard-capped at 256.

    Every host in here was learned by THIS session (entry/variant URLs, playlist
    bodies, auth-URL refreshes) — see the ``session.allowed_hosts`` call sites.
    The cap evicts the OLDEST insertion: the newest host is the one the player
    is about to request, the oldest is the one least likely to still be in
    flight. ``clear``/``discard``/``remove``/``pop`` keep the order map in sync;
    the bulk operators this file never uses (``|=`` and friends) would desync it
    and fail CLOSED (host present in the set but untracked is still allowed;
    tracked but evicted is refused).
    """

    def __init__(self, hosts=()) -> None:
        super().__init__()
        self._order: dict = {}
        self.update(hosts)

    def add(self, host: str) -> None:
        if host in self._order:
            return
        self._order[host] = None
        super().add(host)
        while len(self._order) > _MAX_LEARNED_HOSTS:
            oldest = next(iter(self._order))
            del self._order[oldest]
            super().discard(oldest)

    def update(self, hosts=()) -> None:  # type: ignore[override]
        for host in hosts:
            self.add(host)

    def clear(self) -> None:
        super().clear()
        self._order.clear()

    def discard(self, host: str) -> None:
        super().discard(host)
        self._order.pop(host, None)

    def remove(self, host: str) -> None:
        super().remove(host)
        self._order.pop(host, None)

    def pop(self):  # type: ignore[override]
        host = super().pop()
        self._order.pop(host, None)
        return host


@dataclass
class PreviewSession:
    session_id: str
    vod_url: str
    master_url: str
    entry_url: str
    platform: str
    http_headers: Dict[str, str] = field(default_factory=dict)
    allowed_hosts: Set[str] = field(default_factory=_LearnedHosts)
    resource_map: Dict[str, str] = field(default_factory=dict)
    # (current, previous) resource_map ids per playlist url. A url's next body
    # supersedes the ids of the body TWO rewrites back — one generation of grace,
    # because a SERVED body stays in the player's hands across a live keepwarm
    # refresh (measured 2026-11-12: rung 404 on a body served 5 ms earlier).
    # Ids minted outside a rewrite (the synthetic master's variant ids) belong to
    # no body and are never dropped. Dies with the session.
    resource_map_bodies: Dict[str, Tuple[Set[str], Set[str]]] = field(default_factory=dict)
    # Set once when the map crosses RESOURCE_MAP_HARD_CEILING, so a live session
    # that refreshes every few seconds logs the tripwire once, not once per body.
    resource_map_ceiling_warned: bool = False
    rewritten_playlists: Dict[str, Tuple[bytes, float]] = field(default_factory=dict)
    # RAW upstream bodies beside the rewritten ones, same URL key, stamped at
    # fetch time. The warm-time readers (`_resolve_preview_entry`,
    # `_apply_growing_vod_duration`, `_prewarm_session`) parse the UPSTREAM
    # variant/segment list, which the rewritten body no longer carries — this is
    # what lets the second reader inside the TTL read instead of re-fetching.
    # Bounded by session._MAX_RAW_PLAYLIST_*; dies with the session.
    raw_playlists: Dict[str, Tuple[bytes, float]] = field(default_factory=dict)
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

    def __setattr__(self, name: str, value) -> None:
        # Three call sites REPLACE the allowlist with a plain set built from
        # _hosts_for_url / a snapshot (`session.allowed_hosts = ...`); without
        # this the bound would be lost on every re-master and on restore.
        if name == "allowed_hosts" and not isinstance(value, _LearnedHosts):
            value = _LearnedHosts(value or ())
        object.__setattr__(self, name, value)

    def touch(self) -> None:
        self.last_access = time.time()


# --- Ids over the model ------------------------------------------------------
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
