"""Instant-preview PREFETCH - first ~8s of the 8 newest VODs per (channel, platform).

The archive scheduler kicks a background pass (``kick_prefetch_pass``) that,
for every saved channel x platform, takes the 8 most recent VODs (from the
archive ``videos`` table — the same rows the ingest legs wrote) and resolves
each through the SAME preview machinery the browser uses
(``resolve_stream_info`` + preview-session helpers), then stores the RAW
first segments of the default preview variant (720p twitch/kick, 360p
youtube) under ``<data_dir>/prefetch/<platform>/<video_id>/``.

Serve side (in ``services/preview/hls.py``):

* ``proxy_segment`` consults ``lookup_prefetched_segment`` first — a segment
  whose exact upstream URL was prefetched is served from disk byte-identical
  to what upstream would have returned. Everything past the prefix (or any
  URL never prefetched) falls through to the normal upstream path.
* ``proxy_playlist`` consults ``lookup_prefetched_playlist`` — the media
  playlist text of COMPLETED VODs (has #EXT-X-ENDLIST) is stored verbatim and
  re-rewritten per session. A multi-hour VOD's playlist is 0.5-2MB, the
  dominant first-play cost once the segments are cached.

Storage format = raw bytes (segments + init/key + the playlist text). No
ffmpeg, no A/V mux — byte-identical passthrough, zero sync risk by
construction. Verified against the live platforms: Twitch VOD variant/segment
URLs (cloudfront) and Kick m3u8 URLs are STABLE across resolves (only the
usher MASTER is per-session tokenized), so a URL-keyed cache hits across
sessions. YouTube googlevideo URLs are stable within the resolved-stream
cache window (1h) — the freshness gate matches that window.

Eviction: each pass keeps only the 8 most recent per (channel, platform)
(union across saved channels); anything else on that platform is dropped when
a newer VOD appears. A global byte budget bounds disk: past the budget the
LEAST-recently-demanded dirs go first, ranked by max(fetched_at, last_hit).
The budget is also capped by the volume's free space — below
``disk_hygiene.CACHE_MIN_FREE_BYTES`` it shrinks by the deficit and a pass
refuses to fetch at all, so a nearly-full disk never gets filled by cache —
and a dir demanded inside ``PREFETCH_HELD_SEC`` is never the one evicted
(a running player is reading it). Every serve-path cache hit (segment or
playlist lookup) bumps the video's ``last_hit`` (plus a ``hits`` counter) in
its manifest.json, throttled to at
most one write per 60s per video. Manifests without ``last_hit`` (never
demanded) rank purely by fetched_at. Per-platform totals are logged each pass.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from services import archive_db
from services.disk_hygiene import CACHE_MIN_FREE_BYTES, cache_free_deficit, data_dir
from services.preview.hls import _http_get_bytes
from services.preview.proxy import _is_playlist_url
from services.preview.session import (
    PreviewSession,
    _hosts_for_url,
    _parse_playlist_assets,
    _resolve_preview_entry,
    _rewrite_playlist,
    resolve_stream_info,
)

logger = logging.getLogger(__name__)

PLATFORM_ORDER = ("twitch", "kick", "youtube")
_SLUG_KEYS = {"twitch": "twitchSlug", "kick": "kickSlug", "youtube": "youtubeSlug"}

PREFETCH_PER_PLATFORM = 8      # most recent VODs per (channel, platform) — owner asked for the last 8
PREFETCH_PREFIX_SEC = 8.0      # first-play seconds to cache
PREFETCH_MAX_SEGMENTS = 6      # hard cap on segments per VOD (segments can be 10s+)
PREFETCH_MAX_VIDEO_BYTES = 16 * 1024 * 1024  # per-VOD byte cap (1x 720p60 10s seg ≈ 4.3MB)
# A legal video dir is FLAT: for every rung at/below prefer_height the fetch
# leg stores inits + up to PREFETCH_MAX_SEGMENTS segments + one playlist,
# then one manifest and one in-flight ``.part``. Four rungs is the product's
# own measured maximum (Twitch 160/360/480/720 under the 720p player cap).
# The accounting walk stops at that ceiling; a larger tree is foreign or
# poisoned and must not spin the scheduler. Truncation saturates at
# PREFETCH_MAX_VIDEO_BYTES below.
PREFETCH_MAX_RUNGS = 4
PREFETCH_DIR_ENTRY_CAP = PREFETCH_MAX_RUNGS * (PREFETCH_MAX_SEGMENTS + 2) + 2

PREFETCH_FRESH_SEC = 3600.0    # re-fetch at most hourly — matches resolve-cache TTL
PREFETCH_FAILED_BACKOFF_SEC = 3600.0  # don't retry a failed VOD within an hour
PREFETCH_HIT_PERSIST_SEC = 60.0  # throttle: >=60s between last_hit manifest writes per video
PREFETCH_HIT_MAP_MAX = 1024      # bound in-memory throttle keys; manifests remain authoritative
PREFETCH_MAX_BYTES = 1200 * 1024 * 1024  # global disk budget (8/channel raised the working set)
PREFETCH_PER_PASS = 4          # attempt budget per scheduler pass (like other legs)
# A video dir DEMANDED within this window is in a player's hands: the serve path
# bumps last_hit on every hit (_note_demand, throttled to
# PREFETCH_HIT_PERSIST_SEC), and _demand_score is the same clock the eviction
# rank already sorts by. One window long enough to cover a pause, short enough
# that a closed tab is evictable 15 minutes later.
PREFETCH_HELD_SEC = 900.0
# The variant the frontend pins for the FIRST play (previewPlayerUtils:
# twitch/kick start at 720p, youtube fast-starts at 360p).
PREFETCH_HEIGHT_BY_PLATFORM = {"twitch": 720, "kick": 720, "youtube": 360}

_TWITCH_VOD_RE = re.compile(r"twitch\.tv/(?:[^/]+/)?videos/(\d+)", re.I)
# A Twitch preview session's ``vod_url`` is not always the PAGE url. When the
# resolve has already run, the session carries the signed USHER manifest the
# player actually uses:
#   https://usher.ttvnw.net/vod/v2/2895993306.m3u8?allow_source=true&...
# (seen in this box's own log twice: 2026-10-15 05:04:14 and 2026-10-23 22:29:45,
# both as "Preview resolved https://usher.ttvnw.net/vod/v2/<id>.m3u8").
# The page-only regex above returns None for that shape, so the prefetch cache
# logged "no video id" and skipped the VOD entirely - the click then paid the
# full resolve + first-segment cost the prefetch exists to remove. Measured
# 2026-10-26: the same key function HITS the page shape and MISSES the usher
# shape, which is what made the coverage gap a bug rather than a budget.
_TWITCH_USHER_VOD_RE = re.compile(r"usher\.ttvnw\.net/vod/(?:v\d+/)?(\d+)", re.I)
_KICK_VOD_RE = re.compile(r"/videos/([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})", re.I)

_worker_thread: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_manifest_lock = threading.Lock()
_hit_persist_lock = threading.Lock()
_hit_persist_ts: Dict[Tuple[str, str], float] = {}  # last manifest last_hit write (throttle gate)
# Bounded set of "<session>:<kind>" already explained by _log_miss, so the
# hot segment path cannot spam the log for a VOD whose URL isn't in the prefix.
_miss_log_lock = threading.Lock()
_miss_logged: set = set()


def prefetch_root() -> Path:
    """Root of the prefetch cache — the shared data root (data_dir)."""
    return data_dir() / "prefetch"


def _video_dir(platform: str, video_id: str) -> Path:
    return prefetch_root() / platform / str(video_id)


def _segment_path(platform: str, video_id: str, url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return _video_dir(platform, video_id) / f"seg_{digest}.bin"


def _playlist_path(platform: str, video_id: str, url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return _video_dir(platform, video_id) / f"pl_{digest}.m3u8"


def _manifest_path(platform: str, video_id: str) -> Path:
    return _video_dir(platform, video_id) / "manifest.json"


def _load_manifest(platform: str, video_id: str) -> dict:
    try:
        return json.loads(_manifest_path(platform, video_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Serve path (imported by services/preview/hls.py)
# ---------------------------------------------------------------------------

def _platform_video_id(session: PreviewSession) -> Optional[Tuple[str, str]]:
    """(platform, video_id) of the session's VOD, or None when not prefetchable.

    Only VOD previews carry a stable video id in ``vod_url``; clips and live
    sessions (no vod_url / non-matching shape) return None and skip the cache.
    """
    url = (getattr(session, "vod_url", None) or "").strip()
    if not url:
        return None
    platform = (getattr(session, "platform", None) or "").strip().lower()
    if platform == "twitch":
        m = _TWITCH_VOD_RE.search(url) or _TWITCH_USHER_VOD_RE.search(url)
        return ("twitch", m.group(1)) if m else None
    if platform == "kick":
        m = _KICK_VOD_RE.search(url)
        return ("kick", m.group(1)) if m else None
    if platform == "youtube":
        from services.youtube_innertube import extract_video_id

        vid = extract_video_id(url)
        return ("youtube", vid) if vid else None
    return None


def _persist_due(last: float, now: float) -> bool:
    """Throttle gate: at most one ``last_hit`` manifest write per video per
    PREFETCH_HIT_PERSIST_SEC."""
    return now - last >= PREFETCH_HIT_PERSIST_SEC


def _persist_hit(platform: str, video_id: str, ts: float) -> None:
    """Record a demand hit in the video's manifest (best-effort, like
    _touch_manifest). Compares against the last_hit value being replaced, so
    the write stays at most once per PREFETCH_HIT_PERSIST_SEC per video even
    across restarts."""
    with _manifest_lock:
        man = _load_manifest(platform, video_id)
        if not _persist_due(float(man.get("last_hit") or 0.0), ts):
            return
        man["last_hit"] = ts
        man["hits"] = int(man.get("hits") or 0) + 1
        try:
            _video_dir(platform, video_id).mkdir(parents=True, exist_ok=True)
            _manifest_path(platform, video_id).write_text(json.dumps(man, indent=1))
        except OSError:
            logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)


def _note_demand(platform: str, video_id: str) -> None:
    """Persist serve-path demand, throttled and with bounded in-memory state.

    The manifest is the durable throttle authority, so dropping an old key
    from this small optimization map cannot cause repeated manifest writes.
    """
    key = (platform, video_id)
    now = time.time()
    with _hit_persist_lock:
        if not _persist_due(_hit_persist_ts.get(key, 0.0), now):
            return

        if key not in _hit_persist_ts and len(_hit_persist_ts) >= PREFETCH_HIT_MAP_MAX:
            cutoff = now - PREFETCH_FRESH_SEC
            for old_key, last in list(_hit_persist_ts.items()):
                if last < cutoff:
                    _hit_persist_ts.pop(old_key, None)
            if len(_hit_persist_ts) >= PREFETCH_HIT_MAP_MAX:
                oldest_key = min(_hit_persist_ts, key=_hit_persist_ts.__getitem__)
                _hit_persist_ts.pop(oldest_key, None)

        # Optimistic gate: failed writes retry in 60s, not on every hit.
        _hit_persist_ts[key] = now
    try:
        _persist_hit(platform, video_id, now)
    except Exception:  # noqa: BLE001 — bookkeeping must never break a serve
        logger.debug("prefetch demand persist failed", exc_info=True)


def _log_miss(
    session: PreviewSession,
    kind: str,
    reason: str,
    key: Optional[Tuple[str, str]] = None,
    sought: str = "",
) -> None:
    """One bounded line per (session, kind) explaining why the prefix cache did
    NOT answer - the other half of ``_log_prefetch_hit``.

    Without it, "prefetch filled 800MB" and "prefetch served this click" are
    indistinguishable from the log (measured 2026-10-22: a real click on a
    prefetched Twitch VOD produced 0 hit lines and there was no way to tell
    whether the session had no video id, the video was never prefetched, or the
    requested URL simply was not one of the stored ones). Bounded: at most three
    lines per preview session (playlist / segment / no-key), because the segment
    hot path is called for every segment of the VOD and only the prefix is
    stored.

    ``sought`` is logged as scheme-less host + path only - a Twitch/Kick segment
    URL can carry a signature in its query and that must never reach the log.
    """
    sid = getattr(session, "session_id", "") or ""
    if not sid:
        return
    token = f"{sid}:{kind}"
    with _miss_log_lock:
        if token in _miss_logged:
            return
        if len(_miss_logged) > 1024:
            _miss_logged.clear()
        _miss_logged.add(token)
    vod = urlparse(getattr(session, "vod_url", "") or "")
    stored = ""
    if key:
        try:
            stored = str(len(list(_video_dir(key[0], key[1]).glob("seg_*.bin"))))
        except OSError:
            stored = "?"
    urlu = urlparse(sought) if sought else None
    logger.info(
        "prefetch not used: kind=%s reason=%s platform=%s vod=%s://%s%s"
        " sought=%s stored_segments=%s session=%s",
        kind,
        reason,
        getattr(session, "platform", "?"),
        vod.scheme,
        vod.netloc,
        vod.path,
        (urlu.netloc + urlu.path) if urlu else "-",
        stored or "-",
        sid,
    )


def lookup_prefetched_segment(
    session: PreviewSession, upstream_url: str
) -> Optional[bytes]:
    """Raw bytes of a prefetched segment URL, or None (miss → upstream fetch).

    Called on the proxy hot path: one stat + one read. Exact-URL match only —
    the stored bytes are byte-identical to what upstream would have served.
    """
    if not upstream_url or _is_playlist_url(upstream_url):
        return None
    key = _platform_video_id(session)
    if not key:
        # Only a session that HAS a VOD url but yields no id is suspicious
        # (live/clip sessions legitimately have nothing to key on).
        if (getattr(session, "vod_url", None) or "").strip():
            _log_miss(session, "segment", "no-video-id")
        return None
    path = _segment_path(key[0], key[1], upstream_url)
    try:
        if path.is_file():
            data = path.read_bytes()
            _note_demand(key[0], key[1])
            return data
        _log_miss(
            session,
            "segment",
            "url-not-stored" if _video_dir(key[0], key[1]).is_dir() else "video-not-prefetched",
            key,
            upstream_url,
        )
    except OSError:
        return None
    return None


def lookup_prefetched_playlist(
    session: PreviewSession, upstream_url: str
) -> Optional[bytes]:
    """Rewritten media-playlist bytes for a prefetched COMPLETED VOD, else None.

    Only playlists of completed VODs are stored (immutable → no staleness), so
    a file hit is safe to serve; the per-session rewrite is what the normal
    upstream path would produce anyway.
    """
    if not upstream_url or not _is_playlist_url(upstream_url):
        return None
    key = _platform_video_id(session)
    if not key:
        if (getattr(session, "vod_url", None) or "").strip():
            _log_miss(session, "playlist", "no-video-id")
        return None
    path = _playlist_path(key[0], key[1], upstream_url)
    try:
        if not path.is_file():
            _log_miss(
                session,
                "playlist",
                "url-not-stored" if _video_dir(key[0], key[1]).is_dir() else "video-not-prefetched",
                key,
                upstream_url,
            )
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
        if "#EXT-X-ENDLIST" not in text:  # belt-and-suspenders: complete only
            _log_miss(session, "playlist", "not-complete", key, upstream_url)
            return None
        rewritten = _rewrite_playlist(text, session, upstream_url)
    except Exception:
        logger.debug("prefetch_cache: cached playlist read/rewrite failed for %s", key[1])
        return None
    if not rewritten.lstrip().startswith("#EXTM3U"):
        return None
    _note_demand(key[0], key[1])  # hit: completed-VOD playlist served from cache
    return rewritten.encode("utf-8")


# ---------------------------------------------------------------------------
# Fetch leg — reuse the preview session machinery directly (no session registry)
# ---------------------------------------------------------------------------

def _prefetch_url_for(platform: str, video_id: str, channel: dict) -> str:
    if platform == "twitch":
        return f"https://www.twitch.tv/videos/{video_id}"
    if platform == "kick":
        slug = (channel.get(_SLUG_KEYS["kick"]) or "").strip().lower()
        return f"https://kick.com/{slug}/videos/{video_id}"
    return f"https://www.youtube.com/watch?v={video_id}"


def _make_hls_session(
    url: str,
    raw_entry: str,
    headers: dict,
    platform: str,
    prefer_height: int,
    variant_entries: Optional[List[Tuple[int, str]]] = None,
) -> PreviewSession:
    """Throwaway (unregistered) session for the fetch leg — never in the registry.

    ``variant_entries`` is what makes the prefetch store the RIGHT ladder. Without
    it ``_resolve_preview_entry`` fetches the master and re-picks a variant by
    parsing it (``_pick_preview_variant``), which on Twitch's cloudfront master
    lands on the ``chunked/`` ladder while the real preview session — which gets
    its ladder from the resolver as ``variant_entries`` — pins ``720p60/``.
    Measured 2026-10-22: the prefetch held
    ``.../<hash>/chunked/0.ts`` (1 segment, 10.3MB) while a real click asked for
    ``.../<hash>/720p60/0.ts``, so every click logged
    ``prefetch not used: reason=url-not-stored`` and 833MB of Twitch cache served
    nothing. Passing the resolver's own ladder here is what makes the two agree.
    """
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    return PreviewSession(
        session_id=f"prefetch-{platform}-{digest}",
        vod_url=url,
        master_url=raw_entry,
        entry_url=raw_entry,
        platform=platform,
        http_headers=headers,
        allowed_hosts=_hosts_for_url(raw_entry),
        cache_dir=prefetch_root(),  # unused by the fetch path (no _write_cache)
        kind="hls",
        crop_start=0.0,
        crop_end=PREFETCH_PREFIX_SEC,
        prefer_height=prefer_height,
        variant_entries=list(variant_entries or []),
    )


def _session_from_snapshot(snap: dict, url: str, prefer_height: int) -> PreviewSession:
    """Throwaway session rebuilt from a YouTube warm snapshot (mirror of
    PreviewManager._reuse_youtube_snapshot, without registering)."""
    session = PreviewSession(
        session_id=snap["session_id"],
        vod_url=url,
        master_url=snap["master_url"],
        entry_url=snap["entry_url"],
        platform=snap["platform"],
        http_headers=dict(snap.get("http_headers") or {}),
        allowed_hosts=set(snap.get("allowed_hosts") or set()),
        cache_dir=Path(snap.get("cache_dir") or prefetch_root()),
        kind=snap["kind"],
        crop_start=0.0,
        crop_end=PREFETCH_PREFIX_SEC,
        preview_audio_url=snap.get("preview_audio_url"),
        variant_entries=list(snap.get("variant_entries") or []),
        custom_master=snap.get("custom_master"),
        prefer_height=prefer_height,
    )
    if snap.get("dash_window_hls"):
        session.dash_window_hls = True
    return session


def _prefix_segment_count(text: str, target_sec: float, max_segments: int) -> int:
    """Leading segments covering [0, target_sec) — at least 1, capped.

    Local EXTINF walk (the session helper's ``_segment_index_for_time``
    short-circuits to 0 on the first segment, which is fine for prewarm's
    "always start at 0" intent but useless for prefix sizing).
    """
    count = 0
    pos = 0.0
    pending: Optional[float] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:"):
            pending = float(stripped.split(":")[1].split(",")[0])
        elif stripped and not stripped.startswith("#") and pending is not None:
            count += 1
            pos += pending
            pending = None
            if pos >= target_sec or count >= max_segments:
                break
    return max(1, count)


def _prefetch_hls_leg(session: PreviewSession, platform: str, video_id: str, channel: dict) -> bool:
    """Fetch the session's media playlist + first segments and store them raw."""
    try:
        data, _, _, _ = _http_get_bytes(session, session.entry_url)
    except Exception:
        return False
    if not data or not data.lstrip().startswith(b"#EXTM3U"):
        return False
    text = data.decode("utf-8", errors="replace")
    complete = "#EXT-X-ENDLIST" in text
    inits, segments = _parse_playlist_assets(text, session.entry_url)
    if not segments:
        return False
    idx = min(
        _prefix_segment_count(text, PREFETCH_PREFIX_SEC, PREFETCH_MAX_SEGMENTS),
        len(segments),
    )
    targets: List[str] = list(dict.fromkeys(inits)) + segments[:idx]
    total = 0
    stored = 0
    for upstream in targets:
        try:
            seg_data, _, _, _ = _http_get_bytes(session, upstream)
        except Exception:
            logger.debug("prefetch_cache: segment fetch failed for %s", upstream[:120])  # best-effort: one bad segment skips it, the rest store
            continue
        if not seg_data:
            continue
        total += len(seg_data)
        _write_segment(platform, video_id, channel, upstream, seg_data)
        stored += 1
        if total >= PREFETCH_MAX_VIDEO_BYTES:
            break
    if stored == 0:
        return False
    # Playlist text is cached ONLY for completed VODs (immutable → safe to
    # serve cross-session; growing VODs change and stay upstream-fetched).
    if complete:
        _write_playlist(platform, video_id, session.entry_url, text)
    _touch_manifest(platform, video_id, channel, fetched=True)
    logger.info(
        "prefetch %s/%s: %d segment(s) %.1fMB%s",
        platform, video_id[:12], stored, total / 1e6,
        " +playlist" if complete else "",
    )
    return True


