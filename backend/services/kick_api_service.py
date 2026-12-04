"""Fast Kick.com metadata via public JSON API + curl_cffi (no browser).

Used for channel lists, VOD browse rows, preview stream resolution, and
Kick VOD downloads (curl_cffi + HLS).

Endpoints used:
  GET /api/v2/channels/{slug}/videos  — channel VOD list (~1-2s)
  GET /api/v1/video/{uuid}              — single VOD metadata + m3u8 (~0.5s)
  GET /api/v2/channels/{slug}           — channel metadata (~1s)
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

from services.channel_cache import ChannelCache
from services import kick_gate, rl_counter
from services.rate_budget import MAX_AUTO_WAIT_S, acquire, note_limit
from services.kick_models import (
    KickChannel,
    KickVideo,
    canonical_kick_clip_url,
    extract_clip_id,
    extract_slug,
    extract_vod_id,
    format_duration,
)
from services.ytdlp_service import is_clip_url

# A clip is immutable: the hover warm, the click resolve and the background
# duration fill all ask for the SAME /api/v2/clips/{id} answer. Measured
# 2026-11-23 on a real saved clip: 415 ms cold resolve, 604 ms for the
# duration kickoff's second fetch, 45 ms for a repeat click with no memo.
# One bounded, TTL'd entry per clip id (the preview resolve cache's 1 h
# window) makes all three hops read one answer.
_CLIP_INFO_TTL_SEC = 3600.0
_clip_info_cache = ChannelCache(default_ttl_sec=_CLIP_INFO_TTL_SEC, max_entries=256)

logger = logging.getLogger(__name__)

# Depth ceilings for the channel-list endpoints. Both v2 list endpoints are
# single-shot (one response, no cursor): the service truncates the parsed
# list at the REQUESTED depth, so show-more grows the index by re-asking with
# a deeper depth. 500 is the safety bound — a channel whose full list exceeds
# it is served up to the bound, then has_more goes false instead of looping
# forever. the v2 list endpoints have no documented node cap; if a
# channel genuinely exceeds 500 rows the upgrade path is cursor paging on the
# channel's own API.
KICK_VIDEOS_CEILING = 500
KICK_CLIPS_CEILING = 500

_IMPERSONATE = "chrome"
_BASE = "https://kick.com"

# One curl_cffi Session per thread. Cloudflare's bot management issues
# `__cf_bm` on a response and expects it back; a fresh `requests.get` throws
# that cookie (and the TLS session) away, so every call is re-scored as an
# unknown client. MEASURED 2026-11-09 on /api/v2/channels/xqc: a reused
# session answered 200 12/12 while fresh sessions carrying the replayed
# Kick bridge cookies answered `403 cf-mitigated: challenge` 5/10 (and 6/8
# for `session_token` alone) — see runs/TC-20261109-kick-gate.md.
_TLS = threading.local()


def _session():
    """This thread's Kick Session (impersonation + cookie/TLS reuse)."""
    sess = getattr(_TLS, "sess", None)
    if sess is None:
        from curl_cffi import requests as _requests

        sess = _requests.Session(impersonate=_IMPERSONATE)
        _TLS.sess = sess
    return sess


def _headers(referer: str) -> Dict[str, str]:
    return {"referer": referer, "origin": _BASE}


# Exponential backoff on transient failures: start 1s, double, cap at 30s
# (same constants as archive_twitch's GQL 429 backoff).
_BACKOFF_START_SEC = 1.0
# A CLICK gets a short ladder. MEASURED 2026-11-09 on a genuinely live Kick
# channel: `GET /api/live/kick?slug=totallynotmu1` answered in 21 855 ms while
# the same call for two other live channels answered in 452-517 ms, and the
# session that followed took 4 ms. Eight attempts of 15 s with a doubling
# backoff is the right ladder for a BACKGROUND sweep and the worst possible one
# for the click that is waiting to paint: past ~3 s the user has already seen a
# spinner, so a second attempt is the only one that can still help.
_USER_MAX_ATTEMPTS = 2
_BACKOFF_MAX_SEC = 30.0
_BACKOFF_MAX_ATTEMPTS = 8


class KickGateError(RuntimeError):
    """Kick request rejected while the Cloudflare/rate-limit gate is active."""


