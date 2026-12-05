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
import re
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
    """(platform, media_id) for a VOD/clip URL, or None for other shapes.

    Reuses the ONE URL→ids regex set the preview clip path already uses, so a
    second parser cannot disagree with it about what a URL points at.

    CLIPS ARE COVERED TOO (measured 2026-11-15). The docstring used to say a
    clip had no entry "deliberately: clips are not subject to the retention
    window this verdict exists for" — but a DELETED clip is exactly the case
    that motivated the terminal rule: Twitch raises a bare
    `RuntimeError("Twitch clip not found: <slug>")`, which classified as a
    transient 500, so the session parked as `kind=hls` with no upstream master
    and every later `master.m3u8` answered 503 "retry" FOREVER for a clip that
    will never come back. A clip is immutable, so its verdict is even safer to
    remember than a VOD's.

    `_opened_ids` returns None for every clip shape (it only knows the three
    VOD regexes), which is why `remember_gone` silently did nothing for them —
    verified by execution: it made zero `mark_vod_unavailable` calls. The clip
    id is the SLUG (`clip_01M…`, `GrotesqueCr`), which is unique per clip on
    its platform, so it keys the verdict exactly like a VOD id does.
    """
    try:
        from services.instant_preview import _opened_ids

        ids = _opened_ids(url or "")
        if ids is not None:
            return ids
    except Exception:  # noqa: BLE001 - a lookup miss must never block a click
        logger.debug("vod_availability: identity lookup failed url=%s", (url or "")[:100], exc_info=True)
        return None
    return _clip_identity(url or "")


# The slug of a clip on each platform. Same shapes `ytdlp_download.is_clip_url`
# accepts, kept here as the ONE place that turns them into a storage key.
_CLIP_PATTERNS = (
    ("twitch", re.compile(r"https?://(?:www\.|m\.)?(?:clips\.twitch\.tv|twitch\.tv/[^/?#]+/clip)/([A-Za-z0-9_-]+)", re.I)),
    ("kick", re.compile(r"https?://(?:www\.)?kick\.com/[^/?#]+/clips/([A-Za-z0-9_-]+)", re.I)),
    ("kick", re.compile(r"https?://(?:www\.)?kick\.com/[^/?#]+[^#]*[?&]clip=([A-Za-z0-9_-]+)", re.I)),
)

# The Kick VOD shape the CLIENT actually sends: `kick.com/<slug>?video=<uuid>`.
# `_opened_ids`' `_KICK_VOD_RE` only knows `kick.com/videos/<uuid>` and
# `kick.com/<slug>/videos/<uuid>`, so this shape answered None and reached
# neither the gone-verdict nor the clip path — a dead Kick VOD therefore never
# got remembered as gone. Measured 2026-11-15 (execution, not inspection).
_KICK_QUERY_VOD_RE = re.compile(
    r"kick\.com/[^/?#]+[^#]*[?&]video=([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})",
    re.I,
)

# Kick's extractor names a definitive per-video upstream 404. Unlike Twitch's
# ambiguous null-clip response, this is not a throttling shape: the extractor
# says NOT_FOUND for this exact media id.
_KICK_VOD_NOT_FOUND_RE = re.compile(
    r"\[kick:vod\]\s+[0-9a-f-]+:\s*not_found:\s*requested resource not found",
    re.I,
)


def _clip_identity(url: str) -> Optional[tuple[str, str]]:
    """(platform, media_id) for a clip URL, or None when the URL is not a clip."""
    for platform, pattern in _CLIP_PATTERNS:
        m = pattern.search(url)
        if m:
            return platform, m.group(1)
    m = _KICK_QUERY_VOD_RE.search(url)
    if m:
        return "kick", m.group(1)
    return None


def _fresh_reason(at: object, reason: object) -> Optional[str]:
    """The reason only while its stamp is inside the releasable TTL."""
    if not at:
        return None
    try:
        stamped = datetime.fromisoformat(str(at))
    except ValueError:
        return None
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamped).total_seconds()
    if age >= FRESH_S:
        return None
    return str(reason) if reason else _DEFAULT_REASON


def fresh_verdict(url: str) -> Optional[str]:
    """The stored reason when this URL is under a FRESH gone-verdict, else None."""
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
    return _fresh_reason(stored[0], stored[1])