def _prefetch_video(platform: str, video_id: str, channel: dict) -> bool:
    prefer_height = PREFETCH_HEIGHT_BY_PLATFORM.get(platform, 720)
    if platform == "youtube":
        return _prefetch_youtube(video_id, channel, prefer_height)
    if platform == "kick":
        from services.kick_gate import kick_gate_active

        if kick_gate_active():
            return False
    url = _prefetch_url_for(platform, video_id, channel)
    try:
        raw_entry, headers, plat, variants, kind, _yt = resolve_stream_info(
            url, prefer_height=prefer_height
        )
    except Exception:
        return False
    if kind != "hls":
        return False  # progressive MP4 (twitch clip) — no HLS segments to cache
    # The resolver's ladder, exactly as the preview session receives it. Without
    # this the fetch leg re-derives a variant from the master and can land on a
    # different ladder than the click will ask for (see _make_hls_session).
    ladder: List[Tuple[int, str]] = []
    for fmt in variants or []:
        try:
            h = int(fmt.get("height") or 0)
        except (TypeError, ValueError):
            continue
        u = fmt.get("url") or ""
        if h > 0 and u:
            ladder.append((h, u))
    # WHICH rungs to store. The preview asks for a rung derived from the PLAYER
    # BOX, not from the platform: `initialPreviewPreferHeight` caps the ladder at
    # the measured player height, so a 636x353 preview asks for 360 while a tall
    # one asks for 720. Storing {platform height, lowest} - the rule until
    # 2026-10-30 - therefore stored 720 and 160 and the click asked for 360:
    # `prefetch not used: kind=segment reason=url-not-stored` in the API log on
    # exactly the first-contact runs, and the click paid the CDN for a fragment
    # that was already on disk under another height. Measured 2026-10-30: a
    # first-ever Twitch VOD preview took 4 215-5 298 ms while the same URL warm
    # took 997-2 158 ms.
    #
    # So store every rung a preview can plausibly ask for - everything at or
    # below `prefer_height`, ascending so the cheap rungs land first - and let
    # the per-VOD byte cap stop the walk. On Twitch that is 160/360/480/720
    # (0.4 + 1 + 1.8 + 3.6 MB of prefix), still well inside
    # PREFETCH_MAX_VIDEO_BYTES = 16 MB.
    if ladder:
        wanted = sorted({h for h, _u in ladder if h <= prefer_height} or {prefer_height})
        if prefer_height not in wanted:
            wanted.append(prefer_height)
    else:
        wanted = [prefer_height]
    stored_any = False
    for height in wanted:
        leg = _make_hls_session(
            url, raw_entry, headers, plat, height, variant_entries=ladder
        )
        try:
            leg.entry_url = _resolve_preview_entry(leg, raw_entry, height)
        except Exception:
            logger.debug("prefetch_cache: entry resolve failed at height %s for %s", height, video_id[:12])
            continue
        if _prefetch_hls_leg(leg, platform, video_id, channel):
            stored_any = True
    return stored_any


