"""Live stream detection and DVR capture for Kick, Twitch, YouTube."""

import copy
import json
import logging
import random
import re
import subprocess as sp
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode

import requests

from services import kick_gate
from services.http_body import body_text
from services.http_pool import requests_session_with_pool
from services.kick_api_service import (
    KickGateError as _KickGateError,
    KickRateLimitError as _KickRateLimitError,
    get_channel_api as _get_kick_channel,
)
from services import hidden_spawn
from services.os_services import _kill_pid, register_child_pid, unregister_child_pid
from services.http_fingerprint import twitch_http_headers
from services.youtube_fingerprint import youtube_http_headers
from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe
from services import live_upcoming_backoff
from services import ytdlp_outcomes

logger = logging.getLogger(__name__)

_YT_LIVE_PAGE_RE = re.compile(
    rb'"videoId":\s*"([a-zA-Z0-9_-]{11})"',
)

# The /live page header carries the requested channel's canonical UC id.
# MEASURED 2026-11-27 on @LofiGirl/@BaianoTV1/@titiltei/@CellbitLives: the first
# browseId is the page owner's id in 4/4 pages, and it matches the player
# response's videoDetails.channelId. It confirms a live InnerTube answer whose
# display name differs from the handle, without paying the yt-dlp fallback.
_YT_LIVE_CHANNEL_ID_RE = re.compile(rb'(?:\\x22|")browseId(?:\\x22|"):(?:\\x22|")(UC[A-Za-z0-9_-]{22})(?:\\x22|")')

# ---------------------------------------------------------------------------
# Kick
# ---------------------------------------------------------------------------


# Machine-readable cause for a Kick answer the gate refused. The strip renders
# reason_code-bearing payloads as BLOCKED instead of offline; keep the string
# stable (frontend + any operator tooling key off it).
KICK_BLOCKED_REASON_CODE = "kick_blocked"


def _kick_blocked_cooldown_sec(exc: BaseException) -> Optional[int]:
    """Cooldown seconds when *exc* is kick_gate refusing to answer, else None.

    A gate rejection is NOT "offline": swallowing it into None is what made a
    Cloudflare block render as an offline channel for the whole cooldown. The
    deadline belongs to kick_gate — read it, never invent one here.
    """
    if not isinstance(exc, (_KickGateError, _KickRateLimitError)) and not kick_gate.kick_gate_active():
        return None
    return max(0, int(round(kick_gate.gate_remaining_sec())))


def kick_live_info(slug: str, *, origin: str = "auto") -> Optional[dict]:
    """Live-stream metadata dict, a blocked payload, or None if offline.

    Keys of a live dict: url, headers, title, viewers, platform.
    A gate-refused probe returns ``{url: "", reason, reason_code,
    retry_after_sec, platform}`` — still not live, but distinguishable from a
    genuinely offline channel.
    """
    try:
        ch = _get_kick_channel(f"https://kick.com/{slug}", origin=origin)
    except Exception as exc:
        cooldown = _kick_blocked_cooldown_sec(exc)
        if cooldown is None:
            logger.debug("kick_live_info(%r) failed: %s", slug, exc)
            return None
        logger.debug("kick_live_info(%r) blocked by kick_gate: %s (%ss left)", slug, exc, cooldown)
        return {
            "url": "",
            "headers": {},
            "title": "",
            "viewers": 0,
            "platform": "Kick",
            "reason_code": KICK_BLOCKED_REASON_CODE,
            "retry_after_sec": cooldown,
            "reason": f"Kick blocked by Cloudflare/rate-limit gate — retry in {cooldown}s",
        }

    if not ch.is_live or not ch.playback_url:
        return None

    headers = {"Referer": "https://kick.com/", "Origin": "https://kick.com/"}
    info = {
        "url": ch.playback_url,
        "headers": headers,
        "title": ch.live_title or slug,
        "viewers": ch.viewers or 0,
        "platform": "Kick",
        # The channel payload's own live frame — the strip renders it instead
        # of the platform label (owner order 2026-11-23).
        "thumbnail": ch.thumbnail or "",
    }
    # KICK HAD THE SAME GAP AS TWITCH, AND ITS MASTER IS NOT SINGLE-VARIANT.
    # Measured 2026-11-15 against sorrisolol: the playback_url body carries FOUR
    # `#EXT-X-STREAM-INF` rungs, and the clicked Kick tile was the slowest cell
    # in the 12-cell matrix (p50 1 088 ms, worst 6 179 ms) because the popup
    # opened whichever rung the master listed first. Kick's variants are MUXED
    # (they carry their own audio), so the ladder needs no EXT-X-MEDIA group.
    try:
        from services.twitch_gql_service import _parse_hls_master_variants

        master = _LIVE_HTTP.get(ch.playback_url, headers=headers, timeout=6.0)
        master.raise_for_status()
        variants = _parse_hls_master_variants(ch.playback_url, body_text(master))
    except Exception as exc:  # noqa: BLE001 - a ladder must never fail a tile
        logger.debug("kick_live_info(%r): ladder parse failed: %s", slug, exc)
        variants = []
    if variants:
        low, _audio = _live_preview_renditions(variants)
        _attach_preview_renditions(info, low, None)
        ladder = _live_preview_ladder(variants, low)
        if len(ladder) > 1:
            info["preview_ladder"] = ladder
    return info


# ---------------------------------------------------------------------------
# Twitch
# ---------------------------------------------------------------------------
#
# vaft-style stream rotation (pixeltris/TwitchAdSolutions): Twitch decides per
# ``player_type`` whether to stitch ads into the media playlist, so rotating
# the usher master across player types — each with a FRESH PlaybackAccessToken
# — yields an ad-free stream. ``probe_twitch_live_master`` fetches each type's
# media playlist and returns the first one without 'stitched' segments; when
# every type carries ads it falls back to the embed master (existing
# behavior) and the frontend pLoader strips the segments locally. No proxies,
# no paid services — direct GQL + usher + CDN requests only.

# vaft BackupPlayerTypes order: embed=Source, popout=Source, autoplay=360p.
_TWITCH_PLAYER_TYPES: tuple = ("embed", "popout", "autoplay")
# vaft FallbackPlayerType — used when no player type is ad-free.
_TWITCH_FALLBACK_PLAYER_TYPE = "embed"
# Per-channel probe cache so the frontend's 3s live-polling loop stays O(1)
# (a cold probe costs 1 GQL + 1 usher + 1 media fetch per player type).
_TWITCH_MASTER_TTL_SEC = 60.0
_TWITCH_MASTER_CACHE: dict = {}
_TWITCH_MASTER_LOCK = threading.Lock()
_TWITCH_HEADERS = twitch_http_headers()


def _twitch_gql_live_token(login: str, player_type: str) -> Optional[tuple]:
    """Fresh GQL PlaybackAccessToken (sig, token) for one player type."""
    from services.twitch_gql_service import VOD_PLAYBACK_TOKEN_HASH, _gql_persisted

    gql_data = _gql_persisted(
        "PlaybackAccessToken",
        VOD_PLAYBACK_TOKEN_HASH,
        {
            "isLive": True,
            "login": login.lower(),
            "isVod": False,
            "vodID": "",
            "playerType": player_type,
            "platform": "site",
        },
    )
    token_node = gql_data.get("streamPlaybackAccessToken") or gql_data.get("playbackAccessToken") or {}
    sig = token_node.get("signature")
    token = token_node.get("value")
    if not sig or not token:
        return None
    return sig, token


def _twitch_usher_master_url(login: str, sig: str, token: str) -> str:
    query = urlencode({
        "allow_source": "true",
        "allow_audio_only": "true",
        "playlist_include_framerate": "true",
        "supported_codecs": "h264",
        "platform": "web",
        # LL-HLS: short segments + PART tags — hls.js 1.6 lowLatencyMode. The
        # preview session probes the media playlist for #EXT-X-PART-INF at
        # session creation and falls back to a non-LL master if absent.
        "low_latency": "false",
        "p": str(random.randint(1_000_000, 9_999_999)),
        # Twitch usher currently rejects the legacy nauth/nauthsig pair with
        # HTTP 403 but accepts sig/token (the form vaft uses) — verified live
        # 2026-08-02: nauth 403, sig/token 200 for the same GQL token.
        "sig": sig,
        "token": token,
    })
    return f"https://usher.ttvnw.net/api/channel/hls/{login.lower()}.m3u8?{query}"


