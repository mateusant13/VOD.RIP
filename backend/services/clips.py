"""Durable clip markers for the moment detector's strongest prior.

One row per published clip, keyed on ``(platform, clip_id)``. The caller hands
in the payload an EXISTING clip fetcher already produced — the Twitch record
route enriches it through ``services.twitch_gql_service.get_clip_info_sync`` —
so this module never opens a second HTTP client and never guesses metadata.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

_PLATFORMS = frozenset({"twitch", "kick", "youtube"})


def ingest(platform: str, video_id: str, info: Mapping[str, Any]) -> int:
    """Upsert one clip at its START in the source VOD; one row per clip id.

    Twitch's ``videoOffsetSeconds`` — and the record route's history
    ``offset_sec`` — is the END of the published clip, so the stored start is
    ``offset_sec - duration_sec``. A missing offset is refused: defaulting it
    to zero would claim a real clip happened at the beginning of the VOD.
    """
    p = str(platform or "").lower()
    if p not in _PLATFORMS:
        raise ValueError(f"unsupported clip platform: {platform!r}")
    vid = str(video_id or "").strip()
    if not vid:
        raise ValueError("video_id is required to store a clip marker")
    clip_id = str(info.get("id") or info.get("clip_id") or "").strip()
    if not clip_id:
        raise ValueError("clip_id is required to store a clip marker")
    raw_offset = info.get("offset_sec")
    if raw_offset is None:
        raise ValueError("offset_sec is required to store a clip marker")
    try:
        end = float(raw_offset)
    except (TypeError, ValueError) as exc:
        raise ValueError("offset_sec must be a number") from exc
    if not math.isfinite(end) or end < 0:
        raise ValueError("offset_sec must be a non-negative number")
    raw_duration = info.get("duration_sec") or info.get("duration")
    duration = None
    if raw_duration is not None:
        duration = float(raw_duration)
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("duration_sec must be a non-negative number")
    start = max(0.0, end - (duration or 0.0))

    from services import archive_db as db

    db.execute(
        "INSERT INTO clips "
        "(platform, video_id, clip_id, offset_sec, duration_sec, title, url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(platform, clip_id) DO UPDATE SET "
        "video_id=excluded.video_id, offset_sec=excluded.offset_sec, "
        "duration_sec=excluded.duration_sec, title=excluded.title, url=excluded.url",
        (
            p,
            vid,
            clip_id,
            start,
            duration,
            str(info["title"]) if info.get("title") else None,
            str(info["url"]) if info.get("url") else None,
        ),
    )
    return 1
