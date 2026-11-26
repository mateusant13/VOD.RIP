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
import threading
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


def _window_hls_hd_segments(session: PreviewSession) -> List[Path]:
    return _segments_in(_window_hls_hd_dir(session))


def _scan_segments(directory: Path) -> Tuple[List[Tuple[str, float, int]], int]:
    """(sorted ``(name, mtime, size)`` by mtime asc, total segment bytes).

    ONE `os.scandir` pass. The window-HLS playlist is served on EVERY hls.js
    reload, and answering it used to walk the same directory **four times**:
    `_window_hls_existing_segments` (a glob), `_enforce_window_hls_cache_budget`
    (another glob plus a `Path.stat` per file for BOTH the size sum and the LRU
    sort) and the playlist builder's own listing. Measured 2026-11-15 on this box
    (400 segments, 25.6 MB tier): `glob` + `Path.stat` **48.7 ms** against one
    `scandir` + `DirEntry.stat` **0.45 ms** — 108x, on the click path, per
    reload. Windows hands the size AND the mtime back from the directory entry
    it already read, so `DirEntry.stat` is authoritative and free; `Path.glob`
    re-stats everything through a fresh `Path` object.

    The same shape is already proven in `prog_head._dir_usage`, which cites the
    identical measurement (1.1 ms vs 50.7 ms over 659 files).

    MTIME, NOT NAME ORDER, decides the LRU: a seek remux reuses `seg_000…`, so a
    leftover `seg_050` from the previous generation can be OLDER than a freshly
    written `seg_000` — name order would then evict the live segments first.
    Neither extension is filtered here; `USE_FMP4` is an env knob a box can flip
    mid-life and a box can hold both, so the caller picks.
    """
    rows: List[Tuple[str, float, int]] = []
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith("seg_") or not name.endswith((".ts", ".m4s")):
                    continue
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += stat.st_size
                rows.append((name, stat.st_mtime, stat.st_size))
    except OSError:
        return [], 0
    rows.sort(key=lambda row: row[1])
    return rows, total


def _segment_names(rows: List[Tuple[str, float, int]]) -> List[str]:
    """Playback-ordered segment FILE NAMES from an already-made scan (no I/O).

    Names, not `Path`s: registering a resource id only needs the index out of
    `seg_NNN.m4s`, and building one `Path` per segment to call `.stem` on it was
    24 240 `pathlib._make_child` calls per serve in the profile.
    """
    preferred = ".m4s" if USE_FMP4 else ".ts"
    fallback = ".ts" if USE_FMP4 else ".m4s"
    picked = [n for n, _m, _s in rows if n.endswith(preferred)]
    if not picked:
        picked = [n for n, _m, _s in rows if n.endswith(fallback)]
    picked.sort()  # playback order, not LRU order (the scan sorts by mtime)
    return picked


def _segment_index(name: str) -> int:
    """`seg_007.m4s` -> 7. Shared by registration and playlist building."""
    return int(name.rsplit(".", 1)[0].split("_", 1)[1])


def _segments_from_rows(
    out_dir: Path, rows: List[Tuple[str, float, int]]
) -> List[Path]:
    """Playback-ordered seg_NNN paths from an already-made scan (no I/O)."""
    return [out_dir / n for n in _segment_names(rows)]


def _segments_in(out_dir: Path) -> List[Path]:
    """Sorted seg_NNN.* paths in *out_dir*, preferring the writer's extension."""
    if not out_dir.is_dir():
        return []
    rows, _ = _scan_segments(out_dir)
    return _segments_from_rows(out_dir, rows)


def _window_hls_hd_ready(session: PreviewSession) -> bool:
    """True once the engaged tier has segments on disk to serve."""
    out_dir = _window_hls_hd_dir(session)
    if not out_dir.is_dir():
        return False
    return bool(_segments_in(out_dir))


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
    """Sorted seg_NNN.ts (or .m4s when fMP4) files on disk (empty until mux starts)."""
    return _segments_in(_window_hls_dir(session))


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