def _twitch_master_for_player_type(login: str, player_type: str) -> Optional[dict]:
    """Build a fresh usher master URL for one player type (no cache)."""
    token = _twitch_gql_live_token(login, player_type)
    if not token:
        return None
    sig, tok = token
    return {"url": _twitch_usher_master_url(login, sig, tok), "player_type": player_type}


# One pooled HTTP client for the live probes.
#
# `requests.get` at module scope builds a NEW connection pool per call AND a new
# SSLContext (`create_default_context`). py-spy at 200 Hz over the live warm
# burst (58 thread profiles, 30.92 s of samples) after the HLS path had already
# been pooled still measured:
#   SELF 77.52% ssl_wrap_socket (ssl_.py:411), 7.08% create_default_context,
#        2.94% _poll, 0.94% ssl read, 0.60% do_handshake
# and the callers were all in this file:
#   probe_twitch_live_master -> _twitch_pick_media_variant  2.95 s
#   probe_twitch_live_master -> _twitch_media_has_ads       3.29 s
#   _ytlive_probe / youtube_live_info                       1.49 s / 2.72 s
# Two probes per channel over 45 channels is ~90 handshakes per burst, all of
# them against the SAME usher host for 45 of those. One Session keeps the pool
# per host and the TLS session alive between probes.
# MEASURED 2026-11-27 on the live API pid: 16 AF_INET6 CLOSE_WAIT sockets to
# CDN hosts on :443, all idle keep-alive connections held by this session's
# 64-slot pool after the peer closed them. The live warm wave that uses this
# client is 32 wide (`services/http_pool.DEFAULT_POOL_MAXSIZE`), so the extra
# 32 slots retain sockets the app never reads back. Reuse the one measured
# pool definition rather than a second, larger one.
_LIVE_HTTP = requests_session_with_pool()


def _twitch_pick_media_variant(master_url: str) -> Optional[str]:
    """Fetch an usher master and return its first (highest-quality) variant URL."""
    try:
        resp = _LIVE_HTTP.get(master_url, headers=_TWITCH_HEADERS, timeout=8.0)
        resp.raise_for_status()
    except (requests.RequestException, OSError, ValueError):
        logger.debug("usher master fetch failed: %s", master_url)
        return None
    from services.twitch_gql_service import _parse_hls_master_variants

    variants = _parse_hls_master_variants(master_url, body_text(resp))
    if not variants:
        return None
    return variants[0]["url"]


def _twitch_media_has_ads(media_url: str) -> Optional[bool]:
    """True when a media playlist contains 'stitched' ad segments.

    None means the fetch failed — the caller should try the next player type.
    """
    try:
        resp = _LIVE_HTTP.get(media_url, headers=_TWITCH_HEADERS, timeout=8.0)
        resp.raise_for_status()
        return "stitched" in body_text(resp)
    except (requests.RequestException, OSError, ValueError):
        logger.debug("media playlist fetch failed: %s", media_url)
        return None


def probe_twitch_live_master(
    login: str,
    player_types: Optional[Sequence[str]] = None,
    skip_cache: bool = False,
    *,
    quick: bool = False,
) -> Optional[dict]:
    """Rotate across player types (vaft order) and return the first ad-free master.

    Returns ``{"url", "headers", "player_type", "ad_free"}`` or None when the
    channel is unreachable (every player type failed to fetch). When no player
    type's media playlist is ad-free, falls back to the embed master with
    ``ad_free=False`` — the frontend pLoader strips stitched segments locally.
    """
    login = (login or "").strip().lower()
    if not login:
        return None
    order = ("embed",) if quick else (tuple(player_types) if player_types else _TWITCH_PLAYER_TYPES)
    if not order:
        return None
    if not skip_cache and not quick:
        with _TWITCH_MASTER_LOCK:
            cached = _TWITCH_MASTER_CACHE.get(login)
        if cached and time.time() - cached[0] < _TWITCH_MASTER_TTL_SEC:
            return cached[1]

    # vaft flow: build + probe one player type at a time, stop at the first
    # clean one (fresh GQL token per type, fetched lazily like vaft).
    first_built: Optional[dict] = None
    fallback: Optional[dict] = None  # embed master — vaft FallbackPlayerType
    result: Optional[dict] = None
    for pt in order:
        built = _twitch_master_for_player_type(login, pt)
        if not built:
            continue
        if first_built is None:
            first_built = built
        if quick:
            result = {
                "url": built["url"],
                "headers": dict(_TWITCH_HEADERS),
                "player_type": built["player_type"],
                "ad_free": False,
            }
            break
        media_url = _twitch_pick_media_variant(built["url"])
        if media_url is None:
            continue
        if _twitch_media_has_ads(media_url) is False:
            result = {
                "url": built["url"],
                "headers": dict(_TWITCH_HEADERS),
                "player_type": built["player_type"],
                "ad_free": True,
            }
            break
        if fallback is None and built["player_type"] == _TWITCH_FALLBACK_PLAYER_TYPE:
            fallback = built

    if result is None and fallback is None and first_built is not None:
        fallback = first_built
    if result is None and fallback is not None:
        # vaft fallback: no player type is ad-free — serve the embed master
        # anyway and let the frontend strip the stitched segments locally.
        result = {
            "url": fallback["url"],
            "headers": dict(_TWITCH_HEADERS),
            "player_type": fallback["player_type"],
            "ad_free": False,
        }

    if result is not None and not skip_cache and not quick:
        with _TWITCH_MASTER_LOCK:
            _TWITCH_MASTER_CACHE[login] = (time.time(), result)
    return result


def twitch_archive_info(login: str) -> Optional[dict]:
    """Resolve the channel's current (likely in-progress) VOD master URL.

    DVR fallback for the live popup when the frontend has no VOD URL to pass:
    the most recent broadcast from the GQL channel-videos list resolves to a
    usher vod master via the existing VOD playback-token flow. Returns
    {url, headers, vod_id, platform} or None (offline/never streamed, or the
    newest VOD is a PREVIOUS broadcast while the channel is live).
    """
    login = (login or "").strip().lower()
    if not login:
        return None
    try:
        from services.twitch_gql_service import (
            get_channel_stream_status_sync,
            get_vod_playback_sync,
            is_vod_previous_broadcast,
            list_channel_videos_sync,
        )

        vids = list_channel_videos_sync(login, limit=1, source="user")
        if not vids:
            return None
        vod_id = str(vids[0].get("id") or "").strip()
        if not vod_id:
            return None
        # A live stream's own VOD is unpublished until it ends, so the newest
        # listed VOD while live is a PREVIOUS broadcast — refuse replay
        # (frontend keeps the rail off) instead of playing yesterday's stream.
        if is_vod_previous_broadcast(vids[0].get("created_at"), get_channel_stream_status_sync(login)):
            logger.debug(
                "twitch_archive_info(%r): VOD %s predates the live stream — no replay",
                login, vod_id,
            )
            return None
        master_url, headers, _variants = get_vod_playback_sync(vod_id)
        return {"url": master_url, "headers": headers, "vod_id": vod_id, "platform": "Twitch"}
    except Exception as exc:
        logger.debug("twitch_archive_info(%r) failed: %s", login, exc)
        return None