def _prefetch_youtube(video_id: str, channel: dict, prefer_height: int) -> bool:
    """YouTube leg — resolve through the warm snapshot path (cheap, and it
    POPULATES the session-snapshot cache the user's create_session reads, so
    the eventual open reuses the same URLs and hits the prefetch)."""
    from services.preview.warm import _resolve_and_cache_youtube_snapshot
    from services.yt_gate import youtube_gate_active

    if youtube_gate_active():
        return False
    url = _prefetch_url_for("youtube", video_id, channel)
    try:
        resolved = _resolve_and_cache_youtube_snapshot(
            url, prefer_height=prefer_height, priority="background"
        )
    except Exception as exc:
        _note_gate_if_youtube(exc)
        return False
    if not resolved:
        return False
    _vid, _height, snap = resolved
    if snap.get("kind") != "hls" or snap.get("dash_window_hls"):
        # Progressive MP4 / DASH window-HLS: segments never flow through
        # proxy_segment — the existing prog-head warm / preflight mux already
        # cover instant start for those tiers.
        return False
    session = _session_from_snapshot(snap, url, prefer_height)
    return _prefetch_hls_leg(session, "youtube", video_id, channel)


def _note_gate_if_youtube(exc: BaseException) -> None:
    from services.yt_gate import classify_youtube_gate_error, note_youtube_gate

    if classify_youtube_gate_error(exc):
        note_youtube_gate(str(exc)[:200])


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _write_segment(platform: str, video_id: str, channel: dict, url: str, data: bytes) -> None:
    d = _video_dir(platform, video_id)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    path = _segment_path(platform, video_id, url)
    tmp = path.with_suffix(".part")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)  # atomic — serve path never sees a half-written file
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)
        return
    with _manifest_lock:
        man = _load_manifest(platform, video_id)
        man.setdefault("segments", {})[url] = len(data)
        try:
            _manifest_path(platform, video_id).write_text(json.dumps(man, indent=1))
        except OSError:
            logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)


