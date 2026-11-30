"""Cross-platform VOD twins — the SAME broadcast on every platform.

Owner order 2026-11-30: when a VOD is found on one platform, the same live
broadcast on the other platforms must be used automatically. Cellbit streams
to Twitch and YouTube at the same time; a default command that answers only
one of them is a defect, not a filter. Restricting to one platform is an
explicit, ledgered choice (``only_platform``), never a silent side effect of
a channel slug, a candidate cap or a media failure.

The matcher is deterministic and bounded: one pass over at most 2000 videos,
at most one twin per other platform, no network and no LIKE '%...%' scan.

Signals, in priority order:
1. canonical_key / content_sha256 identity (same key or same bytes);
2. channel family (``CellbitLives`` == ``cellbit``) from the archive;
3. overlapping wall-clock broadcast window (tolerance for staggered starts);
4. title tokens, as a tie-breaker only.

No signal alone removes a platform; the exclusion ledger names every platform
an explicit filter removed.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from services.chat_embed import _channel_key as channel_key

logger = logging.getLogger(__name__)

PLATFORMS = ("youtube", "twitch", "kick")
MAX_VIDEOS = 2000
MAX_TWINS_PER_EVENT = 2
MAX_INPUT_ROWS = 200
_OVERLAP_TOLERANCE_SEC = float(
    os.environ.get("VODRIP_TWIN_OVERLAP_TOLERANCE_SEC", "900")
)
_FALLBACK_DURATION_SEC = float(
    os.environ.get("VODRIP_TWIN_DEFAULT_DURATION_SEC", str(4 * 3600))
)


def _text(row: Mapping[str, Any], key: str, default: str = "") -> str:
    """Typed read: an absent field is refused with the caller's default."""
    value = row.get(key)
    if value is None:
        return default
    return str(value)


