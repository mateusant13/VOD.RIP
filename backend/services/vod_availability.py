"""The upstream-gone verdict for a VOD, persisted so a click stops re-learning it.

THE DEFECT THIS CLOSES (measured 2026-11-10): `videos` held 20 613 rows and its
`status` was the constant 'known' -- nothing ever recorded that upstream had
removed a VOD. Twitch VOD 2883275549 was still listed and still clickable; the
click paid 9.0 s of resolve (24.8 s with the capped boot) only to be told
`TwitchVodUnavailable`. 5 795 Twitch rows carry no archive_path and 4 243 of
those started before Twitch's ~60-day retention, so the class is large, not a
single dead row.

THE SHAPE: two nullable columns on the same row (vod_unavailable_at,
vod_unavailable_reason, migration in archive_db._ensure_vod_unavailable_columns),
written where the resolver LEARNS the verdict and read before the resolve begins.
Same discipline as captions_unavailable_at: the DB stores the stamp, the caller
owns the freshness window, and the verdict is RELEASABLE -- a successful resolve
clears it, so a marker can never outlive its cause.

WHY A TTL AND NOT "PERMANENT": a 403 from a CDN, an account-level restriction or
a transient upstream fault is indistinguishable from expiry on one sample. A
permanent marker would hide a playable VOD forever; a 24 h window costs one
re-resolve a day on a genuinely dead row -- cheaper than one wrong permanent
refusal, and bounded for its own sake.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# How long a proved verdict is trusted. One day: an expired VOD is re-checked
# once a day (one resolve, ~9 s) instead of on every click (~9 s each).
FRESH_S = 86400.0

# What the click is told when the row carries a verdict but the resolver's own
# message was not stored (pre-marker rows, or a write that lost its reason).
_DEFAULT_REASON = "This video is gone upstream (removed, expired or restricted)."


def identity(url: str) -> Optional[tuple[str, str]]:
    """(platform, video_id) for a VOD/VOD-shaped URL, or None for other shapes.

    Reuses the ONE URL→ids regex set the preview clip path already uses, so a
    second parser cannot disagree with it about what a URL points at. A Twitch
    clip URL has no entry there and is deliberately not covered: clips are not
    subject to the retention window this verdict exists for."""
    try:
        from services.instant_preview import _opened_ids

        return _opened_ids(url or "")
    except Exception:  # noqa: BLE001 - a lookup miss must never block a click
        logger.debug("vod_availability: identity lookup failed url=%s", (url or "")[:100], exc_info=True)
        return None


def fresh_verdict(url: str) -> Optional[str]:
    """The stored reason when this URL is under a FRESH gone-verdict, else None.

    One SELECT on the videos primary key. Every failure path (no row, no DB, an
    unparseable stamp) answers None: the click then takes the normal resolve
    path, which is exactly today's behaviour."""
    ids = identity(url)
    if ids is None:
        return None
    platform, video_id = ids
    try:
        from services import archive_db

        stored = archive_db.vod_unavailable(platform, video_id)
    except Exception:  # noqa: BLE001
        logger.debug("vod_availability: marker read failed %s/%s", platform, video_id, exc_info=True)
        return None
    if stored is None:
        return None
    at, reason = stored
    if not at:
        return None
    try:
        stamped = datetime.fromisoformat(at)
    except ValueError:
        return None
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamped).total_seconds()
    if age >= FRESH_S:
        return None
    return reason or _DEFAULT_REASON


def is_terminal_gone(exc: BaseException, url: str) -> bool:
    """True when this exception means upstream no longer serves the video.

    The classification is the SAME one the preview route already applies to pick
    its status code (404 = terminal, 503 = the transient bot gate), reached
    through the same helpers, so a verdict can never disagree with the answer
    the user was given. A gate freeze, a 429 run, a timeout and a network blip
    all answer False and are never remembered."""
    try:
        from services.twitch_gql_service import TwitchVodUnavailable

        if isinstance(exc, TwitchVodUnavailable):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from services.kick_api_service import KickNotFound

        if isinstance(exc, KickNotFound):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        # PURE message classification, no structured-playability probe: this runs
        # on a resolve thread that already failed, and a network lookup there
        # both delays the failure and (measured in the test slice) can hang on a
        # throttled box. 404 is the whole "removed / private / unavailable"
        # family; anything else (500/503/403 gates) is not a gone-verdict.
        from services.youtube_diag import youtube_http_status

        return youtube_http_status(exc) == 404
    except Exception:  # noqa: BLE001 - an unclassifiable failure is not terminal
        return False


def remember_gone(url: str, reason: str) -> None:
    """Persist the verdict. Call ONLY after a resolver raised a TERMINAL error
    for this row (TwitchVodUnavailable / KickVideoUnavailable / KickNotFound)."""
    ids = identity(url)
    if ids is None:
        return
    platform, video_id = ids
    try:
        from services import archive_db

        archive_db.mark_vod_unavailable(platform, video_id, reason or _DEFAULT_REASON)
        logger.info("vod_availability: marked %s/%s gone: %s", platform, video_id, (reason or "")[:200])
    except Exception:  # noqa: BLE001 - a failed write must never fail the request
        logger.debug("vod_availability: marker write failed %s/%s", platform, video_id, exc_info=True)


def forget(url: str) -> None:
    """Clear the verdict after a resolve that DID produce a session."""
    ids = identity(url)
    if ids is None:
        return
    platform, video_id = ids
    try:
        from services import archive_db

        archive_db.clear_vod_unavailable(platform, video_id)
    except Exception:  # noqa: BLE001
        logger.debug("vod_availability: marker clear failed %s/%s", platform, video_id, exc_info=True)