def _write_playlist(platform: str, video_id: str, url: str, text: str) -> None:
    path = _playlist_path(platform, video_id, url)
    tmp = path.with_suffix(".part")
    try:
        _video_dir(platform, video_id).mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)


def _touch_manifest(platform: str, video_id: str, channel: dict, *, fetched: bool) -> None:
    with _manifest_lock:
        man = _load_manifest(platform, video_id)
        man.setdefault("channel", str(channel.get("id") or ""))
        if fetched:
            man["fetched_at"] = time.time()
            man.pop("failed_at", None)
        else:
            man["failed_at"] = time.time()
        try:
            _video_dir(platform, video_id).mkdir(parents=True, exist_ok=True)
            _manifest_path(platform, video_id).write_text(json.dumps(man, indent=1))
        except OSError:
            logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)


def _video_due(platform: str, video_id: str) -> bool:
    """True when the video should be (re)fetched this pass."""
    man = _load_manifest(platform, video_id)
    now = time.time()
    fetched = man.get("fetched_at")
    if isinstance(fetched, (int, float)) and now - fetched < PREFETCH_FRESH_SEC:
        return False
    failed = man.get("failed_at")
    if isinstance(failed, (int, float)) and now - failed < PREFETCH_FAILED_BACKOFF_SEC:
        return False
    return True


