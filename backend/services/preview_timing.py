"""Structured preview timing — logs to npm run dev / uvicorn console."""
from __future__ import annotations

import logging
import sys
import threading
from typing import Optional

logger = logging.getLogger("VOD.RIP.preview_timing")


def _safe_stdout_write(line: str) -> None:
    """Write a line to stdout in a way that survives non-UTF-8 consoles.

    On Windows the inherited console is typically cp1252, which cannot
    encode characters like the U+2192 arrow ("\u2192"). A bare ``print``
    raises ``UnicodeEncodeError`` and aborts the caller. Encode as UTF-8
    with replacement and write to the raw buffer, falling back to a
    lossy ``print`` if even that is unavailable.
    """
    try:
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write((line + "\n").encode("utf-8", "replace"))
            buf.flush()
            return
    except Exception:
        logger.debug("preview_timing: swallowed in a best-effort path", exc_info=True)
    try:
        print(line, flush=True)
    except Exception:
        # Last-resort: drop unencodable chars and retry.
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            logger.debug("preview_timing: swallowed in a best-effort path", exc_info=True)


def _platform_label(platform: str) -> str:
    p = (platform or "").strip()
    if not p:
        return "unknown"
    low = p.lower()
    if low == "youtube":
        return "YouTube"
    if low == "kick":
        return "Kick"
    if low == "twitch":
        return "Twitch"
    return p


# ── VOD warm misses (§58.3) ────────────────────────────────────────────────
#
# A channel-row expand that finds no warmable VOD entry is a SILENT miss: the
# gesture fires, no warm goes out, and the click later pays the cold resolve.
# Until this counter existed the only evidence was `session_created` returning at
# 313-328 ms instead of ~200 ms — which could equally mean "the warm was slow".
# The client reports each miss as a `vod_warm_miss` timing event; the population
# lives here so `/api/health` can answer "how often" on demand, the same rule §61
# applied to the playlist-body audit.
_VOD_WARM_MISS_LOCK = threading.Lock()
_VOD_WARM_MISSES = 0
_VOD_WARM_MISS_EMPTY_ROW = 0          # the row carried NO vodVideos yet
_VOD_WARM_MISS_NO_TWITCH_ENTRY = 0    # the row carried VODs, none warmable
_VOD_WARM_MISS_LAST_CHANNEL = ""


def note_vod_warm_miss(detail: str = "") -> None:
    """Count one expand that produced no warm. `detail` is the client's own
    `channel=<id> vod_videos=<n>` string; it decides which of the two causes the
    miss belongs to, and an unparseable detail still counts (a total that
    silently drops events is the defect this whole section is about)."""
    global _VOD_WARM_MISSES, _VOD_WARM_MISS_EMPTY_ROW, _VOD_WARM_MISS_NO_TWITCH_ENTRY
    global _VOD_WARM_MISS_LAST_CHANNEL
    vod_videos = None
    channel = ""
    for part in (detail or "").split():
        key, _, value = part.partition("=")
        if key == "vod_videos":
            try:
                vod_videos = int(value)
            except (TypeError, ValueError):
                vod_videos = None
        elif key == "channel":
            channel = value
    with _VOD_WARM_MISS_LOCK:
        _VOD_WARM_MISSES += 1
        if vod_videos == 0:
            _VOD_WARM_MISS_EMPTY_ROW += 1
        elif vod_videos is not None:
            _VOD_WARM_MISS_NO_TWITCH_ENTRY += 1
        if channel:
            _VOD_WARM_MISS_LAST_CHANNEL = channel


def vod_warm_miss_counters() -> dict:
    """Snapshot for `/api/health`. Reads the counters, never resets them."""
    with _VOD_WARM_MISS_LOCK:
        return {
            "vod_warm_misses": _VOD_WARM_MISSES,
            "vod_warm_misses_empty_row": _VOD_WARM_MISS_EMPTY_ROW,
            "vod_warm_misses_no_twitch_entry": _VOD_WARM_MISS_NO_TWITCH_ENTRY,
            "vod_warm_misses_last_channel": _VOD_WARM_MISS_LAST_CHANNEL,
        }


def __reset_vod_warm_misses_for_tests() -> None:
    global _VOD_WARM_MISSES, _VOD_WARM_MISS_EMPTY_ROW, _VOD_WARM_MISS_NO_TWITCH_ENTRY
    global _VOD_WARM_MISS_LAST_CHANNEL
    with _VOD_WARM_MISS_LOCK:
        _VOD_WARM_MISSES = 0
        _VOD_WARM_MISS_EMPTY_ROW = 0
        _VOD_WARM_MISS_NO_TWITCH_ENTRY = 0
        _VOD_WARM_MISS_LAST_CHANNEL = ""


def log_preview_timing(
    *,
    platform: str,
    surface: str,
    event: str,
    open_ms: Optional[float] = None,
    seek_ms: Optional[float] = None,
    session_id: str = "",
    server_ms: Optional[float] = None,
    detail: str = "",
) -> None:
    """One grep-friendly line per milestone (dev console)."""
    parts = [
        "PREVIEW_TIMING",
        f"platform={_platform_label(platform)}",
        f"surface={surface or 'main'}",
        f"event={event}",
    ]
    if open_ms is not None:
        parts.append(f"open_ms={open_ms:.0f}")
    if seek_ms is not None:
        parts.append(f"seek_ms={seek_ms:.0f}")
    if server_ms is not None:
        parts.append(f"server_ms={server_ms:.0f}")
    sid = (session_id or "")[:8]
    if sid:
        parts.append(f"sid={sid}")
    if detail:
        parts.append(detail)
    if (event or "").strip().lower() == "vod_warm_miss":
        note_vod_warm_miss(detail)
    line = " ".join(parts)
    logger.info(line)
    # Mirror to inherited stdout ONLY when the logger will not emit. The mirror
    # existed because a uvicorn dev config swallowed child loggers, but with
    # run.py's config the logger DOES emit, so every timing event was written
    # twice into the same dev log - measured 2026-11-05: of 184 `(sid, fp)` keys
    # in `tmp/vodrip-devall-api.log`, 143 "duplicate" upstream_playlist fetches
    # were this double write, and only 8 were real (all at the 2 s live TTL).
    # A measurement surface that duplicates itself corrupts every census taken
    # from it, and it costs an extra flush per served fragment (PS20).
    if not logger.isEnabledFor(logging.INFO):
        _safe_stdout_write(line)



def log_server_session_created(
    session,
    *,
    resolve_ms: float,
) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="session_created",
        server_ms=resolve_ms,
        session_id=getattr(session, "session_id", ""),
        detail=f"kind={getattr(session, 'kind', '?')} dash_window={getattr(session, 'dash_window_hls', False)}",
    )


def log_server_seg0_ready(session, *, since_create_ms: float) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="seg0_ready",
        server_ms=since_create_ms,
        session_id=getattr(session, "session_id", ""),
    )


def log_server_seek_seg0(session, *, since_seek_ms: float, position_sec: float) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="seek_seg0_ready",
        server_ms=since_seek_ms,
        session_id=getattr(session, "session_id", ""),
        detail=f"pos={position_sec:.1f}s",
    )


assert _platform_label("youtube") == "YouTube"