class KickRateLimitError(RuntimeError):
    """429 retries exhausted — Kick rate-limited this IP/session."""


class KickNotFound(ValueError):
    """Kick answered 404: the channel/VOD/clip asked for does not exist.

    A subclass of ``ValueError`` on purpose so every existing
    ``except ValueError`` site keeps working; it exists so the preview router
    can answer 404 (gone) instead of 400 (bad request) and say WHICH thing is
    gone. The merged archive holds 293 Kick live recordings Kick has since
    removed — those rows are valid archive records with a dead upstream, not
    malformed requests.
    """


class KickVideoUnavailable(KickNotFound):
    """One video has no playable source any more — the ROW's answer, not a block.

    Measured 2026-11-09: `GET https://kick.com/api/v1/video/bc9d7a60-...`
    answers **403 with the video object in the body** (`source: ""`,
    `deleted_at` set, `is_pruned: 1`) while two other ids answer 200 from the
    same session, in the same seconds, with the same headers. The generic 403
    branch read that as a Cloudflare bot block, armed a 60 s platform cooldown
    and the warm refresher closed the whole Kick platform for the pass —
    73 of 90 Kick rows skipped behind one dead video.

    This class exists so a row that is merely gone costs that row: the caller
    marks it dead and continues, the platform stays open, and the retry ladder
    is not spent on a body that already told us the answer.
    """


def _row_unavailable_reason(resp: Any) -> Optional[str]:
    """Why THIS row has no source, when a 403 body is Kick's own object.

    A Cloudflare block answers HTML (or a challenge stub); Kick's API answers
    `application/json` with the video object itself and a 403 status when the
    source is gone — private, deleted, pruned, or simply empty. The three
    fields below are the whole reason set the object carries, so the message
    names the one that applies instead of "403".
    """
    ctype = str((getattr(resp, "headers", {}) or {}).get("content-type", "")).lower()
    if "application/json" not in ctype:
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 - a body that is not JSON is not a row answer
        return None
    if not isinstance(data, dict) or not (data.get("id") or data.get("uuid")):
        return None
    if data.get("deleted_at"):
        return f"deleted upstream ({data.get('deleted_at')})"
    if data.get("is_pruned"):
        return "pruned upstream (is_pruned)"
    if data.get("is_private"):
        return "private upstream (is_private)"
    if not str(data.get("source") or "").strip():
        return "no source (the video object carries an empty source)"
    return None


def _governor_admit(origin: str, path: str) -> None:
    """Pace this call against the learned Kick budget. Never raises.

    Background work waits when the AUTO pool is dry — that is the point of
    the governor (back off *before* the 429). The wait is bounded by
    MAX_AUTO_WAIT_S and we proceed afterwards, so an exhausted budget slows
    ingest down; it never fails a metadata call.
    """
    try:
        decision = acquire("kick", origin, kind=path)  # type: ignore[arg-type]
        if decision.allowed:
            return
        if decision.source == "user":
            # On-demand work is never made to wait on a budget.
            return
        wait = min(MAX_AUTO_WAIT_S, decision.wait_s)
        if wait > 0:
            logger.debug("rate_budget: pacing Kick %s for %.1fs (AUTO pool dry)", path, wait)
            time.sleep(wait)
    except Exception:  # noqa: BLE001 — the governor is advisory, never a new failure mode
        logger.debug("rate_budget: admission check failed", exc_info=True)