def _all_segments_done(
    rows: List[Tuple[str, float, int]],
    expected: Optional[int],
) -> bool:
    """True when an already-made scan has every contiguous segment up to *expected*.

    Split out of `_window_hls_all_segments_done` so a single scan can answer
    both "is the mux complete" and "is seg0 servable": `preview_session_mux_status`
    used to walk this directory twice per poll (measured 2026-11-26).
    """
    if not rows:
        return False
    ext = ".m4s" if USE_FMP4 else ".ts"
    picked = [r for r in rows if r[0].endswith(ext)] or [r for r in rows if not r[0].endswith(ext)]
    if not picked:
        return False
    if expected is not None:
        if len(picked) < expected:
            return False
        # ensure final gap from playlist to disk is full and contiguous
        try:
            last_index = int(picked[-1][0].rsplit(".", 1)[0].split("_", 1)[1])
        except (IndexError, ValueError):
            return False
        if last_index + 1 < expected:
            return False
    # Sizes came from the same directory entry — no second stat per file.
    return all(size >= MIN_VALID_OUTPUT_BYTES for _name, _mtime, size in picked)


def _window_hls_readiness(session: PreviewSession) -> Tuple[bool, bool, bool]:
    """(mux_ready, playlist_ready, segment_buffer_ready) from ONE directory scan.

    The three readiness questions share every input: the segment directory, the
    `window.m3u8` text and the `.mux_start` stamp. Answering them separately
    (what `preview_mux_ready` / `preview_playlist_ready` /
    `preview_segment_buffer_ready` did) read `window.m3u8` 4x, `.mux_start` 2x
    and scanned `window_hls/` 2x per `preview_session_mux_status` poll, which
    the panel repeats every 2 500 ms while a preview is open (measured
    2026-11-26, `tests/test_poll_cost_bounds.py`).
    """
    out_dir = _window_hls_dir(session)
    rows, _total = _scan_segments(out_dir)
    preferred = f"seg_000.{'m4s' if USE_FMP4 else 'ts'}"
    fallback = f"seg_000.{'ts' if USE_FMP4 else 'm4s'}"
    seg0_size = 0
    for name, _mtime, size in rows:
        if name == preferred:
            seg0_size = size
            break
        if name == fallback:
            seg0_size = size
    seg0_ready = seg0_size >= MIN_VALID_OUTPUT_BYTES
    # `_window_hls_seg0_matches_bounds` short-circuits on seg0: no seg0, no
    # stamp to compare, and playback cannot start either way.
    buffer_ready = False
    if seg0_ready:
        start = float(getattr(session, "window_hls_mux_start", 0.0) or 0)
        marker = _window_hls_mux_start_marker(session)
        if not marker.is_file():
            buffer_ready = start < 0.01
        else:
            try:
                stamped = float(marker.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                stamped = None
            buffer_ready = stamped is not None and abs(stamped - start) < 0.01
    playlist = _window_hls_playlist_path(session)
    mux_ready = False
    text: Optional[str] = None
    if playlist.is_file():
        try:
            text = playlist.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = None
    if text is not None:
        if "#EXT-X-ENDLIST" in text:
            mux_ready = True
        else:
            declared = sum(
                1 for line in text.splitlines() if line.strip().startswith("#EXTINF:")
            )
            if declared <= 0:
                mux_ready = seg0_ready
            else:
                mux_ready = _all_segments_done(rows, declared) or seg0_ready
    return mux_ready, buffer_ready, buffer_ready


def _window_hls_all_segments_done(
    session: PreviewSession,
    expected: Optional[int] = None,
) -> bool:
    """True when the muxed window has produced every contiguous segment up to *expected*.

    If *expected* is None we accept "all on-disk segments are non-empty" as done
    (handles the case where crop_end clamps the segment count below the playlist's
    declared target duration).
    """
    rows, _total = _scan_segments(_window_hls_dir(session))
    return _all_segments_done(rows, expected)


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
    *,
    rows: Optional[List[Tuple[str, float, int]]] = None,
    total: Optional[int] = None,
) -> None:
    """Evict LRU window-HLS segments when total cache exceeds budget (default 500 MB).

    ONE `os.scandir` pass (`_scan_segments`) instead of `glob` + a `Path.stat`
    per file: the previous shape measured 48.7 ms of pure stat on a 400-segment
    tier (vs 0.45 ms), and this runs from the playlist serve on every hls.js
    reload. The extension rule is unchanged — both `.ts` and `.m4s` count,
    because `USE_FMP4` is an env knob a box can flip mid-life, and the file that
    caused the 500 MB budget to never evict a byte was a `.ts`-only glob.
    """
    out_dir = _window_hls_dir(session)
    if not out_dir.is_dir():
        return
    if rows is None or total is None:
        rows, total = _scan_segments(out_dir)
    max_bytes = WINDOW_HLS_CACHE_MB * 1024 * 1024
    if total <= max_bytes or not rows:
        return
    # LRU by MTIME (the scan already sorted it): a seek remux reuses `seg_000…`,
    # so a leftover high index from the previous generation can be older than a
    # freshly written `seg_000`. No extra stat — the size came from the scan.
    for name, _mtime, size in rows:
        if total <= max_bytes:
            break
        try:
            (out_dir / name).unlink()
            total -= size
            logger.debug(
                "window-HLS evicted %s (%d bytes), cache now %d MB",
                name,
                size,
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
    # The scan already summed the sizes from the directory entries; the loop
    # this replaces listed the dir and then re-stat'd every file for its size.
    _rows, total = _scan_segments(_window_hls_dir(session))
    return total

def _is_youtube_window_hls_resource(upstream: str) -> bool:
    """True when *upstream* is a window HLS marker URL (resource_map entry)."""
    return bool(upstream) and upstream.startswith(WINDOW_HLS_MARKER)

def _register_youtube_window_hls_resources(
    session: PreviewSession, *, names: Optional[List[str]] = None
) -> None:
    """Register the window-playlist and window-seg-NNN resource IDs in session.resource_map.

    Called after the mux job finishes; safe to call repeatedly (overwrites are
    idempotent). Re-registration after a mux reset lets old segment URLs fall
    off the resource_map so stale client fetches 404.

    *names* lets the caller hand in a listing it already made — the playlist
    serve registers and then builds, and both used to walk the same directory,
    so the click path walked it twice for one answer. When it is supplied the
    caller owns the budget call too (it evicts from the same scan).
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
    if names is None:
        out_dir = _window_hls_dir(session)
        rows, total = _scan_segments(out_dir)
        names = _segment_names(rows)
    else:
        rows = total = None
    ext = ".m4s" if USE_FMP4 else ".ts"
    for name in names:
        try:
            idx = _segment_index(name)
        except (IndexError, ValueError):
            continue
        rid = f"{WINDOW_HLS_SEGMENT_RESOURCE_PREFIX}{idx:03d}"
        session.resource_map[rid] = f"{WINDOW_HLS_MARKER}seg_{idx:03d}{ext}"

    # The budget must run from the path that actually produces segments.
    # Measured 2026-11-05: _enforce_window_hls_cache_budget had no production
    # caller at all - the 500 MB cap was a guard nobody called, so the cache grew
    # until the OS cleaner noticed. Registration runs after every mux finish,
    # which is exactly the moment the cache grew. Not here when the caller
    # already scanned: it evicts from that same scan instead of walking again.
    if rows is not None:
        _enforce_window_hls_cache_budget(session, rows=rows, total=total)


def _register_and_build(
    session: PreviewSession, hd: bool = False
) -> bytes:
    """Register this tier's resources AND build its playlist from ONE scan.

    The playlist serve did both, in that order, and each walked the same
    directory: `_register_youtube_window_hls_resources` called
    `_window_hls_existing_segments` (a scan) and then
    `_build_youtube_window_hls_media_playlist` called it again. On a
    400-segment tier that was 2 x 400 `Path` objects and two directory walks for
    a listing that had not changed in between — measured 3.51 ms -> 2.58 ms.

    The BUILT BODY is memoised on the disk listing (`_PLAYLIST_CACHE`): hls.js
    reloads this playlist every few seconds and the answer is a pure function of
    (segment names + mtimes + sizes, USE_FMP4, ENDLIST-ness, session id), all of
    which the scan already returns. A mux writing one more segment changes the
    row set and therefore misses. Registration still runs on every serve — it is
    0.25 ms and skipping it could leave a cleared `resource_map` unrepaired.
    """
    out_dir = _window_hls_hd_dir(session) if hd else _window_hls_dir(session)
    rows, total = _scan_segments(out_dir)
    names = _segment_names(rows)
    if hd:
        _register_youtube_window_hls_hd_resources(session, names=names)
    else:
        _register_youtube_window_hls_resources(session, names=names)
    # Evict from the SAME scan: `_enforce_window_hls_cache_budget` re-walked the
    # directory that was just walked, once per tier registration.
    _enforce_window_hls_cache_budget(session, rows=rows, total=total)
    key = (
        session.session_id,
        hd,
        USE_FMP4,
        _window_hls_playlist_complete(session),
        tuple(rows),
    )
    with _PLAYLIST_CACHE_LOCK:
        cached = _PLAYLIST_CACHE.get(key)
    if cached is not None:
        return cached
    body = _build_youtube_window_hls_media_playlist(session, hd=hd, names=names)
    with _PLAYLIST_CACHE_LOCK:
        if len(_PLAYLIST_CACHE) >= _PLAYLIST_CACHE_MAX:
            _PLAYLIST_CACHE.clear()
        _PLAYLIST_CACHE[key] = body
    return body


_PLAYLIST_CACHE: dict = {}
_PLAYLIST_CACHE_LOCK = threading.Lock()
_PLAYLIST_CACHE_MAX = 32


def _register_youtube_window_hls_hd_resources(
    session: PreviewSession, *, names: Optional[List[str]] = None
) -> None:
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
    if names is None:
        rows, total = _scan_segments(_window_hls_hd_dir(session))
        names = _segment_names(rows)
    else:
        rows = total = None
    ext = ".m4s" if USE_FMP4 else ".ts"
    for name in names:
        try:
            idx = _segment_index(name)
        except (IndexError, ValueError):
            continue
        rid = f"{WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX}{idx:03d}"
        session.resource_map[rid] = f"{WINDOW_HLS_MARKER}hd/seg_{idx:03d}{ext}"

    # Same guard for the engaged tier - its cache lives in a separate dir and
    # would otherwise be exempt from the budget entirely.
    if rows is not None:
        _enforce_window_hls_cache_budget(session, rows=rows, total=total)


def _build_youtube_window_hls_media_playlist(
    session: PreviewSession, hd: bool = False, *, names: Optional[List[str]] = None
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
    if names is None:
        out_dir = _window_hls_hd_dir(session) if hd else _window_hls_dir(session)
        rows, _total = _scan_segments(out_dir)
        names = _segment_names(rows)
    rid_prefix = (
        WINDOW_HLS_HD_SEGMENT_RESOURCE_PREFIX if hd else WINDOW_HLS_SEGMENT_RESOURCE_PREFIX
    )
    init_rid = "window-hd-init" if hd else WINDOW_HLS_INIT_RESOURCE
    target_duration = max(int(WINDOW_HLS_SEGMENT_SEC) + 1, 5)
    if not names:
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
    for name in names:
        try:
            idx = _segment_index(name)
        except (IndexError, ValueError):
            continue
        rid = f"{rid_prefix}{idx:03d}"
        # The mapping is registered by `_register_youtube_window_hls*_resources`
        # (which knows the tier). Writing it here used to stamp the SMALL tier's
        # `seg_NNN` target onto the HD resource id too, so the map said
        # `window-hd-seg-002 -> seg_002.m4s` while the proxy resolved it to
        # `hd/seg_002.m4s` by prefix. Harmless only because the proxy ignores the
        # value — repoint the map at the right directory instead.
        session.resource_map.setdefault(
            rid, f"{WINDOW_HLS_MARKER}{'hd/' if hd else ''}{name}"
        )
        lines.append(f"#EXTINF:{duration:.3f},")
        lines.append(f"{base}{rid}")
    if _window_hls_playlist_complete(session):
        lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")