def kick_archive_info(slug: str) -> Optional[dict]:
    """Resolve the channel's current (likely in-progress) VOD m3u8 URL.

    DVR fallback for the live popup: the most recent channel VOD from the Kick
    videos API. Returns {url, vod_id, platform} or None.
    """
    slug = (slug or "").strip()
    if not slug:
        return None
    try:
        from services.kick_api_service import list_channel_videos_api

        vids = list_channel_videos_api(slug, limit=1, origin="user")
        if not vids:
            return None
        # Kick could apply the same previous-broadcast guard as the
        # Twitch branch — list_channel_videos_api items carry created_at and
        # the channel API's livestream dict carries the stream start — but
        # KickChannel does not expose started_at yet, and that lives in
        # kick_models.py / kick_api_service.py (outside this task's file set).
        # Until then the newest Kick VOD may replay a previous broadcast while
        # the channel is live. Upgrade path: add started_at to KickChannel,
        # then return None here when live and
        # abs(vod.created_at - stream.started_at) > 300s.
        m3u8 = (vids[0].m3u8_url or "").strip()
        if not m3u8:
            return None
        return {"url": m3u8, "vod_id": vids[0].id or "", "platform": "Kick"}
    except Exception as exc:
        logger.debug("kick_archive_info(%r) failed: %s", slug, exc)
        return None


def _twitch_live_info_ytdlp_fallback(login: str) -> Optional[dict]:
    """Slow fallback when GQL + usher probe fail."""
    import yt_dlp

    from services.ytdlp_guard import ytdlp_console_logger

    url = f"https://www.twitch.tv/{login}"
    try:
        with yt_dlp.YoutubeDL(
            {"quiet": True, "no_warnings": True, "logger": ytdlp_console_logger()}
        ) as ydl:
            raw = ydl.extract_info(url, download=False)
    except Exception as exc:
        logger.debug("twitch_live_info(%r) yt-dlp fallback failed: %s", login, exc)
        return None

    if not raw or not raw.get("is_live"):
        return None

    formats = raw.get("formats") or []
    candidates = [
        f for f in formats
        if f.get("protocol") in ("m3u8", "m3u8_native") and f.get("vcodec") != "none"
    ]
    best = None
    for f in candidates:
        h = int(f.get("height") or 0)
        if best is None or (h <= 720 and h > int(best.get("height") or 0)):
            best = f
    # EXPERIMENT (§83): the preview decodes what it is given, and YouTube live
    # gives a per-itag m3u8 for every rendition. Shielded behind an env flag
    # until measured.
    if not best:
        best = next((f for f in candidates), None)
    if not best:
        return None

    return {
        "url": best["url"],
        "headers": {
            "Referer": "https://www.twitch.tv/",
            "Origin": "https://www.twitch.tv/",
        },
        "title": raw.get("title") or login,
        "viewers": raw.get("viewer_count") or 0,
        "platform": "Twitch",
        "started_at": raw.get("start_time"),
        "thumbnail": _twitch_thumbnail(login),
    }


def _twitch_thumbnail(login: str) -> str:
    """The live frame Twitch's CDN serves for any login — no extra request.

    The strip rendered platform text instead of a picture because the live
    payload never carried an image field at all (measured 2026-11-23: 20 live
    tiles, zero <img>). Twitch answers this URL directly, and the frontend
    appends its own `vodrip_t` cache-buster every 30 s (owner order).
    """
    return f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-640x360.jpg"


def twitch_live_info(login: str, *, status: Optional[dict] = None) -> Optional[dict]:
    """Return live-stream metadata dict or None if offline.

    Fast path: GQL live-status + quick usher probe (~0.5-1.5s). yt-dlp only
    when that fails. Full vaft ad-rotation probe runs in a background thread.
    ``status`` is the already-fetched GQL status: the batched watchdog pass
    pays for all channel statuses in ONE request and hands each one here, so
    no second GQL call is made for that channel.
    """
    login = (login or "").strip().lower()
    if not login:
        return None

    if status is None:
        from services.twitch_gql_service import get_channel_stream_status_sync

        status = get_channel_stream_status_sync(login)
    if status is not None and not status.get("live"):
        return None

    # Fast path only when GQL explicitly confirmed live. When status is None
    # (transient GQL failure) fall through to yt-dlp which verifies is_live —
    # a bare usher URL is never proof the channel is broadcasting.
    if status is not None and status.get("live"):
        try:
            probed = probe_twitch_live_master(login, quick=True)
        except Exception as exc:
            logger.debug("twitch_live_info(%r): quick probe failed: %s", login, exc)
            probed = None

        if probed and probed.get("url"):
            info = {
                "url": probed["url"],
                "headers": dict(probed.get("headers") or {}),
                "title": status.get("title") or login,
                "viewers": status.get("viewers") or 0,
                "platform": "Twitch",
                "started_at": status.get("started_at"),
                "player_type": probed.get("player_type"),
                "ad_free": bool(probed.get("ad_free")),
                "thumbnail": _twitch_thumbnail(login),
            }
            # THE TWITCH TILE WAS THE ONLY ONE WITHOUT A PREVIEW LADDER, AND THE
            # CLICK PAID FOR IT. Measured on the owner's own Chrome 2026-11-15
            # (`tmp/probe_tile_ok.mjs`, warm strip already built): the YouTube
            # tile played in 93 ms while a COLD Twitch live tile took 7 108 ms.
            # The live-status payload said why: every YouTube entry carried
            # `preview_url` + a 6-rung `preview_ladder`, and every Twitch/Kick
            # entry carried neither -- so the popup opened the usher DVR master,
            # whose first listed variant is SOURCE quality. The usher master
            # already contains every rung, so the ladder costs one parse of a
            # body this function fetched a moment ago; nothing new goes on the
            # wire. Without it `_apply_live_preview_master` emits a single-rung
            # master at source resolution and hls.js has nothing to climb from.
            try:
                from services.twitch_gql_service import _parse_hls_master_variants

                full_master = _LIVE_HTTP.get(
                    probed["url"], headers=_TWITCH_HEADERS, timeout=6.0
                )
                full_master.raise_for_status()
                variants = _parse_hls_master_variants(probed["url"], body_text(full_master))
            except Exception as exc:  # noqa: BLE001 - a ladder must never fail a tile
                logger.debug("twitch_live_info(%r): ladder parse failed: %s", login, exc)
                variants = []
            if variants:
                low, _audio = _live_preview_renditions(variants)
                _attach_preview_renditions(info, low, None)
                ladder = _live_preview_ladder(variants, low)
                if len(ladder) > 1:
                    info["preview_ladder"] = ladder
            with _TWITCH_MASTER_LOCK:
                cached = _TWITCH_MASTER_CACHE.get(login)
            if not cached or time.time() - cached[0] >= _TWITCH_MASTER_TTL_SEC:
                threading.Thread(
                    target=lambda ch=login: probe_twitch_live_master(ch, skip_cache=True),
                    daemon=True,
                    name=f"twitch-probe-warm-{login}",
                ).start()
            return info

    info = _twitch_live_info_ytdlp_fallback(login)
    if not info:
        return None

    try:
        full = probe_twitch_live_master(login)
        if full and full.get("url"):
            info["url"] = full["url"]
            info["headers"] = dict(full.get("headers") or {})
            info["player_type"] = full.get("player_type")
            info["ad_free"] = bool(full.get("ad_free"))
    except Exception as exc:
        logger.debug(
            "twitch_live_info(%r): usher probe failed — keeping yt-dlp URL: %s",
            login,
            exc,
        )
    return info


# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------

def _youtube_info_is_live(info: dict) -> bool:
    """True only for an actively broadcasting YouTube stream."""
    if info.get("is_live") is True:
        return True
    live_status = info.get("live_status")
    return live_status in ("live", "is_live")