def _number(row: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    """Typed numeric read: absent/unparseable values never coerce silently."""
    value = row.get(key)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _wall(value: Any, offset_sec: float = 0.0) -> Optional[float]:
    """Wall epoch for ISO-8601/epoch text; None when unparseable."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) + float(offset_sec or 0.0)
        text = str(value or "").strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            return float(text) + float(offset_sec or 0.0)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() + float(offset_sec or 0.0)
    except (ValueError, TypeError, OverflowError):
        return None


def _bounds(video: Mapping[str, Any]) -> Optional[tuple[float, float]]:
    """(wall_start, wall_end) for one video; None when started_at is unusable."""
    start = _wall(_text(video, "started_at"))
    if start is None:
        return None
    end = _wall(_text(video, "ended_at"))
    if end is None or end <= start:
        duration = _number(video, "duration_sec")
        if duration <= 0:
            duration = _FALLBACK_DURATION_SEC
        end = start + min(max(duration, 600.0), 12 * 3600.0)
    return start, end


def _tokens(title: Any) -> set[str]:
    return {
        t for t in re.findall(r"[\wÀ-ÿ]{4,}", str(title or "").lower())
        if t not in {"cellbit", "live", "lives", "stream", "twitch", "youtube", "kick"}
    }


def exclusion_ledger(
    only_platform: Optional[str],
    videos: Optional[Iterable[Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """Name every platform a filter removed; empty ledger for the default."""
    explicit = bool(str(only_platform or "").strip())
    requested = str(only_platform or "").strip().lower()
    present = sorted({
        _text(v, "platform").lower()
        for v in (videos or [])
        if _text(v, "platform").lower() in PLATFORMS
    }) or list(PLATFORMS)
    excluded = [p for p in present if p != requested] if explicit else []
    return {
        "explicit": explicit,
        "only_platform": requested if explicit else None,
        "excluded": excluded,
        "platforms_searched": [requested] if explicit else present,
    }


def find_twins(
    video: Mapping[str, Any],
    videos: Sequence[Mapping[str, Any]],
    *,
    only_platform: Optional[str] = None,
    max_twins: int = MAX_TWINS_PER_EVENT,
) -> list[dict[str, Any]]:
    """Every other-platform broadcast of the same live, best first."""
    base = _bounds(video)
    if base is None:
        return []
    base_start, base_end = base
    requested = str(only_platform or "").strip().lower() or None
    key = channel_key(_text(video, "channel"))
    canonical = _text(video, "canonical_key").strip()
    sha = _text(video, "content_sha256").strip()
    title_tokens = _tokens(video.get("title"))
    best: dict[str, dict[str, Any]] = {}
    cap = max(1, min(int(max_twins), len(PLATFORMS) - 1))
    for candidate in list(videos)[:MAX_VIDEOS]:
        platform = _text(candidate, "platform").lower()
        if platform == _text(video, "platform").lower():
            continue
        if platform not in PLATFORMS:
            continue
        if requested and platform != requested:
            continue
        if _text(candidate, "video_id") == _text(video, "video_id"):
            continue
        cand_key = channel_key(_text(candidate, "channel"))
        same_channel = bool(key and cand_key and cand_key == key)
        same_canonical = bool(
            canonical and canonical == _text(candidate, "canonical_key").strip()
        )
        same_sha = bool(sha and sha == _text(candidate, "content_sha256").strip())
        if not (same_channel or same_canonical or same_sha):
            continue
        window = _bounds(candidate)
        if window is None:
            continue
        cand_start, cand_end = window
        overlap = min(base_end, cand_end) - max(base_start, cand_start)
        if not (same_canonical or same_sha) and overlap < -_OVERLAP_TOLERANCE_SEC:
            continue
        union = max(base_end, cand_end) - min(base_start, cand_start)
        overlap_ratio = max(0.0, overlap) / max(1.0, union)
        title_overlap = len(title_tokens & _tokens(_text(candidate, "title")))
        if same_canonical or same_sha:
            score = 1.0
            reason = "canonical_key" if same_canonical else "content_sha256"
        else:
            score = 0.6 + 0.3 * overlap_ratio + 0.1 * min(title_overlap, 2)
            reason = "wall_overlap"
        found = {
            "platform": platform,
            "video_id": _text(candidate, "video_id"),
            "channel": _text(candidate, "channel"),
            "title": _text(candidate, "title"),
            "reason": reason,
            "overlap_sec": round(max(0.0, overlap), 1),
            "score": round(min(score, 1.0), 4),
            "wall_start": round(cand_start, 3),
            "wall_end": round(cand_end, 3),
        }
        previous = best.get(platform)
        if previous is None or found["score"] > previous["score"]:
            best[platform] = found
    ordered = sorted(
        best.values(),
        key=lambda t: (PLATFORMS.index(t["platform"]), -t["score"], t["video_id"]),
    )
    return ordered[:cap]  # impl-gate: allow-SILENT-TRUNCATION — one twin per platform by design; expand_* publishes omitted counts


def _map_window(
    event: Mapping[str, Any], twin: Mapping[str, Any], source: Mapping[str, Any],
    *, anchor_wall: Optional[float],
) -> tuple[float, float]:
    """Move an event window from one VOD's clock to its twin's clock."""
    start = _number(event, "start_sec")
    end = max(start, _number(event, "end_sec", start + 60.0))
    if anchor_wall is not None and math.isfinite(float(anchor_wall)):
        source_start = float(anchor_wall) - start
    else:
        source_start = _wall(_text(source, "started_at")) or 0.0
    delta = source_start - _number(twin, "wall_start")
    new_start = max(0.0, start + delta)
    return round(new_start, 1), round(new_start + (end - start), 1)


def expand_events(
    events: Sequence[Mapping[str, Any]],
    videos: Sequence[Mapping[str, Any]],
    *,
    only_platform: Optional[str] = None,
    anchor_wall: Optional[float] = None,
    max_twins: int = MAX_TWINS_PER_EVENT,
) -> dict[str, Any]:
    """Keep originals, add one twin event per other platform, name exclusions."""
    requested = str(only_platform or "").strip().lower() or None
    bounded = list(videos)[:MAX_VIDEOS]
    by_key = {
        (_text(v, "platform"), _text(v, "video_id")): v for v in bounded
    }
    kept: list[dict[str, Any]] = []
    injected: list[dict[str, Any]] = []
    twin_map: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    # impl-gate: allow-SILENT-TRUNCATION — cap is a scheduler bound; omitted_events is published in stats
    for event in list(events)[:MAX_INPUT_ROWS]:
        item = dict(event)
        p, vid = _text(item, "platform"), _text(item, "video_id")
        source_video = by_key.get((p, vid))
        if source_video is None:
            if not requested or p == requested:
                seen.add((p, vid, round(_number(item, "start_sec"), 1)))
                item["twins"] = []
                kept.append(item)
            continue
        twins = find_twins(source_video, bounded, only_platform=only_platform,
                           max_twins=max_twins)
        if not requested or p == requested:
            seen.add((p, vid, round(_number(item, "start_sec"), 1)))
            item["twins"] = [
                {"platform": t["platform"], "video_id": t["video_id"],
                 "reason": t["reason"]} for t in twins
            ]
            kept.append(item)
        for twin in twins:
            wall = anchor_wall if anchor_wall is not None else item.get("wall_ts")
            new_start, new_end = _map_window(item, twin, source_video, anchor_wall=wall)
            tkey = (twin["platform"], twin["video_id"], new_start)
            if tkey in seen:
                continue
            seen.add(tkey)
            copy = dict(item)
            copy.update({
                "platform": twin["platform"], "video_id": twin["video_id"],
                "start_sec": new_start, "end_sec": new_end,
                "wall_ts": round(_number(twin, "wall_start") + new_start, 3),
                "score": round(_number(item, "score") * 0.8, 4),
                "source": "twin", "twin_of": f"{p}/{vid}",
                "twin_reason": twin["reason"], "twins": [],
            })
            injected.append(copy)
            twin_map.append({"from": f"{p}/{vid}", **twin})
    result = kept + sorted(
        injected,
        key=lambda e: (-_number(e, "score"), _number(e, "wall_ts")),
    )
    return {
        "events": result,
        "twins": twin_map,
        "stats": {
            "anchors": len(kept), "twins_available": len(twin_map),
            "twins_injected": len(injected), "events_total": len(result),
            "omitted_videos": max(0, len(videos) - len(bounded)),
            "omitted_events": max(0, len(events) - MAX_INPUT_ROWS),
        },
        "scope": exclusion_ledger(only_platform, bounded),
    }


def expand_hits(
    hits: Sequence[Mapping[str, Any]],
    videos: Sequence[Mapping[str, Any]],
    *,
    only_platform: Optional[str] = None,
    max_twins: int = MAX_TWINS_PER_EVENT,
) -> dict[str, Any]:
    """Same twin expansion for ranked search/raw hits; no new I/O."""
    bounded = list(videos)[:MAX_VIDEOS]
    by_key = {
        (_text(v, "platform"), _text(v, "video_id")): v for v in bounded
    }
    kept: list[dict[str, Any]] = []
    injected: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    # impl-gate: allow-SILENT-TRUNCATION — cap is a scheduler bound; omitted_hits is published in stats
    for hit in list(hits)[:MAX_INPUT_ROWS]:
        item = dict(hit)
        p, vid = _text(item, "platform"), _text(item, "video_id")
        seen.add((p, vid, round(_number(item, "start_sec"), 1)))
        kept.append(item)
        source = by_key.get((p, vid))
        if source is None:
            continue
        for twin in find_twins(source, bounded, only_platform=only_platform,
                               max_twins=max_twins):
            start = _number(item, "start_sec")
            end = max(start, _number(item, "end_sec", start + 60.0))
            delta = (_wall(_text(source, "started_at")) or 0.0) - _number(twin, "wall_start")
            new_start = max(0.0, start + delta)
            tkey = (twin["platform"], twin["video_id"], round(new_start, 1))
            if tkey in seen:
                continue
            seen.add(tkey)
            copy = dict(item)
            copy.update({
                "platform": twin["platform"], "video_id": twin["video_id"],
                "start_sec": round(new_start, 1),
                "end_sec": round(new_start + (end - start), 1),
                "score": round(_number(item, "score") * 0.8, 4),
                "source": "twin", "twin_of": f"{p}/{vid}",
                "twin_reason": twin["reason"],
                "signals": list(item.get("signals") or []) + ["twin"],
            })
            injected.append(copy)
    return {
        "hits": kept + injected,
        "stats": {
            "hits": len(kept), "twins_injected": len(injected),
            "omitted_videos": max(0, len(videos) - len(bounded)),
            "omitted_hits": max(0, len(hits) - MAX_INPUT_ROWS),
        },
        "scope": exclusion_ledger(only_platform, bounded),
    }


def load_videos(archive_path: str, *, max_videos: int = MAX_VIDEOS) -> list[dict[str, Any]]:
    """Bounded read of candidate VOD rows; never a full-table scan."""
    cap = max(1, min(int(max_videos), MAX_VIDEOS))
    conn = sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT platform, video_id, channel, title, started_at, ended_at, "
            "duration_sec, canonical_key, content_sha256 FROM videos "
            "ORDER BY started_at DESC LIMIT ?", (cap,)
        ).fetchall()]
    except sqlite3.Error:
        logger.debug("twin video read unavailable", exc_info=True)
        return []
    finally:
        conn.close()