def _get_json(
    path: str,
    referer: str,
    *,
    timeout: float = 15.0,
    origin: str = "auto",
    not_found: str = "Kick channel",
) -> Any:
    """One Kick API GET — the chokepoint for 100% of Kick JSON egress,
    with the retry/backoff ladder.

    *origin* ('auto' background worker / 'user' on-demand) is threaded from
    the public helpers so a rate-limit row says WHO was waiting, and tags
    the predictive governor. It defaults to 'auto' on purpose: an
    unlabelled egress is background work, and mislabelling user work as
    automatic is the safe direction (a later policy lane throttles 'auto'
    first, so a wrong default costs latency, never a user's request).

    For the governor *origin* is only a pacing hint: when the AUTO pool is
    dry we wait a bounded moment and then proceed, so pacing never turns a
    metadata call into a failure. kick_gate remains the reactive backstop,
    and it is origin-aware (kick_gate.admit_request): a freeze a BACKGROUND
    pass armed refuses background egress but still lets a click probe once,
    so a background sweep can never make the platform invisible to the user.

    No cookies are sent. The public JSON API needs none (a logged-out browser
    gets the same payload), and REPLAYING the stored Kick session cookies on
    this client's fingerprint is what Cloudflare answers with
    `403 cf-mitigated: challenge` — measured 5/10 on fresh sessions, 0/10
    without cookies (runs/TC-20261109-kick-gate.md).
    """
    url = f"{_BASE}{path}"
    # A user-origin call is a click: cap the ladder (see _USER_MAX_ATTEMPTS).
    max_attempts = _USER_MAX_ATTEMPTS if origin == "user" else _BACKOFF_MAX_ATTEMPTS
    backoff = _BACKOFF_START_SEC
    for attempt in range(1, max_attempts + 1):
        if not kick_gate.admit_request(origin):
            # Fail fast while frozen — no point hammering Cloudflare. The
            # archive download path requeues (never fails) gated jobs.
            raise KickGateError(
                f"Kick requests frozen for {kick_gate.gate_remaining_sec():.0f}s "
                "(Cloudflare/rate-limit cooldown)"
            )
        _governor_admit(origin, path)
        try:
            # Instrumentation (in-memory, no DB, no archive_db import):
            # every ATTEMPT is a request the platform sees, so every
            # attempt is counted and held in flight for its duration.
            # This is what lets kick_gate's history rows report the load
            # a 403/429 actually landed on.
            with rl_counter.request_scope("kick"):
                resp = _session().get(
                    url,
                    headers=_headers(referer),
                    timeout=timeout,
                )
        except Exception as exc:  # noqa: BLE001 — curl_cffi transport errors (timeout/DNS/conn) are transient
            if attempt >= max_attempts or not kick_gate.classify_transient_kick_error(exc):
                raise
            time.sleep(backoff)
            backoff = min(backoff * 2.0, _BACKOFF_MAX_SEC)
            continue
        if resp.status_code == 404:
            # A 404 means "the thing you asked for is not there" — and what was
            # asked for depends on the path. Calling a deleted VOD a missing
            # CHANNEL is a lie the user sees: 293 archived Kick recordings whose
            # upstream Kick has since removed answered "Kick channel not found",
            # which reads as "your channel is gone" instead of "that recording
            # expired". The caller labels the entity; the router maps this type.
            raise KickNotFound(f"{not_found} not found: {referer}")
        if resp.status_code == 403:
            # A 403 THAT CARRIES KICK'S OWN OBJECT IS THE ROW'S ANSWER.
            #
            # Measured 2026-11-09: id `bc9d7a60-...` answers 403 +
            # `application/json` with the video object (`source: ""`,
            # `deleted_at` set, `is_pruned: 1`) while `3a4c4809-...` and
            # `50c09a3b-...` answer 200 in the same seconds from the same
            # session. Arming the platform gate for that parks every other Kick
            # row behind one dead video (measured: `gate_closed_skipped: 73` of
            # 90 in a single pass), so the row is charged and the platform is
            # left alone.
            row_reason = _row_unavailable_reason(resp)
            if row_reason is not None:
                raise KickVideoUnavailable(
                    f"Kick video unavailable: {row_reason}: {referer}"
                )
            # Cloudflare classification (bot block): record the event and
            # arm the gate cooldown; consecutive events escalate to a long
            # freeze (kick_gate).
            #
            # WHY THIS ALSO TEACHES THE GOVERNOR (the deliberate call)
            # --------------------------------------------------------
            # A Kick 403 is not purely one thing or the other, and the two
            # treatments are not alternatives - they answer different questions:
            #
            #   * kick_gate answers "should we keep hammering right now?" and
            #     answers it with TIME (a 60 s cooldown escalating to a 30 min
            #     freeze). It is the reactive backstop.
            #   * the governor answers "how fast may we go at all?" and answers
            #     it with RATE. It is the predictive layer, and it is the layer
            #     the owner actually asked for.
            #
            # A Cloudflare block is triggered by request RATE and IP reputation
            # together; a client that halves its rate and backs off is a less
            # attractive target, so the rate signal is real evidence even when
            # the block is also a bot verdict. This is the same call the
            # YouTube side already makes one layer over:
            # youtube_innertube.py:1206-1209 notes a bot wall "is a rate limit
            # with a different name" and feeds `innertube_bot_gate` to the
            # governor. Doing it for Kick only would leave Kick the one platform
            # whose limiter the governor cannot hear.
            #
            # Deliberately ADDITIVE, never a replacement: the gate still arms and
            # the KickGateError below still raises, so this changes only what the
            # governor LEARNS, never what the caller sees. And because
            # `note_limit` can only ever lower a ceiling (rate_budget.py:599-600)
            # down to a floor of _FLOOR_CEILING_RPM, a 403 that was really a bot
            # verdict costs a slow climb back, never an unthrottled burst.
            #
            # kind="http_403" is the closed taxonomy's own name for "we saw a
            # hard HTTP 403" (archive_db.RATE_LIMIT_KINDS), so the governor's row
            # and the gate's row agree on the class. A descriptive kind like
            # f"api {path} 403" would normalize to "other" and lose the one
            # fact that makes the row queryable.
            note_limit("kick", kind="http_403", status=403, source=origin)
            kick_gate.note_kick_gate_event(
                f"403 on {path}", kind="http_403", surface="metadata",
                origin=origin,
            )
            raise KickGateError(f"Kick request blocked (Cloudflare/403): {path}")
        if resp.status_code == 429:
            note_limit("kick", kind=f"api {path}", status=429, source=origin)
            if attempt >= max_attempts:
                kick_gate.note_kick_gate_event(
                    f"429 rate-limited on {path}", kind="http_429",
                    surface="metadata", origin=origin,
                )
                raise KickRateLimitError(
                    f"Kick rate-limited (429) after {max_attempts} attempts: {path}"
                )
            time.sleep(backoff)
            backoff = min(backoff * 2.0, _BACKOFF_MAX_SEC)
            continue
        if resp.status_code >= 500:
            if attempt >= max_attempts:
                resp.raise_for_status()  # terminal — curl_cffi HTTPError
            time.sleep(backoff)
            backoff = min(backoff * 2.0, _BACKOFF_MAX_SEC)
            continue
        # Any other 4xx is terminal (raise_for_status keeps prior semantics).
        if resp.status_code >= 400:
            resp.raise_for_status()
        kick_gate.note_kick_success()
        return resp.json()
    raise RuntimeError("unreachable")  # pragma: no cover — loop always returns or raises


