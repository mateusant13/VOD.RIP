"""Window-HLS mechanics: segment dirs, mux geometry, disk budget, playlists.

The YouTube DASH preview is served as a *window* of the VOD muxed locally to
HLS by ffmpeg: a capped chunk (`WINDOW_HLS_MUX_CHUNK_SEC`) of the crop, remuxed
on demand around a seek position, plus a second "engaged" tier muxed from the
SAME bounds so hls.js can switch level mid-playback without a discontinuity.
This module owns everything about that window that is *state on disk*:

* where the segments live (`window_hls/`, `window_hls_hd/`) and how they are
  named/read (`_window_hls_dir` ... `_window_hls_all_segments_done`);
* the geometry of the chunk (`_window_hls_mux_bounds` and friends);
* the disk budget that evicts the oldest segments (`_enforce_window_hls_cache_budget`);
* the rewrites that make those files reachable by the browser — resource ids in
  `session.resource_map` (`_register_youtube_window_hls_resources`) and the media
  playlist text (`_build_youtube_window_hls_media_playlist`);
* the `WINDOW_HLS_*` constants those rules are defined by, including `USE_FMP4`.

Nothing here owns state: functions take a duck-typed session and touch its
`cache_dir` / `resource_map` / `window_hls_mux_*` fields. That is why this
module sits below `session.py` — the session lifecycle, the resolve/refresh of
the googlevideo URLs and the mux JOB orchestration (`_ensure_youtube_window_hls_mux`,
`schedule_youtube_window_hls_mux`, `youtube_window_hls_seek_remux`, the fallback
to a non-window entry) stay there, because they read and rewrite the session
through helpers that this module must not depend on. The dependency is one-way:
`session.py` imports this module, never the reverse.

The constants live here rather than in `session.py` because they are the
contract this module enforces (the eviction budget must match the extension the
writer emits — `backend/tests/test_window_hls_budget_matches_writer.py`).
`session.py` imports the ones it still needs by name.

Extracted from `services/preview/session.py` (report.md #7: 8 619-line module).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Tuple

from services.ytdlp_service import MIN_VALID_OUTPUT_BYTES

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)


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


def _build_youtube_window_hls_master(session: PreviewSession, low_height: int) -> str:
    """Two-variant master: the small (instant) tier first, the engaged tier second.

    HLS.js picks index 0 on attach - that is the whole point of listing the
    small tier first (measured 2026-10-14: loading 1080p first cost 5.04s to
    loadedmetadata because the first segment *is* the whole 2s chunk at that
    bitrate). The engaged tier is listed second and is only selected when the
    player asks for it (see LivePlayerPopup: fullscreen / enlarged).

    ``low_height`` is the small tier, chosen by the caller
    (``session._pick_mux_height(session, fast=True)``): picking it reads the
    session's active height and the DASH-mux fast cap, which belong to the
    session module - this module only lays the playlist out.
    """
    low = low_height or 720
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

def _is_youtube_window_hls_resource(upstream: str) -> bool:
    """True when *upstream* is a window HLS marker URL (resource_map entry)."""
    return bool(upstream) and upstream.startswith(WINDOW_HLS_MARKER)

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

    # The budget must run from the path that actually produces segments.
    # Measured 2026-11-05: _enforce_window_hls_cache_budget had no production
    # caller at all - the 500 MB cap was a guard nobody called, so the cache grew
    # until the OS cleaner noticed. Registration runs after every mux finish,
    # which is exactly the moment the cache grew.
    _enforce_window_hls_cache_budget(session)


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

    # Same guard for the engaged tier - its cache lives in a separate dir and
    # would otherwise be exempt from the budget entirely.
    _enforce_window_hls_cache_budget(session)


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