def _dir_size(root: Path) -> int:
    """Bytes under ``root``; truncated at the product's own file ceiling.

    A legal video dir holds inits + <=PREFETCH_MAX_SEGMENTS segments +
    playlist + manifest + one in-flight ``.part``. Walking more entries than
    that means the tree is not ours, and an unbounded rglob over it would
    stall the scheduler. The truncated size is reported AT the per-VOD byte
    ceiling, so the budget/eviction caller sees an oversized dir instead of
    a deceptively small one.
    """
    total = 0
    entry_cap = PREFETCH_DIR_ENTRY_CAP
    seen = 0
    try:
        for p in root.rglob("*"):
            seen += 1
            if seen > entry_cap:
                return max(total, PREFETCH_MAX_VIDEO_BYTES)
            if p.is_file():
                total += p.stat().st_size
    except OSError:
        return 0
    return total


# ---------------------------------------------------------------------------
# Pass / eviction / budget
# ---------------------------------------------------------------------------

def _platform_enabled(channel: dict, platform: str) -> bool:
    if not (channel.get(_SLUG_KEYS[platform]) or "").strip():
        return False
    flag = {
        "twitch": "channel_twitch_enabled",
        "kick": "channel_kick_enabled",
        "youtube": "channel_youtube_enabled",
    }[platform]
    try:
        from deps import settings_mgr

        return bool(getattr(settings_mgr.get(), flag, True))
    except Exception:
        return True