def verify_channel_exists(slug: str, *, origin: str = "auto") -> None:
    """Raise ValueError when the Kick channel slug does not exist."""
    slug = (slug or "").strip()
    if not slug:
        raise ValueError("Kick channel slug is required")
    _get_json(f"/api/v2/channels/{slug}", f"{_BASE}/{slug}/clips", origin=origin)


def _thumb_url(value: Any) -> Optional[str]:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict):
        return value.get("src") or value.get("url")
    return None


def _ms_to_seconds(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value) / 1000.0
    except (TypeError, ValueError):
        return None


def _normalize_created_at(value: Any) -> Optional[str]:
    """Normalize Kick timestamps to ISO UTC for the frontend."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", s):
        return s.replace(" ", "T") + "Z"
    if s.endswith("Z") or "+" in s[10:] or s.endswith("UTC"):
        return s
    if "T" in s:
        return f"{s}Z"
    return s


def _video_from_v2_list_item(item: dict, slug: str) -> Optional[KickVideo]:
    video = item.get("video") if isinstance(item.get("video"), dict) else {}
    video_id = video.get("uuid") or ""
    if not video_id:
        return None
    raw_dur = item.get("duration")
    if raw_dur in (None, 0) and video.get("duration") is not None:
        raw_dur = video.get("duration")
    duration = _ms_to_seconds(raw_dur)
    return KickVideo(
        id=video_id,
        title=str(item.get("session_title") or "Untitled"),
        duration=duration,
        thumbnail=_thumb_url(item.get("thumbnail")),
        views=item.get("views") if isinstance(item.get("views"), (int, float)) else None,
        created_at=_normalize_created_at(
            item.get("created_at") or item.get("start_time") or video.get("created_at")
        ),
        channel=slug,
        url=f"https://kick.com/{slug}/videos/{video_id}",
        m3u8_url=item.get("source") if isinstance(item.get("source"), str) else None,
    )


def _video_from_v1(data: dict, slug_hint: Optional[str]) -> KickVideo:
    ls = data.get("livestream") if isinstance(data.get("livestream"), dict) else {}
    ch = ls.get("channel") if isinstance(ls.get("channel"), dict) else {}
    slug = slug_hint or ch.get("slug") or ch.get("user", {}).get("username")
    video_id = data.get("uuid") or ""
    duration = _ms_to_seconds(ls.get("duration") or data.get("duration"))
    cats = ls.get("categories")
    category = cats[0].get("name") if isinstance(cats, list) and cats and isinstance(cats[0], dict) else None
    return KickVideo(
        id=video_id,
        title=str(ls.get("session_title") or data.get("title") or "Untitled"),
        duration=duration,
        thumbnail=_thumb_url(ls.get("thumbnail")),
        views=data.get("views") if isinstance(data.get("views"), (int, float)) else None,
        created_at=_normalize_created_at(
            data.get("created_at") or ls.get("created_at") or ls.get("start_time")
        ),
        channel=slug,
        url=f"https://kick.com/{slug}/videos/{video_id}" if slug and video_id else None,
        category=category,
        m3u8_url=data.get("source") if isinstance(data.get("source"), str) else None,
    )


def _clip_from_api_item(item: dict, slug: str) -> Optional[KickVideo]:
    clip_id = str(item.get("id") or "").strip()
    if not clip_id:
        return None
    views = item.get("views")
    if views is None:
        views = item.get("view_count")
    dur = item.get("duration")
    if isinstance(dur, (int, float)) and dur > 0 and dur < 1000:
        duration = float(dur)
    else:
        duration = _ms_to_seconds(dur)
    return KickVideo(
        id=clip_id,
        title=str(item.get("title") or "Untitled"),
        duration=duration,
        thumbnail=item.get("thumbnail_url") if isinstance(item.get("thumbnail_url"), str) else None,
        views=int(views) if isinstance(views, (int, float)) else None,
        created_at=_normalize_created_at(item.get("created_at")),
        channel=slug,
        url=f"https://kick.com/{slug}/clips/{clip_id}",
    )


CLIP_MAX_DURATION_SEC = 60


def list_channel_clips_api(
    slug: str, limit: int = 10, *, verify: bool = True, origin: str = "auto"
) -> List[KickVideo]:
    """Last *limit* clips by date, then ranked by views (desc).

    Uses Kick channel clips page/API: https://kick.com/{slug}/clips
    """
    slug = (slug or "").strip().lower()
    if verify:
        verify_channel_exists(slug, origin=origin)
    referer = f"{_BASE}/{slug}/clips"
    data = _get_json(f"/api/v2/channels/{slug}/clips", referer, origin=origin)
    raw = data.get("clips") if isinstance(data, dict) else []
    if not isinstance(raw, list):
        raise RuntimeError("Unexpected Kick clips API response")
    parsed: List[KickVideo] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        clip = _clip_from_api_item(item, slug)
        if not clip or clip.id in seen:
            continue
        if clip.duration is not None and clip.duration > CLIP_MAX_DURATION_SEC:
            continue
        seen.add(clip.id)
        parsed.append(clip)
    parsed.sort(key=lambda c: c.created_at or "", reverse=True)
    # Depth-truncate at the requested depth (show-more pages ask deeper), not
    # the old fixed 10 — the UI "shows 10 and pages client-side" cap that
    # made kick clips unpaginatable.
    return parsed[: max(1, min(int(limit), KICK_CLIPS_CEILING))]


def list_channel_clips_sync(
    url: str, limit: int = 10, *, sort: str = "date", origin: str = "user"
) -> list[dict]:
    slug = extract_slug(url)
    if not slug:
        raise ValueError(f"Not a Kick channel URL: {url}")
    clips = list_channel_clips_api(slug, limit, verify=False, origin=origin)
    if sort == "views":
        clips = sorted(clips, key=lambda c: int(getattr(c, "views", 0) or 0), reverse=True)
    return [
        {
            "id": c.id,
            "title": c.title,
            "url": c.url,
            "thumbnail": c.thumbnail,
            "duration": c.duration,
            "duration_string": format_duration(c.duration),
            "created_at": c.created_at,
            "views": c.views,
            "channel": c.channel or slug,
            "content_kind": "clip",
        }
        for c in clips
    ]


def list_channel_videos_api(
    slug: str, limit: int = 20, *, origin: str = "auto", in_progress: bool = False
) -> List[KickVideo]:
    referer = f"{_BASE}/{slug}/videos"
    data = _get_json(f"/api/v2/channels/{slug}/videos", referer, origin=origin)
    if not isinstance(data, list):
        raise RuntimeError("Unexpected Kick videos API response")
    limit = max(1, min(int(limit), KICK_VIDEOS_CEILING))
    out: List[KickVideo] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict) or bool(item.get("is_live")) != in_progress:
            continue
        v = _video_from_v2_list_item(item, slug)
        if v and v.id not in seen:
            seen.add(v.id)
            out.append(v)
        if len(out) >= limit:
            break
    return out


def resolve_kick_stream_api(url: str, *, origin: str = "auto") -> KickVideo:
    """Resolve Kick VOD or clip metadata (+ m3u8) from any supported URL shape."""
    raw = (url or "").strip()
    if is_clip_url(raw) or extract_clip_id(raw):
        return get_clip_info_api(canonical_kick_clip_url(raw), origin=origin)
    return get_video_info_api(raw, origin=origin)


def get_clip_info_api(url: str, *, origin: str = "auto") -> KickVideo:
    clip_id = extract_clip_id(url)
    if not clip_id:
        raise ValueError(f"Not a Kick clip URL: {url}")
    cache_key = clip_id.lower()
    cached = _clip_info_cache.get_cached(cache_key)
    if cached is not None:
        return cached
    slug = extract_slug(url)
    referer = url if url.startswith("http") else f"{_BASE}/{slug}/clips/{clip_id}"
    data = _get_json(f"/api/v2/clips/{clip_id}", referer, origin=origin, not_found="Kick clip")
    clip = data.get("clip") if isinstance(data, dict) else None
    if not isinstance(clip, dict):
        raise RuntimeError("Unexpected Kick clip API response")
    channel = clip.get("channel") if isinstance(clip.get("channel"), dict) else {}
    ch_slug = channel.get("slug") or slug
    m3u8 = clip.get("clip_url") or clip.get("video_url")
    if not isinstance(m3u8, str) or not m3u8.strip():
        raise RuntimeError("Kick API returned no HLS source for this clip")
    dur = clip.get("duration")
    duration = float(dur) if isinstance(dur, (int, float)) and dur > 0 else None
    views = clip.get("views")
    if views is None:
        views = clip.get("view_count")
    info = KickVideo(
        id=str(clip.get("id") or clip_id),
        title=str(clip.get("title") or "Untitled"),
        duration=duration,
        thumbnail=clip.get("thumbnail_url") if isinstance(clip.get("thumbnail_url"), str) else None,
        views=int(views) if isinstance(views, (int, float)) else None,
        created_at=clip.get("created_at") if isinstance(clip.get("created_at"), str) else None,
        channel=ch_slug,
        url=url if url.startswith("http") else f"{_BASE}/{ch_slug}/clips/{clip_id}",
        m3u8_url=m3u8.strip(),
    )
    _clip_info_cache.set_cached(cache_key, info)
    return info


def get_video_info_api(url: str, *, origin: str = "auto") -> KickVideo:
    video_id = extract_vod_id(url)
    if not video_id:
        raise ValueError(f"Not a Kick VOD URL: {url}")
    slug = extract_slug(url)
    referer = url if url.startswith("http") else f"{_BASE}/{slug}/videos/{video_id}"
    data = _get_json(f"/api/v1/video/{video_id}", referer, origin=origin, not_found="Kick VOD")
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected Kick video API response")
    v = _video_from_v1(data, slug)
    if not v.m3u8_url:
        raise RuntimeError("Kick API returned no HLS source for this VOD")
    return v


def get_channel_api(url: str, *, origin: str = "auto") -> KickChannel:
    slug = extract_slug(url)
    if not slug:
        raise ValueError(f"Not a Kick channel URL: {url}")
    data = _get_json(f"/api/v2/channels/{slug}", f"{_BASE}/{slug}", origin=origin)
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected Kick channel API response")
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    from services import archive_db
    archive_db.upsert_channel_avatar("kick", slug, user.get("profile_pic"))
    ls = data.get("livestream") if isinstance(data.get("livestream"), dict) else None
    return KickChannel(
        slug=slug,
        username=user.get("username") or slug,
        channel_id=data.get("id"),
        followers=data.get("followers_count") or data.get("followersCount"),
        is_live=bool(ls and (ls.get("id") or ls.get("channel_id"))),
        live_title=(ls.get("session_title") if ls else None),
        viewers=(ls.get("viewer_count") if ls else None),
        playback_url=data.get("playback_url"),
        # Kick's channel payload carries the broadcaster language in the
        # user block (top-level fallback kept for older payload shapes).
        language=user.get("language") or data.get("language") or None,
        thumbnail=_thumb_url(ls.get("thumbnail")) if ls else None,
    )


def get_channel_language_sync(slug: str, *, origin: str = "auto") -> Optional[str]:
    """Language clue for a Kick channel slug (cached ~1h, best-effort).

    Part of the WS-3 platform-clue path: called at channel-list refresh
    time, never raises — a blocked/failed payload yields None (no clue)."""
    slug = (slug or "").strip().lower()
    if not slug:
        return None
    from services.channel_cache import get_cached, make_channel_cache_key, set_cached

    key = make_channel_cache_key("kick-lang", slug)
    cached = get_cached(key, ttl=3600.0)
    if cached is not None:
        return cached or None
    try:
        data = _get_json(f"/api/v2/channels/{slug}", f"{_BASE}/{slug}", origin=origin)
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        from services import archive_db
        archive_db.upsert_channel_avatar("kick", slug, user.get("profile_pic"))
        # Kick puts the language under livestream, NOT under user/channel root.
        # Measured 2026-10-16 against the live API for six real channels:
        #
        #   gaules   livestream.language='Portuguese'  user.language=None
        #   gaveta   livestream.language=None          user.language=None
        #   (4 more offline channels: both None)
        #
        # so `user.language or data.language` returned None for EVERY channel,
        # which is why the WS-3 Kick clue never produced a value. The field is
        # the CURRENT STREAM language and is populated only while the channel is
        # live (is_live=True), so reading it fixes the live case and leaves the
        # offline case correctly None.
        _ls = data.get("livestream") if isinstance(data.get("livestream"), dict) else {}
        lang = user.get("language") or data.get("language") or _ls.get("language") or None
    except Exception:
        logger.debug("Kick channel language fetch failed for %s", slug, exc_info=True)
        lang = None
    set_cached(key, lang or "")
    return lang or None


# Sync helpers for FastAPI routes — curl_cffi only, never Playwright.
def get_clip_info_sync(url: str, *, origin: str = "auto") -> dict:
    from services.size_estimate import enrich_info_dict

    v = get_clip_info_api(url, origin=origin)
    payload = {
        "id": v.id,
        "title": v.title,
        "uploader": v.channel,
        "channel": v.channel,
        "duration": v.duration,
        "duration_string": format_duration(v.duration),
        "thumbnail": v.thumbnail,
        "views": v.views,
        "webpage_url": v.url,
        "qualities": [],
        "platform": "Kick",
        "created_at": v.created_at,
        "content_kind": "clip",
    }
    headers = {"referer": v.url or url, "origin": _BASE}
    enrich_info_dict(
        payload,
        m3u8_url=v.m3u8_url,
        m3u8_headers=headers,
        is_clip=True,
    )
    return payload


def get_video_info_sync(url: str, *, origin: str = "auto") -> dict:
    from services.size_estimate import enrich_info_dict

    v = get_video_info_api(url, origin=origin)
    payload = {
        "id": v.id,
        "title": v.title,
        "uploader": v.channel,
        "channel": v.channel,
        "duration": v.duration,
        "duration_string": format_duration(v.duration),
        "thumbnail": v.thumbnail,
        "views": v.views,
        "category": v.category,
        "webpage_url": v.url,
        "qualities": [],
        "platform": "Kick",
        "created_at": v.created_at,
    }
    headers = {"referer": v.url or url, "origin": _BASE}
    enrich_info_dict(
        payload,
        m3u8_url=v.m3u8_url,
        m3u8_headers=headers,
        is_clip=False,
    )
    return payload


def list_channel_videos_sync(url: str, limit: int = 20, *, origin: str = "user") -> list[dict]:
    slug = extract_slug(url)
    if not slug:
        raise ValueError(f"Not a Kick channel URL: {url}")
    # Reached from the channels/preview UI, not the background ingest lane:
    # that is why the default above is "user" rather than the "auto" an
    # unlabelled egress would get everywhere else.
    vids = list_channel_videos_api(slug, limit, origin=origin)
    return [
        {
            "id": v.id,
            "title": v.title,
            "url": v.url,
            "thumbnail": v.thumbnail,
            "duration": v.duration,
            "duration_string": format_duration(v.duration),
            "created_at": v.created_at,
            "views": v.views,
            "channel": v.channel or slug,
            "content_kind": "vod",
        }
        for v in vids
    ]


def get_channel_info_sync(url: str, *, origin: str = "auto") -> dict:
    ch = get_channel_api(url, origin=origin)
    return {
        "slug": ch.slug,
        "username": ch.username,
        "channel_id": ch.channel_id,
        "followers": ch.followers,
        "is_live": ch.is_live,
        "live_title": ch.live_title,
        "language": ch.language,
    }


def download_vod_sync(
    url: str,
    output_path: str,
    quality: Optional[str] = None,
    crop_start: Optional[float] = None,
    crop_end: Optional[float] = None,
    progress_hook=None,
    cancel_event=None,
    pause_event=None,
    register_abort=None,
    video_encoder=None,
    settings_mgr=None,
    audio_only: bool = False,
    **_,
) -> str:
    """Download a Kick VOD clip via the fast JSON API + HLS segments (no browser)."""
    from services.ytdlp_service import (
        _parse_prefer_height,
        _resolve_ffmpeg_exe,
        _verify_output_file,
        download_hls_media_clip,
    )

    if video_encoder is None and settings_mgr is not None:
        video_encoder = settings_mgr.get().video_encoder
    mp4_faststart = bool(settings_mgr.get().mp4_faststart) if settings_mgr else False

    info = resolve_kick_stream_api(url)
    if not info.m3u8_url:
        raise RuntimeError("Kick API returned no HLS source for this Kick content")
    from services.ytdlp_ffmpeg import _normalize_crop_range
    crop = _normalize_crop_range(crop_start, crop_end)
    if crop is not None:
        start_sec, end_sec = crop
    else:
        # Full VOD download — use known duration or large fallback.
        # download_hls_media_clip caps end_sec at actual segment length,
        # so a large fallback is safe (ffmpeg stops at EOF anyway).
        start_sec = 0.0
        end_sec = info.duration if info.duration and info.duration > 0 else 1e18
    page_url = info.url or url
    headers = {"referer": page_url, "origin": _BASE}
    clip_target = output_path
    temp_video: Optional[str] = None
    if audio_only:
        import tempfile

        temp_video = tempfile.mktemp(suffix=".mp4", prefix="kick_audio_")
        clip_target = temp_video
    try:
        download_hls_media_clip(
            info.m3u8_url,
            start_sec,
            end_sec,
            clip_target,
            headers=headers,
            ffmpeg_exe=_resolve_ffmpeg_exe(),
            progress_hook=progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            prefer_height=_parse_prefer_height(quality),
            video_encoder=video_encoder,
            mp4_faststart=mp4_faststart,
            # Kick CDN segment traffic belongs in the kick bucket: a Kick
            # rate limit is a real Kick signal, and folding it into the
            # unattributed 'hls' bucket would hide it.
            platform="kick",
        )
        if audio_only and temp_video:
            from services.ytdlp_hls import _extract_hls_audio

            _extract_hls_audio(temp_video, output_path)
        _verify_output_file(output_path)
    finally:
        if temp_video and os.path.isfile(temp_video):
            try:
                os.remove(temp_video)
            except OSError:
                logger.debug("kick_api_service: swallowed in a best-effort path", exc_info=True)
    return output_path