def fresh_verdict_many(urls: list[str]) -> dict[str, str]:
    """Fresh verdicts for many URLs with one bounded bulk read.

    Instant-preview enumerates up to eight rows per platform per channel; one
    SELECT per row would multiply a background pass into hundreds of archive.db
    reads. Keys are still exact `(platform, video_id)` identities, so this is a
    batch read of the same verdicts, not a looser matching rule.
    """
    key_by_url: dict[str, tuple[str, str]] = {}
    keys: list[tuple[str, str]] = []
    for url in urls or []:
        ids = identity(url or "")
        if ids is None:
            continue
        key_by_url[str(url)] = ids
        if ids not in keys:
            keys.append(ids)
    if not keys:
        return {}
    try:
        from services import archive_db

        stored = archive_db.vod_unavailable_many(keys)
    except Exception:  # noqa: BLE001
        logger.debug("vod_availability: bulk marker read failed", exc_info=True)
        return {}
    out: dict[str, str] = {}
    for url, ids in key_by_url.items():
        row = stored.get(ids)
        if not row:
            continue
        reason = _fresh_reason(row[0], row[1])
        if reason is not None:
            out[url] = reason
    return out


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
    except Exception:  # noqa: BLE001 - impl-gate: allow-SUPPRESS-BROAD-EXCEPT — optional resolver class may be absent during partial imports
        pass
    try:
        from services.kick_api_service import KickNotFound

        if isinstance(exc, KickNotFound):
            return True
    except Exception:  # noqa: BLE001 - impl-gate: allow-SUPPRESS-BROAD-EXCEPT — optional resolver class may be absent during partial imports
        pass
    try:
        ids = identity(url or "")
    except Exception:  # noqa: BLE001
        ids = None
    if ids is not None and ids[0] == "kick" and _KICK_VOD_NOT_FOUND_RE.search(str(exc)):
        return True
    # A TWITCH NOT-FOUND MESSAGE IS NOT PROOF THAT THE MEDIA IS DELETED
    # (measured 2026-11-15, twice in one hour, in opposite directions).
    #
    # Twitch answers the SAME shape - `{"clip": null}` with HTTP 200 and no
    # `errors` - when it is BLOCKING the requesting IP as when the clip is
    # genuinely gone, and yt-dlp says "This clip is no longer available" for the
    # identical condition. The first version of this branch read both as
    # terminal, so one throttled resolve wrote `videos.vod_unavailable_at` and
    # the product answered 404 for a clip that answered 200 on its own page
    # minutes later. Measured scope: EVERY clip on this box, including three the
    # falsifier had proved PLAYABLE twenty minutes earlier, answered null on the
    # same call. There is no code path that clears a wrong verdict, so the cost
    # of guessing wrong is permanent.
    #
    # The two conditions are indistinguishable from the resolve alone, so the
    # resolve is not allowed to write the permanent verdict: an ambiguous
    # not-found is the TRANSIENT it may be. A genuinely deleted clip then costs
    # one retry per click, which is the cheaper of the two failures.
    #
    # NO NETWORK PROBE HERE, deliberately: this runs on a resolve thread that
    # already failed, and the note on `youtube_http_status` below records that a
    # lookup on that thread can hang on a throttled box.
    try:
        # PURE message classification, no structured-playability probe: this runs
        # on a resolve thread that already failed, and a network lookup there
        # both delays the failure and (measured in the test slice) can hang on a
        # throttled box. 404 is the whole "removed / private / unavailable"
        # family, and 403 is the age/membership gate — see below.
        from services.youtube_diag import youtube_http_status

        return youtube_http_status(exc) == 404
    except Exception:  # noqa: BLE001 - an unclassifiable failure is not terminal
        return False


def is_age_gated(exc: BaseException, url: str) -> bool:
    """True when YouTube refused this video ONLY because no age-verified
    session was presented.

    A THIRD CLASS, and it is neither "gone" nor "retry". MEASURED 2026-11-14 on
    this box: video 9Lf_n7Lc5O8 answered `Sign in to confirm your age` to
    yt-dlp in 2.5 s while `/api/preview/session` kept answering
    `resolving=true` for the full 15 s first-output ceiling and then failed with
    the generic `PreviewNoOutput` — the row was never marked, so every warm pass
    and every click re-burned the whole chain forever. `youtube_http_status`
    already classifies this text as 403 (`age_gate`), but `is_terminal_gone`
    only accepts 404, so the verdict was dropped on the floor.

    It must NOT be remembered as "gone": the video is public and playable the
    moment an age-verified session exists. It is remembered under its OWN
    verdict so the click stops paying a 15 s resolve to learn a fact the
    resolver already knew, and the UI can say "sign in" instead of "unavailable".
    A successful resolve clears it exactly like the gone marker (one releasable
    stamp, same 24 h window) because a rejected session can be re-captured.
    """
    try:
        from services.youtube_diag import is_age_gate_error

        return bool(is_age_gate_error(exc))
    except Exception:  # noqa: BLE001 - an unclassifiable failure is not age-gated
        return False


def verdict_status(reason: str) -> int:
    """The HTTP status for a stored verdict's own text.

    A stored verdict is RELEASABLE and its text is the resolver's own message,
    so the kind is recoverable from it — no second column, no second truth.
    403 = needs a signed-in age-verified account (retrying cannot help, and the
    UI must say "sign in"); 404 = gone. Both are terminal to the client's retry
    loop, so the only cost of getting this right is a truthful label.
    """
    try:
        from services.youtube_diag import is_age_gate_error

        if is_age_gate_error(RuntimeError(reason or "")):
            return 403
    except Exception:  # noqa: BLE001 - impl-gate: allow-SUPPRESS-BROAD-EXCEPT — an unclassifiable reason keeps the default gone status
        pass
    return 404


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