def _recent_video_rows(platform: str, channel: dict) -> List[dict]:
    """The 8 most recent archived VODs of this saved channel on one platform.

    Synthetic live-watchdog ids (`twitch-live-<slug>-<ts>`, `kick-live-...`,
    `youtube-live-...`) are excluded, not just the YouTube ones. They are the
    NEWEST rows for a channel that is still live, so they won the `LIMIT 8` and
    filled the selection with rows that can never resolve - measured 2026-10-22:
    the probe asked for `https://www.twitch.tv/videos/twitch-live-surtepi-...`
    and yt-dlp answered `[twitch:stream] videos: videos does not exist`, so the
    pass spent its whole budget on them and Twitch prefetch stayed at 0 bytes.
    `channels.py:114` already applies the same three-prefix rule.
    """
    slug = (channel.get(_SLUG_KEYS[platform]) or "").strip().lower()
    if not slug:
        return []
    try:
        return [
            dict(r)
            for r in archive_db.query(
                """SELECT video_id FROM videos
                   WHERE platform = ? AND lower(channel) = lower(?)
                     AND video_id <> ''
                     AND video_id NOT LIKE 'twitch-live-%'
                     AND video_id NOT LIKE 'kick-live-%'
                     AND video_id NOT LIKE 'youtube-live-%'
                   ORDER BY started_at DESC, created_at DESC LIMIT ?""",
                (platform, slug, PREFETCH_PER_PLATFORM),
            )
        ]
    except Exception:
        return []


def _evict_platform(platform: str, keep_ids: set) -> int:
    """Delete every prefetched video on *platform* not in *keep_ids* (the
    union of each saved channel's top-5). Returns the number of dirs removed."""
    root = prefetch_root() / platform
    if not root.is_dir():
        return 0
    removed = 0
    try:
        for entry in list(root.iterdir()):
            if entry.is_dir() and entry.name not in keep_ids:
                try:
                    shutil.rmtree(entry)
                except OSError:
                    continue
                if not entry.exists():
                    removed += 1
    except OSError:
        logger.debug("prefetch_cache: swallowed in a best-effort path", exc_info=True)
    return removed


def _demand_score(man: dict) -> float:
    """Budget-eviction rank: when this VOD was last DEMANDED — max of
    fetched_at and last_hit. Never-hit manifests lack last_hit, so they rank
    purely by fetched_at (same ordering as the previous oldest-first rule)."""
    return max(float(man.get("fetched_at") or 0.0), float(man.get("last_hit") or 0.0))


def _enforce_budget() -> Tuple[Dict[str, float], Dict[str, int]]:
    """Drop LEAST-recently-demanded video dirs past the global byte budget —
    rank = max(fetched_at, last_hit), so cache hits (_note_demand) keep a VOD
    alive. Returns (per-platform totals in MB, {"videos", "served",
    "receipts"}) for the pass log.

    The walk already loads every manifest, so the ``hits`` counter each one
    carries (bumped by ``_note_demand`` on the serve path) is free to read here.
    Without it the ONLY evidence that the 1.1 GB prefetch ever answered a click
    was one log line per preview session, and "cache running" stayed
    indistinguishable from "cache serving" (PS30).

    The effective budget is ``PREFETCH_MAX_BYTES`` shrunk by the volume's
    free-space deficit (``CACHE_MIN_FREE_BYTES`` floor): the same flat number
    cannot see that the data volume is nearly full, so it has to give way to
    the bytes the user's own disk does not have. Shrinking the number instead
    of adding a deletion path keeps ONE eviction rule — the demand rank below.
    """
    root = prefetch_root()
    totals: Dict[str, float] = {p: 0.0 for p in PLATFORM_ORDER}
    if not root.is_dir():
        return totals, {"videos": 0, "served": 0, "receipts": 0}
    budget = PREFETCH_MAX_BYTES
    deficit = cache_free_deficit(root)
    if deficit:
        budget = max(0, PREFETCH_MAX_BYTES - deficit)
        logger.warning(
            "prefetch: only %.1fGB free on %s (floor %.1fGB) — shrinking the "
            "cache budget to %.1fMB and evicting least-demanded videos",
            (CACHE_MIN_FREE_BYTES - deficit) / 2**30,
            root.anchor or root,
            CACHE_MIN_FREE_BYTES / 2**30,
            budget / 1e6,
        )
    entries: List[Tuple[float, int, Path]] = []
    stats = {"videos": 0, "served": 0, "receipts": 0}
    for platform_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        platform = platform_dir.name
        for vid_dir in sorted(p for p in platform_dir.iterdir() if p.is_dir()):
            size = _dir_size(vid_dir)
            totals[platform] = totals.get(platform, 0.0) + size
            man = _load_manifest(platform, vid_dir.name)
            stats["videos"] += 1
            hits = int(man.get("hits") or 0)
            if hits:
                stats["served"] += 1
                stats["receipts"] += hits
            entries.append((_demand_score(man), size, vid_dir))
    total = sum(e[1] for e in entries)
    held_cutoff = time.time() - PREFETCH_HELD_SEC
    if total > budget:
        for score, size, d in sorted(entries):
            if total <= budget:
                break
            if score >= held_cutoff:
                # Demanded inside PREFETCH_HELD_SEC: a player may be mid-segment
                # on it right now. Never the one evicted to make room — the rank
                # already puts it last, this makes "last" mean "kept".
                continue
            try:
                shutil.rmtree(d)
            except OSError:
                continue
            if not d.exists():
                total -= size
                d_platform = d.parent.name if d.parent and d.parent != root else "?"
                totals[d_platform] = max(0.0, totals.get(d_platform, 0.0) - size)
    if total > budget:
        logger.warning(
            "prefetch cache remains over disk budget after eviction attempts: %.1fMB > %.1fMB",
            total / 1e6,
            budget / 1e6,
        )
    return {p: round(b / 1e6, 1) for p, b in totals.items()}, stats