# ---------------------------------------------------------------------------
# One extract per handle per window.
#
# MEASURED 2026-10-27 with `py-spy record -d 75` against the live API: of 74,841
# samples, 3,945 (5.3%) sat in extract frames and 3,897 of those were in ONE
# thread, `live-platform_2`, under
# `youtube_live_info -> innertube_extract_info -> _collect_merged_innertube_info`
# — ~39 s of a 75 s window, one extract per YouTube channel per live-status
# cycle. `extract ok` was 8-12 per minute in the same window.
#
# The status cache in routers/live.py is per CHANNEL and lives one layer up, so
# the same handle is still re-extracted for every other consumer of the same
# answer (captions/chat viewer, archive watchdog, a second status read that
# trips a different channel's TTL). This memo is the layer where the duplication
# is visible: same handle, same window, one extract - shared by everyone.
#
# A live URL carries a token that lives for hours, so the window cannot serve a
# stale-enough-to-fail manifest.
#
# THIS REVERSES THE OLD INVARIANT. It used to be 45 s, deliberately BELOW the
# 60 s status TTL "so a status cycle always sees a fresh answer", and that is
# exactly what made the strip's own poll the slow case: measured 2026-11-01, at
# 45 s < 60 s every status-TTL trip missed the memo and paid the full cold
# resolve (3 390.0 ms; a cold extract is 3 031-6 137 ms) while the status
# refresh only WAITS 1 s for it (`routers/live.py:_LIVE_REFRESH_WAIT_SEC`), so
# the trip served the PREVIOUS payload and a live tile had no URL to paint for
# a whole cycle. What replaces "always fresh": fresh enough for what the URL is
# used for (hours of token life) and cheap enough to land inside the 1 s wait —
# at 75 s (status TTL + jitter headroom) the same trip is a memo hit, measured
# 0.0 ms. The cost is paid in DETECTION LAG, not in wrong URLs: a stream that
# ENDS keeps a live badge and a dead-but-parseable manifest for up to 75 s, and
# a stream that starts is seen on the status cycle after the handle is
# re-extracted (<= 75 s), where both were ~60 s before.
_YT_LIVE_MEMO_TTL_SEC = 75.0
# Negatives get their own, much shorter windows, because the cost they remove is
# a WHOLE resolve (page scrape + player probe + yt-dlp tab extract: 3-6 s) and
# the cost they add is detection lag.
#
# MEASURED 2026-11-01 (tmp/vodrip-devall-api.log, 481 lines): an offline channel
# re-paid the entire chain on every badge cycle, printing
# `[youtube:tab] @handle: The channel is not currently live` forever - 55 lines
# for @gaveta alone. Refusing to memoise the negative was a deliberate rule (a
# broadcast that just went up must not wait out a window), and the price was the
# single largest source of egress in the log.
#
# The rule survives where it matters, at two prices:
#   * a channel whose answer is a plain "not live" (scrape found nothing / the
#     extract said not live) is memoised for _YT_LIVE_NEGATIVE_TTL_SEC, which is
#     5x the status TTL and the source of the ~10x drop in probes;
#   * a live that has not STARTED yet (`not_started`, a recorded scheduled
#     stream) keeps the 60 s rung of live_upcoming_backoff: its re-probe is ONE
#     player request, not the chain, so keeping it responsive is cheap.
# Transport/auth failures ("Page fetch failed", "bot wall") are NOT memoised:
# the next caller may succeed, and hiding a channel behind a network blip is
# worse than the extract it re-pays.
_YT_LIVE_NEGATIVE_TTL_SEC = 300.0
_YT_LIVE_UPCOMING_TTL_SEC = 60.0
_YT_LIVE_MEMO_MAX = 64
_yt_live_memo: dict[str, tuple[float, float, dict]] = {}  # key -> (ts, ttl, payload)
_yt_live_memo_lock = threading.Lock()
_yt_live_inflight: dict[str, threading.Lock] = {}


def _yt_live_memo_key(handle: str) -> str:
    return (handle or "").strip().lstrip("@").lower()


def _yt_live_memo_ttl(payload: Optional[dict]) -> float:
    """How long this answer may be served, 0.0 = do not store it."""
    if not payload:
        return 0.0
    if payload.get("url"):
        return _YT_LIVE_MEMO_TTL_SEC
    if payload.get("not_started"):
        return _YT_LIVE_UPCOMING_TTL_SEC
    reason = str(payload.get("reason") or "")
    outcome = str(payload.get("outcome") or "")
    if (
        outcome == ytdlp_outcomes.LIVE_OFFLINE
        or reason in ("Stream is not live", "Channel is not currently live")
        or reason.startswith("Could not find videoId")
    ):
        return _YT_LIVE_NEGATIVE_TTL_SEC
    return 0.0


def _yt_live_memo_get(key: str) -> Optional[dict]:
    with _yt_live_memo_lock:
        hit = _yt_live_memo.get(key)
    if not hit:
        return None
    ts, ttl, payload = hit
    if (time.monotonic() - ts) >= ttl:
        return None
    return copy.deepcopy(payload)


def _yt_live_memo_put(key: str, payload: Optional[dict]) -> None:
    ttl = _yt_live_memo_ttl(payload)
    if not key or ttl <= 0.0:
        return
    with _yt_live_memo_lock:
        _yt_live_memo[key] = (time.monotonic(), ttl, copy.deepcopy(payload))
        if len(_yt_live_memo) > _YT_LIVE_MEMO_MAX:
            now = time.monotonic()
            for k, (ts, entry_ttl, _p) in list(_yt_live_memo.items()):
                if (now - ts) >= entry_ttl:
                    _yt_live_memo.pop(k, None)
            while len(_yt_live_memo) > _YT_LIVE_MEMO_MAX:
                oldest = min(_yt_live_memo.items(), key=lambda kv: kv[1][0])[0]
                _yt_live_memo.pop(oldest, None)


# The last videoId a handle resolved AS LIVE, process lifetime. It is the one
# thing the page scrape is asked for, and the scrape is 1 104-1 672 ms of a
# 4.9-6.1 s resolve, so a warm handle probes the remembered id first and skips
# the page fetch entirely when the answer is still live (measured 2026-11-01:
# a cold resolve that pays it 5 750 ms, the same handle answered off the
# remembered vid 302-940 ms). A changed broadcast is NOT trusted to this: an id
# that no longer answers live falls through to the scrape exactly as before.
_YT_LIVE_LAST_VID: dict[str, str] = {}
# Canonical page-owner id that validated the remembered video. The warm leg
# skips the /live scrape, so without this it has only the display name and
# refuses same-owner channels such as CellbitLives/"Cellbit Lives".
_YT_LIVE_LAST_CHANNEL_ID: dict[str, str] = {}


def _yt_live_last_vid(key: str) -> Optional[str]:
    return _YT_LIVE_LAST_VID.get(key)


def _yt_live_set_last_vid(key: str, vid: str) -> None:
    if not key or not vid:
        return
    with _yt_live_memo_lock:
        _YT_LIVE_LAST_VID[key] = vid
        while len(_YT_LIVE_LAST_VID) > _YT_LIVE_MEMO_MAX:
            _YT_LIVE_LAST_VID.pop(next(iter(_YT_LIVE_LAST_VID)), None)


def _yt_live_last_channel_id(key: str) -> Optional[str]:
    """Canonical owner id remembered for this handle's last validated live."""
    return _YT_LIVE_LAST_CHANNEL_ID.get(key)


def _yt_live_set_last_channel_id(key: str, channel_id: Optional[str]) -> None:
    if not key or not channel_id:
        return
    with _yt_live_memo_lock:
        _YT_LIVE_LAST_CHANNEL_ID[key] = channel_id
        while len(_YT_LIVE_LAST_CHANNEL_ID) > _YT_LIVE_MEMO_MAX:
            _YT_LIVE_LAST_CHANNEL_ID.pop(next(iter(_YT_LIVE_LAST_CHANNEL_ID)), None)


def clear_youtube_live_memo() -> None:
    """Drop the memo AND the remembered-vid hint (tests, cookie/auth change).

    It is not just a cache flush: the hint is what makes a warm resolve skip the
    page fetch, so calling this resets the handle to a cold resolve.
    """
    with _yt_live_memo_lock:
        _yt_live_memo.clear()
        _YT_LIVE_LAST_VID.clear()
        _YT_LIVE_LAST_CHANNEL_ID.clear()


def clear_negative_live_memo() -> int:
    """Drop every stored NEGATIVE answer (live answers stay). Returns how many.

    For the cases where the caller knows the world changed and a cached "not
    live" would be served wrongly: a channel the user just added / re-checked
    (routers.live.trigger_live_detection), and the tests that pin the lag.
    """
    with _yt_live_memo_lock:
        stale = [k for k, (_ts, _ttl, payload) in _yt_live_memo.items()
                 if not payload.get("url")]
        for k in stale:
            _yt_live_memo.pop(k, None)
    return len(stale)