# --- per-platform circuit breaker -----------------------------------------
# A platform that just failed PREFETCH_PLATFORM_FAIL_LIMIT times in a row is
# skipped for PREFETCH_FAILED_BACKOFF_SEC. Measured 2026-11-11: every pass wrote
# `fetched=0 ... failed=4` while Twitch answered 403 / "subscriber-only content",
# i.e. four yt-dlp metadata boots per tick that could not succeed.
PREFETCH_PLATFORM_FAIL_LIMIT = 4
_platform_fail_streak: dict = {}
_platform_tripped_until: dict = {}


def _platform_failed(platform: str) -> None:
    streak = _platform_fail_streak.get(platform, 0) + 1
    _platform_fail_streak[platform] = streak
    if streak >= PREFETCH_PLATFORM_FAIL_LIMIT:
        _platform_tripped_until[platform] = time.time() + PREFETCH_FAILED_BACKOFF_SEC


def _platform_ok(platform: str) -> None:
    _platform_fail_streak.pop(platform, None)
    _platform_tripped_until.pop(platform, None)


def _platform_tripped(platform: str) -> bool:
    until = _platform_tripped_until.get(platform)
    if until is None:
        return False
    if time.time() >= until:
        _platform_tripped_until.pop(platform, None)
        _platform_fail_streak.pop(platform, None)
        return False
    return True


def run_prefetch_pass(channels: list) -> dict:
    """One pass: evict stale entries, then attempt up to the budget of due
    videos (priority-ordered channels first)."""
    stats = {"fetched": 0, "fresh": 0, "failed": 0, "attempted": 0, "evicted": 0,
             "refused_low_disk": 0}
    for platform in PLATFORM_ORDER:
        keep: set = set()
        enabled_any = False
        for channel in channels or ():
            if not _platform_enabled(channel, platform):
                continue
            enabled_any = True
            keep.update(r["video_id"] for r in _recent_video_rows(platform, channel))
        if not enabled_any:
            # Switching a platform OFF is not evidence that its cached videos
            # went stale: `keep` is empty because the filter excludes those
            # channels, not because the videos aged out. Evicting here wiped
            # 400+ MB of healthy Twitch cache the moment the flag flipped
            # (measured 2026-10-22: disk twitch 400 MB on 10-14 -> 0.0 MB, and
            # re-enabling the platform then had to re-warm from nothing).
            # The global byte budget in _enforce_budget() still bounds the cache.
            continue
        stats["evicted"] += _evict_platform(platform, keep)
    budget = PREFETCH_PER_PASS
    # Free-space floor, growth half: a pass must never ADD bytes to a volume
    # that is below CACHE_MIN_FREE_BYTES. _enforce_budget() below is the other
    # half — it reclaims what the deficit needs, by the same demand rank, and
    # never touches a dir a player demanded inside PREFETCH_HELD_SEC.
    deficit = cache_free_deficit(prefetch_root())
    if deficit:
        budget = 0
        stats["refused_low_disk"] = 1
        logger.warning(
            "prefetch: refusing to grow the cache — only %.1fGB free on %s "
            "(floor %.1fGB). Eviction runs, fetching is skipped this pass.",
            (CACHE_MIN_FREE_BYTES - deficit) / 2**30,
            prefetch_root().anchor or prefetch_root(),
            CACHE_MIN_FREE_BYTES / 2**30,
        )
    for platform in PLATFORM_ORDER:
        if _platform_tripped(platform):
            # CIRCUIT BREAKER (measured 2026-11-11, dm-05006a8b92682231da68):
            # `prefetch pass: fetched=0 fresh=140 failed=4` repeated while the
            # log showed `HTTP Error 403` and "subscriber-only content" for
            # Twitch - four yt-dlp METADATA PROCESSES per tick that cannot
            # succeed, which is creation churn against the owner's box and
            # against the CDN. A platform that just failed N times in a row is
            # skipped for PREFETCH_FAILED_BACKOFF_SEC instead of being retried
            # four times a tick; _platform_ok() clears it on the first success.
            stats["skipped_platform"] = stats.get("skipped_platform", 0) + 1
            continue
        for channel in channels or ():
            if budget <= 0:
                break
            if not _platform_enabled(channel, platform):
                continue
            for row in _recent_video_rows(platform, channel):
                if budget <= 0:
                    break
                video_id = row["video_id"]
                if not _video_due(platform, video_id):
                    stats["fresh"] += 1
                    continue
                budget -= 1
                stats["attempted"] += 1
                if _prefetch_video(platform, video_id, channel):
                    stats["fetched"] += 1
                    _platform_ok(platform)
                else:
                    stats["failed"] += 1
                    _platform_failed(platform)
                    # Name it. A failed attempt used to be counted and then
                    # vanish: the summary below only printed when something was
                    # fetched or evicted, so a pass that attempted 4 and failed 4
                    # wrote NOTHING at all, and the only trace left was a
                    # 65-byte `{"failed_at": ...}` manifest nobody reads. That is
                    # how "the prefetch is running" and "the prefetch is serving"
                    # became indistinguishable from the log.
                    logger.info(
                        "prefetch %s/%s: FAILED (backing off %.0fs)",
                        platform, video_id, PREFETCH_FAILED_BACKOFF_SEC,
                    )
                    _touch_manifest(platform, video_id, channel, fetched=False)
    totals, cache_stats = _enforce_budget()
    if stats["attempted"] or stats["evicted"] or stats["refused_low_disk"]:
        logger.info(
            "prefetch pass: fetched=%d fresh=%d failed=%d evicted=%d disk=%s "
            "served=%d/%d videos receipts=%d",
            stats["fetched"], stats["fresh"], stats["failed"], stats["evicted"],
            {p: f"{m}MB" for p, m in totals.items()},
            cache_stats["served"], cache_stats["videos"], cache_stats["receipts"],
        )
    return stats


def _run_worker(channels: list) -> None:
    try:
        run_prefetch_pass(channels)
    except Exception:  # noqa: BLE001 — a pass must never kill the daemon
        logger.warning("prefetch pass failed", exc_info=True)


def kick_prefetch_pass(channels: Optional[list] = None) -> None:
    """Kick a background prefetch pass (one at a time — a slow fetch never
    queues behind itself). Called from the archive scheduler pass, so a
    channel add/edit (kick_scheduler_pass) also refreshes the cache."""
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_thread = threading.Thread(
            target=_run_worker,
            args=(list(channels or ()),),
            daemon=True,
            name="prefetch-pass",
        )
        _worker_thread.start()


# --- self-check (pure logic; no network, no DB, no data_dir writes) ---------

def _fake_session(url: str, platform: str) -> PreviewSession:
    return PreviewSession(
        session_id="sc",
        vod_url=url,
        master_url="",
        entry_url="",
        platform=platform,
        cache_dir=Path("."),
    )


assert _platform_video_id(_fake_session("https://www.twitch.tv/videos/1234567890", "Twitch")) == ("twitch", "1234567890")
assert _platform_video_id(_fake_session("https://www.twitch.tv/xqc/videos/1234567890", "Twitch")) == ("twitch", "1234567890")
assert _platform_video_id(_fake_session("https://kick.com/xqc/videos/dedcf0c6-1c74-4767-8049-9319f77fab6c", "Kick")) == ("kick", "dedcf0c6-1c74-4767-8049-9319f77fab6c")
assert _platform_video_id(_fake_session("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "YouTube")) == ("youtube", "dQw4w9WgXcQ")
assert _platform_video_id(_fake_session("https://youtu.be/dQw4w9WgXcQ", "YouTube")) == ("youtube", "dQw4w9WgXcQ")
assert _platform_video_id(_fake_session("https://www.twitch.tv/clip/Slug", "Twitch")) is None
assert _platform_video_id(_fake_session("https://www.twitch.tv/videos/1234567890", "Kick")) is None  # platform mismatch
assert _platform_video_id(_fake_session("", "Twitch")) is None
assert _platform_video_id(_fake_session("https://www.twitch.tv/videos/123", "Live")) is None
assert _segment_path("twitch", "1", "https://x/0.ts").name == _segment_path("twitch", "1", "https://x/0.ts").name
assert _segment_path("twitch", "1", "https://x/0.ts").parent == _video_dir("twitch", "1")
assert _segment_path("twitch", "2", "https://x/0.ts") != _segment_path("twitch", "1", "https://x/0.ts")
# demand-aware eviction + hit-persist throttle (pure logic) ------------------
assert _demand_score({}) == 0.0
assert _demand_score({"fetched_at": 100.0}) == 100.0  # legacy manifest without last_hit ranks by fetch recency
assert _demand_score({"fetched_at": 100.0, "last_hit": 40.0}) == 100.0  # stale hit never lowers the rank
assert _demand_score({"fetched_at": 100.0, "last_hit": 400.0}) == 400.0  # demanded beats freshly fetched
_ranked = sorted([  # same list, shuffled insert order: eviction picks lowest score first
    (_demand_score({"fetched_at": 9000.0, "last_hit": 60.0}), "hot"),
    (_demand_score({"fetched_at": 1000.0}), "old-never-hit"),
    (_demand_score({"fetched_at": 5000.0, "last_hit": 400.0}), "stale-demand"),
])
assert [name for _, name in _ranked] == ["old-never-hit", "stale-demand", "hot"]  # least-recently-demanded evicted first
assert _persist_due(0.0, 59.9) is False and _persist_due(0.0, 60.0) is True  # <=1 manifest write / 60s / video
assert _persist_due(100.0, 159.9) is False and _persist_due(100.0, 160.0) is True