def _yt_live_note_started(vid: str) -> None:
    """This id is live NOW: clear its backoff AND any negative answer naming it.

    The memo's negative window is 300 s (see _YT_LIVE_NEGATIVE_TTL_SEC), so a
    broadcast that comes up has to be able to erase the "not live" it was
    carrying — otherwise the window would delay exactly the case the old
    no-negative rule was protecting.
    """
    live_upcoming_backoff.note_started(vid)
    if not vid:
        return
    with _yt_live_memo_lock:
        for k, (_ts, _ttl, payload) in list(_yt_live_memo.items()):
            if payload.get("url"):
                continue
            if payload.get("videoId") == vid:
                _yt_live_memo.pop(k, None)


def youtube_live_info(handle: str, *, fast: bool = False) -> Optional[dict]:
    """Memoised front door: one extract per handle per 75 s.

    ``fast=True`` is the strip's detection path: it ignores the 300 s negative
    memo (a broadcast that just started must not inherit "was offline"), stops
    after the channel page + one InnerTube player probe, and never runs the
    13-29 s yt-dlp fallback. Positive answers are still memoised so the click
    that follows the badge lands on the same HLS URL.
    """
    key = _yt_live_memo_key(handle)
    cached = None if fast else _yt_live_memo_get(key)
    if cached is not None:
        logger.debug("youtube_live_info(%r): memo hit", handle)
        return cached
    # Single-flight: two callers asking at the same moment share one extract
    # instead of racing two InnerTube requests for the same answer.
    with _yt_live_memo_lock:
        lock = _yt_live_inflight.setdefault(key, threading.Lock())
    with lock:
        cached = None if fast else _yt_live_memo_get(key)
        if cached is not None:
            return cached
        payload = _youtube_live_info_uncached(handle, fast=fast)
        # A fast probe may only store a POSITIVE result: the 300 s negative
        # window is exactly the detection lag this path exists to remove.
        if not fast or (payload and payload.get("url")):
            _yt_live_memo_put(key, payload)
        if len(_yt_live_inflight) > _YT_LIVE_MEMO_MAX * 4:
            with _yt_live_memo_lock:
                _yt_live_inflight.pop(key, None)
        return copy.deepcopy(payload) if payload is not None else None


# Live extraction ORDER. InnerTube first (token-free, answers a live video with
# an HLS master in 2.3-3.5 s and never touches the yt-dlp gate), yt-dlp second.
#
# It used to be yt-dlp FIRST, on a measurement that still holds: the companion
# extension's cookie jar is what makes YouTube answer at all — same URL, same
# second, without cookies yt-dlp dies at "Sign in to confirm you're not a bot",
# with ``%APPDATA%\VOD.RIP\bridge-cookies\youtube.txt`` it returns ``is_live``
# True, and it also lists every per-itag rendition. But that ordering was bought
# with the global priority gate, and a live-status burst of 45 channels queues
# behind it: py-spy during the 2026-11-01 caedrel investigation showed
# live-warm_0..5 and live-platform_0..2 all blocked in
# ``ytdlp_guard.priority_lock.acquire`` while one preview extract held it. A
# channel InnerTube can answer is therefore answered by InnerTube, and yt-dlp
# stays what it always was — the fallback for what InnerTube will not serve.

# A preview's first frame is a DECODE event, not a byte event. Measured on this
# box 2026-10-30 (@gaules/live): the DVR manifest served 1080p60 and the popup
# burned 5 247-9 150 ms between the first appended fragment and the first
# painted frame, while the 360p rendition's fragment arrives in 244 ms and
# decodes trivially. Highest rendition at or below this height wins.
LIVE_PREVIEW_MAX_HEIGHT = 480
# Above the cap we still take the smallest available, because a large rendition
# is what costs the seconds; it is a ceiling on quality, never a floor.
def _attach_preview_renditions(
    payload: dict, low: Optional[dict], audio_fmt: Optional[dict]
) -> None:
    """Add the small rendition + audio the PREVIEW should open with.

    ``url`` stays the best stream: the live download route records archives at
    the best available quality and must not inherit the preview's ceiling.
    """
    if low and low.get("url"):
        payload["preview_url"] = low["url"]
        payload["preview_height"] = int(low.get("height") or 0)
    if audio_fmt and audio_fmt.get("url"):
        payload["audio_url"] = audio_fmt["url"]


def _live_preview_renditions(
    formats: list,
) -> tuple[Optional[dict], Optional[dict]]:
    """(video rendition for the preview, audio rendition) from a live format list."""
    videos = [
        f for f in formats
        if f.get("url")
        and int(f.get("height") or 0) > 0
        and f.get("vcodec") not in ("none",)
    ]
    audio = [
        f for f in formats
        if f.get("url") and f.get("acodec") not in ("none", None)
        and int(f.get("height") or 0) == 0
    ]
    low = None
    for f in videos:
        h = int(f.get("height") or 0)
        if h <= LIVE_PREVIEW_MAX_HEIGHT and (low is None or h > int(low.get("height") or 0)):
            low = f
    if low is None and videos:
        low = min(videos, key=lambda f: int(f.get("height") or 0))
    # AUDIO-ONLY ONLY. A muxed rendition listed as the audio track would play
    # its own video inside the EXT-X-MEDIA group (double decode, double sound).
    # YouTube's HLS rungs (91-94, 300/301) are all muxed, so this is normally
    # empty and the preview plays `preview_url` alone, with its own audio.
    return low, (audio[0] if audio else None)


def _live_preview_ladder(formats: list, opening: Optional[dict]) -> list:
    """Every rendition the preview may climb to, the OPENING rung first.

    The ceiling in `LIVE_PREVIEW_MAX_HEIGHT` answers "which rung does the popup
    OPEN on" — a preview's first frame is a decode event, and measured on this
    box 2026-10-30 (@gaules/live) the 1080p60 rung burned 5 247-9 150 ms to
    first paint while 360p took 244 ms. It was never an answer to "what quality
    may the viewer reach", but the code treated it as one: the master listed
    the small rung ALONE, so a live preview was permanently 480p — no ABR, no
    upgrade, no way for hls.js to climb once the stream settled.

    This is the ladder. The opening rung stays first because hls.js sorts by
    bitrate and starts on the lowest level regardless (`test_master_lowest_first`
    pins that), so listing the rest costs nothing at first frame and restores
    the quality the user actually asked for. `LIVE_PREVIEW_MAX_HEIGHT` keeps its
    meaning: it picks the rung that opens, never the rung that is allowed.
    """
    videos = [
        f for f in formats
        if f.get("url")
        and int(f.get("height") or 0) > 0
        and f.get("vcodec") not in ("none",)
    ]
    if not videos:
        return []
    by_height: dict = {}
    for f in videos:
        by_height.setdefault(int(f.get("height") or 0), f)
    opening_h = int((opening or {}).get("height") or 0)
    ordered = sorted(by_height.values(), key=lambda f: int(f.get("height") or 0))
    if opening_h:
        ordered.sort(key=lambda f: (int(f.get("height") or 0) != opening_h,
                                    int(f.get("height") or 0)))
    out = []
    for f in ordered:
        h = int(f.get("height") or 0)
        if not h:
            continue
        out.append({
            "height": h,
            "url": f["url"],
            "width": int(f.get("width") or 0) or int(h * 16 / 9),
            "tbr": float(f.get("tbr") or f.get("vbr") or 0),
            # A muxed rung carries its own audio; a video-only one needs the
            # EXT-X-MEDIA group, exactly as the single-rung master already did.
            "muxed": f.get("acodec") not in ("none", None),
        })
    return out


def _yt_live_probe(vid: str) -> Optional[dict]:
    """Ask InnerTube about the VIDEO, on the narrow live path.

    Not the channel URL: InnerTube answers None for anything that is not a
    video. `live_fast` tries one live client, then the three that actually
    answer a broadcast, and only then the full chain — see
    `youtube_innertube._LIVE_FAST_CLIENTS` for the per-client measurement.
    """
    try:
        from services.youtube_innertube import innertube_extract_info

        return innertube_extract_info(
            f"https://www.youtube.com/watch?v={vid}", timeout=20.0, live_fast=True
        )
    except Exception as exc:  # noqa: BLE001 — an extract miss is not a failure
        logger.debug("youtube_live_info: innertube failed for %s: %s", vid, exc)
        # NO VERDICT is not a verdict. Returning None here made a probe FAILURE
        # indistinguishable from "InnerTube says this video is not live", and the
        # caller below then let a yt-dlp backoff latch answer "Live has not
        # started yet" for a channel that was ON AIR - the measured in-app vs
        # clean-process divergence (R15: 12 317 ms, is_live=false, while three
        # other arms on the same handle answered live with an HLS master). The
        # sentinel is truthy but carries no is_live, so every
        # `info and _youtube_info_is_live(info)` check still reads it as "not live".
        return {"__probe_failed": True}


def youtube_payload_owned_by(
    info: Optional[dict], handle: str, page_channel_id: Optional[str] = None
) -> bool:
    """Does this live extract belong to the channel we asked about?

    THE INVARIANT THAT WAS MISSING (owner report 2026-11-20: "o youtube ta
    mostrando video vazado de outros lugares ... 'raul sena investidor' num
    podcast, no canal do titiltei"). `youtube_live_info` trusted whatever the
    /live page scrape or the remembered-vid leg returned, and `_yt_live_payload`
    stamped it with the requested handle. The archive watchdog then wrote a
    `kind='live'` row per answer, so four foreign broadcasts (Flow #673,
    Ticaracaticast EP 838, Golden Joystick Awards, a physics mock exam) were
    stored under `channel='titiltei'` on 2026-11-11 and served for nine days.

    `_YT_LIVE_PAGE_RE` matches a videoId ANYWHERE in the page - the same defect
    already recorded for @gaules on 2026-10-30 - so an offline channel's page
    can name someone else's broadcast. The check belongs where the payload is
    built: it covers the scrape, the InnerTube leg and the warm remembered-vid
    leg in one place.

    An extract that names nobody is ACCEPTED: absence of identity is not
    evidence of foreignness, and rejecting it would break every resolver that
    stops reporting the uploader.

    When ``page_channel_id`` is supplied, the uploader UC id in the player
    response is stronger evidence than a display name: InnerTube reports
    "Lofi Girl" for @LofiGirl, so the name check alone refused a live answer
    and sent every pass into a 13-29 s yt-dlp fallback (MEASURED 2026-11-27).
    The page id comes from the /live page already fetched for the videoId.
    """
    from services.youtube_service import _channel_handle

    if not isinstance(info, dict):
        return False
    wanted = _channel_handle(handle)
    if not wanted:
        return True
    player_channel_id = _channel_handle(info.get("channel_id"))
    if page_channel_id and player_channel_id:
        return player_channel_id == _channel_handle(page_channel_id)
    named = [
        _channel_handle(info.get(k))
        for k in ("uploader_id", "channel_url", "uploader_url", "channel", "uploader", "channel_id")
    ]
    named = [n for n in named if n]
    if not named:
        return True
    # A UC-id ask is answered by channel_id even when the handle-shaped fields
    # disagree (they carry display names in other languages).
    if wanted.startswith("uc"):
        if _channel_handle(info.get("channel_id")) == wanted:
            return True
    return wanted in named


def _yt_live_payload(
    info: dict, vid: str, handle: str, page_channel_id: Optional[str] = None
) -> Optional[dict]:
    """Payload for a confirmed-live extract, None when it lists no HLS rung.
    Best m3u8 at <=720p, ORDER-INDEPENDENT: the loop this replaces latched on
    the FIRST rendition whenever the list began with a low rung (`best is None`
    on entry one, and nothing above 720 could ever replace it), so the archive
    download took whatever the extract happened to list first — the same stream
    gave 144p or 1080p depending on list order.
    """
    if not youtube_payload_owned_by(info, handle, page_channel_id):
        logger.warning(
            "youtube_live_info(%r): refusing a live extract owned by %r "
            "(videoId %s, title %r) - the /live page named another channel",
            handle,
            (info or {}).get("uploader_id") or (info or {}).get("channel"),
            vid,
            (info or {}).get("title"),
        )
        return None

    formats = (info or {}).get("formats") or []
    candidates = [
        f for f in formats
        if f.get("protocol") in ("m3u8", "m3u8_native")
    ]
    graded = [f for f in candidates if int(f.get("height") or 0) > 0]
    capped = [f for f in graded if int(f.get("height") or 0) <= 720]
    best = max(
        capped or graded or candidates,
        key=lambda f: int(f.get("height") or 0),
        default=None,
    )
    if not best:
        return None
    low, audio_fmt = _live_preview_renditions(formats)
    payload = {
        "url": best["url"],
        "headers": dict(info.get("http_headers") or {}),
        "title": info.get("title") or handle,
        "viewers": info.get("viewer_count") or 0,
        "platform": "YouTube",
        # Real videoId — the archive watchdog stores it as video_id so archive
        # rows link to the actual video instead of a synthetic id.
        "videoId": vid,
        # Deterministic live frame for the strip tile (owner order 2026-11-23):
        # i.ytimg serves the current thumbnail for a live id, no extra request.
        "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
    }
    _attach_preview_renditions(payload, low, audio_fmt)
    ladder = _live_preview_ladder(formats, low)
    if len(ladder) > 1:
        payload["preview_ladder"] = ladder
    return payload


def _youtube_live_info_uncached(handle: str, *, fast: bool = False) -> Optional[dict]:
    """Return live-stream metadata dict or None if offline/unavailable.

    Resolves ``https://www.youtube.com/@{handle}/live`` → videoId, then
    attempts extraction via yt-dlp (which uses innertube when available).
    Returns None with a ``reason`` key when auth is missing (bot wall).

    ``fast=True`` stops after the InnerTube verdict: no yt-dlp fallback, no
    "not started" latch. ``probe_failed`` means NO verdict, which the caller
    must treat as unknown — never as "this channel is offline".
    """
    if not fast:
        import yt_dlp

        from services.ytdlp_guard import ytdlp_console_logger, ytdlp_js_runtimes

    def unknown(vid: str) -> dict:
        return {
            "reason": "Live status unknown (probe failed) - retrying",
            "videoId": vid,
            "probe_failed": True,
        }
    live_url = (
        f"https://www.youtube.com/channel/{handle}/live"
        if handle.startswith("UC")
        else f"https://www.youtube.com/@{handle.lstrip('@')}/live"
    )
    # WARM LEG: the page fetch exists only to DISCOVER the videoId, and it is
    # 1 104-1 672 ms of a 4.9-6.1 s resolve. A handle that resolved live before
    # therefore probes its remembered id first and skips the scrape entirely
    # when that id still answers live. MEASURED 2026-11-01, same probe, same
    # handle: cold (scrape + InnerTube) 5 750 ms vs remembered-vid 302-940 ms.
    # A finished broadcast is not trusted to the memory: an id that no longer
    # answers live falls through to the scrape below and costs the same as
    # before, plus one bounded probe.
    key = _yt_live_memo_key(handle)
    remembered = _yt_live_last_vid(key)
    warm_info: Optional[dict] = None
    probe_failed = False
    if remembered:
        info = _yt_live_probe(remembered)
        warm_info = info
        probe_failed = bool(info and info.get("__probe_failed"))
        if info and _youtube_info_is_live(info):
            payload = _yt_live_payload(
                info, remembered, handle, _yt_live_last_channel_id(key)
            )
            if payload:
                _yt_live_note_started(remembered)
                return payload
        if fast:
            return unknown(remembered) if probe_failed else None

    # Fetch the /live redirect page to get the actual videoId
    try:
        resp = _LIVE_HTTP.get(
            live_url,
            headers=youtube_http_headers(extra={"Accept-Language": "en-US,en;q=0.9"}),
            timeout=15,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        logger.debug("youtube_live_info(%r) page fetch failed: %s", handle, exc)
        return unknown("") if fast else {"reason": f"Page fetch failed: {exc}"}


    channel_match = _YT_LIVE_CHANNEL_ID_RE.search(resp.content or b"")
    page_channel_id = channel_match.group(1).decode() if channel_match else None
    _yt_live_set_last_channel_id(key, page_channel_id)
    vid_match = _YT_LIVE_PAGE_RE.search(resp.content or b"")
    if not vid_match:
        return {"reason": "Could not find videoId in live page"}

    vid = vid_match.group(1).decode()
    # EXTRACT THE /live URL, not the scraped id (measured 2026-10-30). The
    # page scrape matched a videoId from anywhere on the channel page — for
    # @gaules it returned `thCz3sGHzHQ` (the channel's latest VOD) while the
    # live broadcast was `Pu7xsoh-K6k`, so every badge poll extracted a
    # finished video and answered "Stream is not live" for a channel that was
    # ON AIR (yt-dlp on the /live URL: `is_live` True, 6 muxed HLS rungs
    # 144p-1080p). The tab extractor resolves the redirect itself and is the
    # only resolver that was right. `vid` stays for backoff bookkeeping until
    # the extract reports its own id.
    watch_url = live_url

    # Primary: app InnerTube — survives bot walls that kill yt-dlp (its
    # multi-client race + POT carries the live HLS manifest in streamingData).
    #
    # IT MUST BE ASKED ABOUT THE VIDEO, NOT THE CHANNEL. Measured 2026-11-01:
    # this leg was handed `watch_url`, which is `https://www.youtube.com/@h/live`
    # — a channel page — and InnerTube answers None for anything that is not a
    # video URL (870 ms to fail on the first handle, 3 ms on the next). So the
    # "primary" leg had never once worked, and every probe fell through to
    # yt-dlp, which is the single most contended lock in the process: py-spy on
    # the live API during this investigation put live-warm_0..5 and
    # live-platform_0..2 ALL blocked in `ytdlp_guard.priority_lock.acquire`
    # while one preview extract held the gate. That is why
    # /api/channels/live-status answered `stale: 45, live_tiles: 0` for four
    # minutes straight — the strip had no live tile to paint, so a live tile
    # (caedrel) could only ever report NO MEDIA.
    #
    # Asked about the SCRAPED id instead, the same channel answers live with an
    # HLS master and 7 rungs in 2.3-3.5 s with no gate involvement at all:
    #   SkyNews  page 1 241 ms + innertube 3 537 ms -> is_live True, hls 7 rungs 144-1080
    #   lofigirl page 1 287 ms + innertube 2 272 ms -> is_live True, hls 7 rungs 144-1080
    # A wrong scraped id is not a hazard here: a finished VOD answers
    # `is_live` False and falls through to yt-dlp exactly as before.
    # The scraped id is usually the one the hint above already asked about:
    # never pay for the same player request twice.
    info = warm_info if vid == remembered else None
    if vid != remembered:
        info = _yt_live_probe(vid)
        probe_failed = bool(info and info.get("__probe_failed"))
    if info and _youtube_info_is_live(info):
        # The stream is actually up: drop any backoff this id was carrying.
        _yt_live_note_started(vid)
        payload = _yt_live_payload(info, vid, handle, page_channel_id)
        if payload:
            _yt_live_set_last_vid(key, vid)
            return payload
    if fast:
        return unknown(vid) if probe_failed else None

    # A live that has not started must not be re-probed on the badge cadence.
    #
    # MEASURED: `ZvW6Id7tmHs` answered "Este evento ao vivo comecar em breve." 32
    # times in 4 h, one every ~126 s, and has 0 rows in the live archive
    # (H:\VOD.RIP-data\archive.db, 13,051 videos, read-only). Each probe was a
    # real yt-dlp egress charged to the same learned budget the owner's preview
    # is paced against, and it bought nothing: no video row, no stream.
    #
    # IT GATES YT-DLP ONLY, NEVER THE Primary LEG. The check used to sit above
    # InnerTube and return the not-started payload before either leg ran, which
    # made one recorded yt-dlp `LIVE_UPCOMING` outcome a veto on the WHOLE
    # handle — the exact in-app/clean-process divergence this function was
    # investigated for. MEASURED 2026-11-01, same box, one arm per process with
    # a clean memo: scrape seeded `note_not_started("Pu7xsoh-K6k")` on the live
    # @gaules id, then
    #   youtube_live_info("gaules") -> is_live FALSE in 2 121 ms,
    #   reason "Live has not started yet"
    # while three other arms on the same handle answered TRUE with an HLS
    # master (base 4 902-6 137 ms, priority_lock held 32 245 ms, AUTO pool
    # drained 13 063 ms). The running live API answered `is_live:false` at
    # 12 317 ms for the same reason: a latch from an earlier probe, not a
    # failed extract. Below InnerTube it keeps its whole purpose — no repeated
    # yt-dlp egress on a scheduled stream — and can no longer declare a live
    # channel offline, because a stream that IS live is answered above and
    # clears the latch with note_started().
    # A LATCH MAY SKIP THE YT-DLP LEG; IT MAY NEVER DECLARE A CHANNEL OFFLINE.
    # The latch is evidence that yt-dlp said `LIVE_UPCOMING` before. If InnerTube
    # produced no verdict THIS time, the honest answer is "unknown" and the next
    # poll retries (an unknown payload is not memoised: `_yt_live_memo_ttl` returns
    # 0.0 for it), instead of a `not_started` tile that hides a live broadcast.
    if fast:
        # No yt-dlp fallback on the detection path: it is the 13-29 s tail.
        return unknown(vid) if probe_failed else None
    if live_upcoming_backoff.is_backing_off(vid) and probe_failed:
        logger.info(
            "youtube_live_info(%r): live %s is latched as upcoming but InnerTube "
            "gave no verdict this probe - retrying instead of claiming offline",
            handle, vid,
        )
        return {
            "reason": "Live status unknown (probe failed) - retrying",
            "videoId": vid,
            "probe_failed": True,
        }
    if live_upcoming_backoff.is_backing_off(vid):
        retry_in = live_upcoming_backoff.retry_in(vid)
        exhausted = live_upcoming_backoff.is_exhausted(vid)
        if exhausted:
            logger.info(
                "youtube_live_info(%r): live %s has not started after %d probes — "
                "not polling it again until the channel is re-checked",
                handle, vid, live_upcoming_backoff.attempts(vid),
            )
        else:
            logger.debug(
                "youtube_live_info(%r): live %s has not started — next probe in "
                "%.0fs (attempt %d)",
                handle, vid, retry_in or 0.0, live_upcoming_backoff.attempts(vid),
            )
        return {
            "reason": (
                "Live has not started yet"
                + (" — polling stopped until this channel is re-checked"
                   if exhausted else "")
            ),
            "videoId": vid,
            "outcome": "live_upcoming",
            "not_started": True,
        }

    # Fallback: yt-dlp — wire the app's YouTube auth (cookies / PO
    # token / visitor data) or every live extract dies at the bot wall.
    from services.youtube_session import (
        apply_ytdlp_cookie_opts,
        ytdlp_extractor_args,
        youtube_session_from_settings,
    )

    yt_session = youtube_session_from_settings(video_id=vid)
    opts = {"quiet": True, "no_warnings": True}
    opts["logger"] = ytdlp_console_logger()
    opts["js_runtimes"] = ytdlp_js_runtimes()
    opts["extractor_args"] = ytdlp_extractor_args(yt_session)
    apply_ytdlp_cookie_opts(opts, yt_session)
    # Through the guard, not `yt_dlp.YoutubeDL` directly: the guard is where
    # `sanitize_ytdlp_opts` decides the po_token/fetch_pot and the remote
    # challenge-solver grant, where `_YTDLP_LOCK` keeps extracts serialised and
    # where rl_counter counts the request yt_gate throttles on. A direct
    # construction here silently skipped all four (found by
    # test_ytdlp_guard_single_funnel, 2026-10-28: the function was renamed to
    # `_youtube_live_info_uncached` and the stale baseline entry hid it).
    # Bind the MODULE, not the function: tests patch the seam on the module, and
    # a local name binding makes that patch invisible (the repo's own guard,
    # tests/test_guard_binding_seam.py, is what caught this).
    from services import ytdlp_guard

    try:
        with ytdlp_guard.guarded_youtube_dl(opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)
    except Exception as exc:
        # Classify FIRST: a live that has simply not started yet is an EXPECTED
        # condition (ytdlp_outcomes.LIVE_UPCOMING), not a bot wall and not a
        # defect. Recording it here is what starts the backoff, so the next
        # badge poll costs no token instead of paying for this answer again.
        code = ytdlp_outcomes.classify_exception(exc)
        if code == ytdlp_outcomes.LIVE_UPCOMING:
            attempts_so_far = live_upcoming_backoff.attempts(vid)
            live_upcoming_backoff.note_not_started(vid, attempts=attempts_so_far)
            logger.debug(
                "youtube_live_info(%r): live %s not started yet (attempt %d)",
                handle, vid, attempts_so_far + 1,
            )
            return {
                "reason": "Live has not started yet",
                "videoId": vid,
                "outcome": code,
                "not_started": True,
            }
        if code == ytdlp_outcomes.LIVE_OFFLINE:
            # "The channel is not currently live" - the answer yt-dlp's tab
            # extractor gives for a channel with no live right now, and the
            # line that repeated 558 times in 10.2 h of the 2026-11-01 log
            # (tmp/vodrip-devall-api.log). Conclusive, so the memo holds it for
            # the negative window: before this, every badge poll re-paid the
            # whole chain (~3-5 s of extract) to be told the same thing.
            return {
                "reason": "Channel is not currently live",
                "outcome": code,
                "not_started": False,
            }
        low = str(exc).lower()
        if "sign in" in low or "cookie" in low or "bot" in low or "unavailable" in low:
            return {"reason": f"Extraction unavailable (bot wall / auth needed): {exc}"}
        logger.debug("youtube_live_info(%r) extract failed: %s", handle, exc)
        return {"reason": f"Extraction failed: {exc}"}

    # A stream that is genuinely up: clear any backoff, so a live that finally
    # started is never held back by the ladder it climbed before it went live.
    # The extract's OWN id wins: a scrape can name a different video.
    vid = (info or {}).get("id") or vid
    _yt_live_note_started(vid)

    if not info or not info.get("is_live"):
        # Up but not a live stream (e.g. the /live redirect pointed at a VOD,
        # or the broadcast already finished). Deliberately NOT a not-started
        # live: no backoff is started for it, and any stale one was cleared
        # above. The payload shape is unchanged — test_live_capture asserts it
        # exactly, and callers branch on "reason".
        return {"reason": "Stream is not live"}

    payload = _yt_live_payload(info, vid, handle, page_channel_id)
    if not payload:
        return {"reason": "No suitable HLS format found"}
    _yt_live_set_last_vid(key, vid)
    return payload


# ---------------------------------------------------------------------------
# DVR / HLS stream recording via ffmpeg
# ---------------------------------------------------------------------------


def download_live_stream(
    url: str,
    output_path: str,
    *,
    headers: Optional[dict] = None,
    cancel_event: threading.Event,
    pause_event: Optional[threading.Event] = None,
    progress_hook: Optional[callable] = None,
    register_abort: Optional[callable] = None,
    register_temp_dir: Optional[callable] = None,
    dvr_start_sec: float = 0.0,
    duration_sec: Optional[float] = None,
    **kwargs,
) -> str:
    """Record an HLS live stream to *output_path* until *cancel_event* is set.

    `dvr_start_sec` seeks into the retained DVR window (0 = live edge), and a
    positive `duration_sec` stops the capture after that many seconds. Both are
    used when the source VOD is walled and the same broadcast is available as a
    currently-running stream on another platform.
    """
    # pylint: disable=unused-argument
    del pause_event, register_abort, register_temp_dir, kwargs

    ffmpeg = _resolve_ffmpeg_exe()
    cmd = [ffmpeg, "-y"]

    # Start at the live edge of HLS playlists rather than the oldest segment.
    cmd.append("-live_start_index")
    cmd.append("-1")
    if dvr_start_sec > 0:
        # Input-side seek into the retained DVR window of the live playlist.
        cmd.extend(["-ss", f"{float(dvr_start_sec):.3f}"])

    # Pass custom headers via a single -headers string.
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in sorted((headers or {}).items()))
    if header_lines:
        cmd.extend(["-headers", header_lines])

    # `-movflags +frag_keyframe+empty_moov` WOULD MAKE EVERY FRAME PLAYABLE
    # WITHOUT A TRAILER, but the capture path's own contract is a normal MP4, so
    # the graceful stop below is the fix (changing the container would change
    # what every reader of the file expects).
    cmd.extend(["-i", url, "-c", "copy", "-f", "mp4", output_path])

    proc = hidden_spawn.Popen(
        cmd,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.PIPE,
    )
    register_child_pid(proc.pid)

    # Pipe stderr reader thread — parse time= progress
    _stderr_buf: list[bytes] = []

    def _reader() -> None:
        for line in iter(proc.stderr.readline, b""):  # type: ignore[union-attr]
            _stderr_buf.append(line)
            if progress_hook is not None:
                _emit_progress(line, progress_hook)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    started = time.monotonic()
    try:
        while True:
            if cancel_event.wait(timeout=1.0):
                break
            if proc.poll() is not None:
                break
            if duration_sec and time.monotonic() - started >= float(duration_sec):
                break
    finally:
        # AN MP4 WITH NO TRAILER IS NOT A FILE, IT IS A PREFIX.
        #
        # MEASURED 2026-11-15 by the download audit: every live capture on all
        # three platforms produced an unplayable file. `find(b"moov") == -1` on
        # Twitch (15.2 MB), Kick (20.7 MB) and YouTube (1.8 MB); `ffprobe` said
        # "moov atom not found" on all three. The cause is THIS line: ffmpeg was
        # killed with `taskkill /F /T`, so it never wrote the `moov` atom that
        # only lands on a clean exit. Proven it is the kill and not the source:
        # the identical command line run to completion on the same Kick master
        # exits rc=0 with `moov` at 99.80 % of a readable 1080p60 file.
        #
        # ffmpeg reads both `q` and SIGINT as "finalize and exit"; `q` on stdin
        # is the portable one and needs no console. So: ask, wait, and only then
        # force. `_kill_pid` stays as the fallback for a wedged child, which is
        # what a force-kill is actually for.
        if proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"q")
                    proc.stdin.flush()
            except (OSError, ValueError):
                logger.debug("live-capture: could not ask ffmpeg to stop cleanly", exc_info=True)
            try:
                proc.wait(timeout=15)
            except sp.TimeoutExpired:
                logger.info(
                    "live-capture: ffmpeg did not finalize in 15 s, forcing pid=%d",
                    proc.pid,
                )
        # Only force what is still alive: an exited child has no PID worth
        # killing, and `_kill_pid`'s identity guard logs "not ffmpeg" for a
        # recycled PID, which reads like a failure on a clean stop.
        if proc.poll() is None:
            _kill_pid(proc.pid)
        try:
            proc.wait(timeout=10)
        except sp.TimeoutExpired:
            logger.warning("live-capture: pid=%d survived the force kill", proc.pid)
        unregister_child_pid(proc.pid)

    # Log any stderr diagnostics
    stderr_text = b"".join(_stderr_buf).decode("utf-8", "replace")
    if stderr_text.strip():
        logger.debug("ffmpeg live-capture stderr (%s):\n%s", output_path, stderr_text.strip())

    return output_path


def _emit_progress(line: bytes, hook: Optional[Callable[[dict], None]]) -> None:
    """Parse ffmpeg ``time=HH:MM:SS.MS`` line and call *hook*."""
    if hook is None:
        return
    raw = line.decode("utf-8", "replace")
    m = re.search(r"time=(\d+):(\d+):(\d+)\.(\d+)", raw)
    if not m:
        return
    h, mi, s, ms = int(m[1]), int(m[2]), int(m[3]), int(m[4])
    secs = h * 3600 + mi * 60 + s + ms / 100
    hook({
        "status": "downloading",
        "percent": 0,
        "speed": f"live {secs}s",
        "eta_seconds": None,
    })
