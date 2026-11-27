"""Twitch metadata via the public GQL API (fast — no yt-dlp)."""

from __future__ import annotations

import json
import logging

from services import rl_counter
# The MODULE, never the name. This import used to sit INSIDE
# _twitch_vod_playback_for_estimate, as `from services.ytdlp_guard import
# guarded_youtube_dl` — a function-local BINDING of the name, which is the
# exact shape of the defect this comment exists to prevent:
# `monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", stub)` is the one
# process-wide seam, and a binding silently bypasses it, so a test that
# patched the consumer attribute looked correct while this call reached the
# REAL extractor and issued a live network request to twitch.tv. Reading the
# attribute off the module resolves it at call time, so one patch intercepts
# every egress here. See archive_ytdlp.py:41 and
# backend/tests/test_guard_binding_seam.py.
from services import ytdlp_guard
from services.http_fingerprint import twitch_http_headers
import random
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode, urljoin

# Imported at module scope: rate_budget pulls NOTHING from services at module
# scope (its archive_db use is lazy and guarded), so this cannot cycle.
from services.rate_budget import MAX_AUTO_WAIT_S, acquire, note_limit

logger = logging.getLogger(__name__)

TWITCH_GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"

_RESOLUTION_CANDIDATES = [
    ("chunked", 1080, 60, 9_000_000),
    ("1440p60", 1440, 60, 10_000_000),
    ("1080p60", 1080, 60, 6_000_000),
    ("720p60", 720, 60, 3_000_000),
    ("480p30", 480, 30, 600_000),
    ("360p30", 360, 30, 400_000),
    ("160p30", 160, 30, 200_000),
]
'''Pre-defined Twitch quality tiers from highest to lowest.  Source-quality
"chunked" is tried first; only resolutions that respond 200 are included.
Bandwidth values are sensible estimates; the variant playlist itself carries
actual BANDWIDTH when fetched.  (no realtime m3u8 parse for
bandwidth — probes are cheap enough.)
'''
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"

# The playback-token query sits on the COLD VOD click path, ahead of everything
# else, and it had no budget of its own: `_gql_persisted` opens with timeout=20,
# so one stalled token call could own 20 s of a 3 s preview budget — and because
# the call was UNGUARDED inside `_resolve_vod_playback_uncached`, a stall did not
# even fall through to the cloudfront bypass, it failed the whole resolve.
#
# Measured 2026-10-28 (`vod resolve phases`, 12 cold resolves): a healthy split is
# `gql_ms` 312-547 against `usher_ms` 250-594, so the token is a THIRD of the
# resolve; one resolve read `gql_ms=3234 total_ms=3484` — the token alone was the
# entire preview budget, with six variants ready the moment it answered.
# 4.0 s matches `_UPSTREAM_PLAYLIST_TTFB_SEC` in the preview proxy: past that a
# preview misses its budget anyway, and the bypass is a fair second try rather
# than a 20 s wait.
_GQL_PLAYBACK_TOKEN_TIMEOUT_SEC = 4.0

# The bypass asks a DIFFERENT query (`_get_vod_meta_sync` -> `_gql_request`), and
# that one had no budget either: `_gql_request` opened with `timeout=20`. Measured
# 2026-10-28 by forcing the token budget to 50 ms on the running app: the guard
# fired exactly as designed ("playback token failed ... trying the cloudfront
# bypass") and then the BYPASS hung for the next 30 s, its metadata call waiting on
# the same degraded GQL. A fallback that can cost six times the budget is not a
# fallback. The probe pass that follows is already parallel (<=8 workers, 10 s
# each), so with this bound the whole failing path is <= ~14 s instead of ~30 s.
_GQL_VOD_META_TIMEOUT_SEC = 4.0

# ONE opener for every outbound call in this module (GQL, Usher, cloudfront).
#
# Measured 2026-10-13 with py-spy against a silent API process. The MainThread was
# idle in asyncio _poll (the loop was fine) while a worker held the GIL in:
#
#   Thread "live-platform_0" (active+gil):
#       _load_windows_store_certs (ssl.py:588)
#       load_default_certs (ssl.py:596)
#       create_default_context (ssl.py:775)
#       __init__ (http/client.py:1437)
#       urlopen (urllib/request.py:216)
#       _gql_request (twitch_gql_service.py:751)
#
# The fix is NOT a purpose-built OpenerDirector: on this Python urllib.request
# already caches its default opener in a module-level global, so the per-call
# cert-store enumeration above only happens when a caller passes a fresh
# context= every time — which nothing here does. What a private opener DOES
# cost is a second patch seam: the cookie-bridge consumer tests patch
# urllib.request.urlopen, while the twitch rate tests patch _GQL_OPENER.open.
# A static OpenerDirector answered to only one of them and the other test's
# requests escaped to the real network. The shim keeps both seams live: open()
# resolves urllib.request.urlopen at call time, so a patch on either name
# intercepts every request — while urllib's own cache keeps the certificate
# store enumerated once per process, as the measurement above requires.
class _SharedGqlOpener:
    """urllib shim — see the provenance note above."""

    def open(self, req, timeout=20):
        return urllib.request.urlopen(req, timeout=timeout)


_GQL_OPENER = _SharedGqlOpener()


class TwitchVodUnavailable(RuntimeError):
    """No Twitch VOD playback path worked (sub-only / geo-restricted / removed).

    Raised instead of silently falling into a slow yt-dlp extract that would
    reproduce the same failure — the caller surfaces it immediately.
    """


def _chansub_blocks_every_rendition(token_value: str) -> bool:
    """Does this playback token restrict EVERY rendition (a sub-only VOD)?

    The token carries its own verdict in `chansub.restricted_bitrates`; a free
    VOD answers with an empty list. MEASURED 2026-11-10 on `cellbit`
    2882165083: `["160p30","360p30","480p30","720p60","audio_only","chunked"]`
    - audio AND the chunked transport both listed, which is what "nothing is
    playable" looks like in this field. Requiring both keeps the predicate from
    firing on a VOD that merely hides a high tier from a non-subscriber.
    """
    try:
        raw = json.loads(str(token_value or "") or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    restricted = ((raw or {}).get("chansub") or {}).get("restricted_bitrates") or []
    if not isinstance(restricted, list):
        return False
    lowered = {str(item or "").strip().lower() for item in restricted}
    return "audio_only" in lowered and "chunked" in lowered


CLIPS_CARDS_USER_HASH = "90c33f5e6465122fba8f9371e2a97076f9ed06c6fed3788d002ab9eba8f91d88"
CLIP_ACCESS_TOKEN_HASH = "993d9a5131f15a37bd16f32342c44ed1e0b1a9b968c6afdb662d2cddd595f6c5"
CLIP_ACCESS_TOKEN_HASH_COBALT = "36b89d2507fce29e5ca551df756d27c1cfe079e2609642b4390aa4c35796eb11"  # cobalt twitch.js — fallback for PersistedQueryNotFound
VOD_PLAYBACK_TOKEN_HASH = "ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9"

# Deep-paging ceilings for the anonymous GQL channel lists.
#  - Videos connection: cursor pages of 100 (sort: TIME). Bound the crawl at
#    1000 (10 pages) so show-more terminates; a channel with more keeps
#    has_more=true until the page request crosses the ceiling, then has_more
#    goes false instead of looping forever.
#  - Clips connection: documented to cap around ~1100 nodes; the crawler's
#    max_pages already bounds it (5 pages recent, 10 era, 3 ALL_TIME).
# the anonymous GQL path is the fast no-auth route; if a channel
# needs deeper lists than these ceilings, the upgrade path is the official
# Helix API (cursor + 100/page, no documented node cap).
TWITCH_VIDEOS_CEILING = 1000
TWITCH_CLIPS_CEILING = 1000

CHANNEL_VIDEOS_QUERY = """
query ChannelVideos($login: String!, $first: Int!, $after: Cursor) {
  user(login: $login) {
    videos(first: $first, after: $after, sort: TIME) {
      pageInfo { hasNextPage endCursor }
      edges {
        node {
          id
          title
          createdAt
          lengthSeconds
          viewCount
          previewThumbnailURL(width: 320, height: 180)
          language
          broadcastType
        }
      }
    }
  }
}
"""

CLIP_INFO_QUERY = """
query ClipMetadata($slug: ID!) {
  clip(slug: $slug) {
    id
    slug
    title
    durationSeconds
    videoOffsetSeconds
    viewCount
    createdAt
    thumbnailURL
    videoQualities {
      quality
      sourceURL
      frameRate
    }
    video {
      id
    }
    broadcaster {
      login
      displayName
    }
  }
}
"""

VIDEO_INFO_QUERY = """
query VideoMetadata($id: ID!) {
  video(id: $id) {
    id
    title
    createdAt
    lengthSeconds
    viewCount
    previewThumbnailURL(width: 320, height: 180)
    game {
      displayName
    }
    owner {
      displayName
      login
    }
  }
}
"""

VOD_META_QUERY = """
query SubOnlyVideoMeta($id: ID!) {
  video(id: $id) {
    broadcastType
    createdAt
    seekPreviewsURL
    owner {
      login
    }
  }
}
"""


def _format_duration(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _iso_ts(value: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp to epoch seconds (None on failure)."""
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _extract_clip_slug(url_or_slug: str) -> Optional[str]:
    raw = (url_or_slug or "").strip()
    if not raw:
        return None
    m = re.search(r"clips\.twitch\.tv/([^/?#]+)", raw, re.I)
    if m:
        return m.group(1)
    m = re.search(r"twitch\.tv/[^/]+/clip/([^/?#]+)", raw, re.I)
    if m:
        return m.group(1)
    if "/" not in raw and "?" not in raw and "#" not in raw:
        return raw
    return None


def _qualities_from_gql(video_qualities: List[dict]) -> List[str]:
    labels: List[str] = []
    for q in video_qualities or []:
        try:
            height = int(q.get("quality") or 0)
        except (TypeError, ValueError):
            continue
        if height <= 0:
            continue
        fps = q.get("frameRate")
        try:
            fps_suffix = "60" if fps and float(fps) > 30 else ""
        except (TypeError, ValueError):
            fps_suffix = ""
        label = f"{height}p{fps_suffix}"
        if label not in labels:
            labels.append(label)
    labels.sort(key=lambda s: int(re.search(r"\d+", s).group()), reverse=True)
    return labels


def _clip_progressive_formats(video_qualities: List[dict]) -> List[Dict[str, Any]]:
    """Format dicts compatible with preview_service progressive variant picking."""
    out: List[Dict[str, Any]] = []
    for q in video_qualities or []:
        try:
            height = int(q.get("quality") or 0)
        except (TypeError, ValueError):
            continue
        url = (q.get("sourceURL") or "").strip()
        if not height or not url:
            continue
        out.append({
            "height": height,
            "url": url,
            "ext": "mp4",
            "protocol": "https",
            "tbr": float(height),
        })
    out.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return out


def _fetch_clip_node(url_or_slug: str, source: str = "user") -> Dict[str, Any]:
    slug = _extract_clip_slug(url_or_slug)
    if not slug:
        raise ValueError(f"Not a Twitch clip URL or slug: {url_or_slug}")
    data = _gql_request(CLIP_INFO_QUERY, {"slug": slug}, source=source)
    node = data.get("clip")
    if not node:
        # `data: {}` IS NOT THE SAME FACT AS "the clip does not exist", AND
        # CONFLATING THEM MARKED A LIVE CLIP AS DELETED (measured 2026-11-15).
        #
        # The GQL answer can carry no `clip` key at all: `_gql_request` returns
        # `body.get("data") or {}`, so a NULL data payload — a soft throttle, a
        # persisted-query miss, anything that answers 200 without the field —
        # arrives here as `{}`, and the line below then raised
        # `RuntimeError("Twitch clip not found: <slug>")`. `vod_availability`
        # classifies that exact string as TERMINAL, so the verdict was written to
        # `videos.vod_unavailable_at` and the product answered 404 from then on.
        # Measured on a real saved clip: POST answered 404 while
        # `https://clips.twitch.tv/<slug>` answered 200, and no code path could
        # ever clear it.
        #
        # A CLIP IS TREATED AS GONE ONLY WHEN THE GQL NAMES IT. The response's
        # own `clip` field answered null is Twitch saying "no such clip"; an
        # absent FIELD is this transport not being able to say. So: an explicit
        # `"clip" in data` with a falsey value is terminal; a missing key is a
        # transient failure the caller may retry.
        if "clip" in data:
            raise RuntimeError(f"Twitch clip not found: {slug}")
        raise RuntimeError(
            f"Twitch GQL answered no clip field for {slug} (transient, not a verdict)"
        )
    return node


def get_clip_info_sync(url_or_slug: str, source: str = "user") -> Dict[str, Any]:
    """Return Twitch clip metadata via GQL (~0.3-1s, no yt-dlp).

    *source* defaults to "user" for the same reason as `get_video_info_sync`:
    this is a single clip a person is waiting on, never bulk background work."""
    node = _fetch_clip_node(url_or_slug, source=source)
    slug = str(node.get("slug") or _extract_clip_slug(url_or_slug) or "")
    broadcaster = node.get("broadcaster") or {}
    login = broadcaster.get("login") or broadcaster.get("displayName")
    duration = node.get("durationSeconds")
    qualities = _qualities_from_gql(node.get("videoQualities") or [])
    clip_url = f"https://clips.twitch.tv/{slug}" if slug else url_or_slug
    from services.size_estimate import enrich_info_dict

    payload = {
        "id": str(node.get("id") or slug),
        "title": node.get("title") or "Untitled",
        "uploader": broadcaster.get("displayName") or login,
        "channel": login,
        "duration": duration,
        "duration_string": _format_duration(duration),
        "thumbnail": node.get("thumbnailURL"),
        "views": node.get("viewCount"),
        "webpage_url": clip_url,
        "qualities": qualities,
        "platform": "Twitch",
        "created_at": node.get("createdAt"),
        "content_kind": "clip",
        "vod_id": ((node.get("video") or {}).get("id") if isinstance(node.get("video"), dict) else None),
        "offset_sec": node.get("videoOffsetSeconds"),
    }
    # Probe signed CloudFront URLs for accurate size estimates. Unsigned sourceURL
    # values redirect/403 from CloudFront, so the HEAD probe must use sig/token.
    try:
        signed_variants = get_clip_signed_variants_sync(slug or url_or_slug)
    except Exception:
        signed_variants = []
    enrich_info_dict(
        payload,
        progressive_variants=signed_variants or (node.get("videoQualities") or []),
        is_clip=True,
    )
    return payload


def get_clip_progressive_variants_sync(url_or_slug: str) -> List[Dict[str, Any]]:
    """Progressive MP4 variants for Twitch clip preview (~0.3-1s)."""
    node = _fetch_clip_node(url_or_slug)
    return _clip_progressive_formats(node.get("videoQualities") or [])


def _signed_clip_progressive_formats(
    video_qualities: List[dict],
    sig: str,
    token: str,
) -> List[Dict[str, Any]]:
    """Same as _clip_progressive_formats but appends playback-access query params."""
    out: List[Dict[str, Any]] = []
    for q in video_qualities or []:
        try:
            height = int(q.get("quality") or 0)
        except (TypeError, ValueError):
            continue
        url = (q.get("sourceURL") or "").strip()
        if not height or not url:
            continue
        signed_url = f"{url}?{urlencode({'sig': sig, 'token': token})}"
        out.append({
            "height": height,
            "url": signed_url,
            "ext": "mp4",
            "protocol": "https",
            "tbr": float(height),
        })
    out.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return out


def get_clip_signed_variants_sync(
    url_or_slug: str, *, source: str = "user"
) -> List[Dict[str, Any]]:
    """Fast, signed progressive MP4 variants for a Twitch clip.

    Uses the public ``VideoAccessToken_Clip`` persisted query so the returned
    URLs include the ``sig``/``token`` query params required by CloudFront.

    ``source`` DEFAULTS TO ``"user"``, AND THAT IS THE CALLER'S CONTRACT, NOT A
    RANKING. This function has three callers and all of them sit on a human's
    critical path: the preview resolve that answers the owner's click, the
    hover warm, and the clip-list warm. The rate governor's ``auto`` pool makes
    a caller SLEEP up to `MAX_AUTO_WAIT_S` when the learned budget is dry
    (`rate_budget.acquire` -> `_governor_admit`), and measured 2026-11-15 the
    default ``auto`` here put that sleep inside the click: four clips measured
    through the falsifier alternated 3 141 / 305 / 3 120 / 314 ms of
    `ready` while the identical API calls answered in 15-16 ms, and the API log
    showed `session_resolved server_ms=15` beside a 3 s client-side wait — the
    resolve thread was parked in the governor, not slow. A background crawl
    that reuses this helper must pass ``source="auto"`` explicitly and keep the
    pacing; an interactive resolve must never inherit it.
    """
    slug = _extract_clip_slug(url_or_slug)
    if not slug:
        raise ValueError(f"Not a Twitch clip URL or slug: {url_or_slug}")
    data = _gql_persisted_with_fallback(
        "VideoAccessToken_Clip",
        CLIP_ACCESS_TOKEN_HASH,
        CLIP_ACCESS_TOKEN_HASH_COBALT,
        {"slug": slug, "platform": "web"},
        source=source,
    )
    clip = data.get("clip")
    if not clip:
        # Same distinction as `_fetch_clip_node`: an ABSENT field is a transport
        # answer, not a verdict about the clip. Only an explicit null `clip` is
        # Twitch saying the clip does not exist (measured 2026-11-15: the two
        # conflated forms marked a live clip as deleted and answered 404 forever).
        if "clip" in data:
            raise RuntimeError(f"Twitch clip not found: {slug}")
        raise RuntimeError(
            f"Twitch GQL answered no clip field for {slug} (transient, not a verdict)"
        )
    token_data = clip.get("playbackAccessToken") or {}
    sig = token_data.get("signature")
    token = token_data.get("value")
    if not sig or not token:
        raise RuntimeError(f"Twitch clip access token missing: {slug}")
    return _signed_clip_progressive_formats(
        clip.get("videoQualities") or [], sig, token
    )


_HLS_STREAM_INF_RE = re.compile(r"#EXT-X-STREAM-INF[\s\S]*?\n([^#\n].*)", re.IGNORECASE)
_HLS_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_HLS_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
_HLS_FRAMERATE_RE = re.compile(r"FRAME-RATE=([\d.]+)", re.IGNORECASE)


def _parse_hls_master_variants(master_url: str, master_text: str) -> List[Dict[str, Any]]:
    """Parse variant URLs and heights from a Twitch HLS master playlist."""
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for block in master_text.split("#EXT-X-STREAM-INF")[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        info_line = lines[0]
        url_line = ""
        for line in lines[1:]:
            stripped = line.strip()
            if stripped:
                url_line = stripped
                break
        if not url_line:
            continue
        variant_url = url_line if url_line.startswith("http") else urljoin(master_url, url_line)
        if variant_url in seen:
            continue
        seen.add(variant_url)
        m = _HLS_RESOLUTION_RE.search(info_line)
        height = int(m.group(2)) if m else 0
        bw = _HLS_BANDWIDTH_RE.search(info_line)
        fr = _HLS_FRAMERATE_RE.search(info_line)
        nm = re.search(r'NAME="([^"]+)"', info_line)
        out.append({
            "height": height,
            "url": variant_url,
            "ext": "mp4",
            "protocol": "m3u8_native",
            # codecs/tbr/fps let size_estimate treat these like yt-dlp formats
            "vcodec": "h264",
            "acodec": "mp4a.40.2",
            "tbr": (int(bw.group(1)) / 1000.0) if bw else None,
            "fps": float(fr.group(1)) if fr else None,
            # 'audio_only_64' etc. — lets the transcribe worker pick the
            # audio-only variant for at-transcribe-time downloads.
            "name": nm.group(1) if nm else "",
        })
    out.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return out


def _get_vod_meta_sync(
    vod_id: str, token_refused: bool = True, *, source: str = "auto"
) -> dict:
    """Fetch video metadata needed for cloudfront CDN bypass.

    Twitch answers this inline (non-persisted) query even for sub-only VODs.
    Returns the ``video`` dict (or raises).
    """
    data = _gql_request(
        VOD_META_QUERY,
        {"id": vod_id},
        source=source,
        timeout=_GQL_VOD_META_TIMEOUT_SEC,
    )
    video = (data or {}).get("video") or {}
    if not video.get("seekPreviewsURL"):
        if not token_refused:
            # The caller DID get a playback token from Twitch (Usher merely
            # failed to answer), so this id is not proven dead - only its CDN
            # path is missing. Stay non-terminal so the caller can fall back
            # to yt-dlp. Reviewer finding 2026-10-11 (gpt): a missing
            # seekPreviewsURL alone is not proof of an unplayable VOD; it is
            # proof only when Twitch also refused the playback token.
            raise RuntimeError(f"VOD {vod_id} has no seekPreviewsURL")
        # Twitch ANSWERED this query and reports no CDN path for the id, AND
        # refused to issue a playback token (this function is only reached
        # when `sig`/`token` were absent, or after Usher rejected the
        # playlist): the VOD is removed, expired, or has no playable source.
        # That is terminal, not transient. A bare RuntimeError here made the
        # preview path fall through to a yt-dlp extract that reproduced the
        # same verdict ~19s later as an HTTP 500 (measured 2026-10-11 on VOD
        # 2883275549: token signature absent, no seekPreviewsURL, then
        # "[twitch:vod] ... does not exist", and the client retried the 500
        # twice more). TwitchVodUnavailable is the type the transcribe lane
        # already treats as terminal, so the preview lane now agrees with it.
        raise TwitchVodUnavailable(
            f"Twitch VOD {vod_id} is unavailable — Twitch reports no playable "
            "source for it (removed, expired, or sub-only)"
        )
    return video


def _resolve_cloudfront_variants(vod_id: str, video_data: dict) -> List[Dict[str, Any]]:
    """Probe cloudfront CDN for working VOD variant playlists.

    Mirror of the TwitchNoSub userscript approach — no access token needed.
    Uses ``seekPreviewsURL`` metadata to reconstruct CDN paths, then probes
    each quality tier.  Only responsive URLs are returned.

    Returns the same format as ``_parse_hls_master_variants``:
    ``[{url, height, width, tbr, fps, protocol, vcodec, acodec, ext}, ...]``.
    """
    seek_url = video_data.get("seekPreviewsURL", "")
    m = re.match(r"(https?://[^/]+)/([^/]+)/storyboards/", seek_url)
    if not m:
        raise RuntimeError(f"Cannot parse seekPreviewsURL: {seek_url}")
    domain = m.group(1)
    vod_special_id = m.group(2)
    broadcast_type = (video_data.get("broadcastType") or "").upper()
    owner = video_data.get("owner") or {}
    channel_login = (owner.get("login") or "").lower()
    created_at = video_data.get("createdAt") or ""

    is_highlight = broadcast_type == "HIGHLIGHT"

    def _variant_url(res_key: str) -> str:
        if is_highlight:
            return f"{domain}/{vod_special_id}/{res_key}/highlight-{vod_id}.m3u8"
        return f"{domain}/{vod_special_id}/{res_key}/index-dvr.m3u8"

    # Candidate URLs: the standard path first, then the upload-non-partner
    # path (needs channel_login + vod_id) — probed in ONE parallel pass.
    candidates: List[Tuple[str, int, int, int, str]] = [
        (res_key, height, fps, tbr, _variant_url(res_key))
        for res_key, height, fps, tbr in _RESOLUTION_CANDIDATES
    ]
    if channel_login and not is_highlight:
        candidates.extend(
            (
                res_key,
                height,
                fps,
                tbr,
                f"{domain}/{channel_login}/{vod_id}/{vod_special_id}/{res_key}/index-dvr.m3u8",
            )
            for res_key, height, fps, tbr in _RESOLUTION_CANDIDATES
        )

    def _responsive(url: str) -> bool:
        try:
            req = urllib.request.Request(url, headers=twitch_http_headers())
            with _GQL_OPENER.open(req, timeout=10) as r:
                return r.status == 200 and bool(r.read(65536))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError):
            return False

    # the old loop probed up to 14 URLs SEQUENTIALLY with 10s
    # timeouts — a sub-only VOD drained 70-140s behind the play button.
    # Parallel probe caps the drain at ~10s while every responsive tier is
    # still returned (quality selection preserved).
    #
    # TWO WAVES, not one flat pass (measured 2026-10-30: `cf_ms` 1 594-4 515 ms
    # on the cloudfront path, and that path is what a cold first click on a
    # sub-only VOD pays). The upload-non-partner URLs only exist for videos
    # uploaded outside the standard CDN layout, so on every ordinary VOD the 7
    # extra probes are dead weight that the two waves below no longer pay —
    # unless the standard layout is dead, where they are the whole point.
    def _probe(group: List[Tuple[str, int, int, int, str]]) -> List[Tuple[Tuple[str, int, int, int, str], bool]]:
        if not group:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(group))) as pool:
            return list(zip(group, pool.map(_responsive, [c[4] for c in group])))

    standard = candidates[: len(_RESOLUTION_CANDIDATES)]
    partner = candidates[len(_RESOLUTION_CANDIDATES):]
    probed = _probe(standard)
    if not any(ok for _, ok in probed):
        probed.extend(_probe(partner))

    variants: List[Dict[str, Any]] = []
    seen_heights: set = set()
    for (res_key, height, fps, tbr, url), ok in probed:
        if not ok or height in seen_heights:
            continue
        seen_heights.add(height)
        variants.append({
            "url": url,
            "height": height,
            "width": int(height * 16 / 9) if height else 0,
            "tbr": tbr,
            "fps": fps,
            "protocol": "m3u8_native",
            "vcodec": "h264",
            "acodec": "mp4a.40.2",
            "ext": "mp4",
        })

    if not variants:
        raise TwitchVodUnavailable(
            f"Twitch VOD {vod_id} has no playable stream — it is sub-only, "
            "geo-restricted, or removed (log in with Twitch cookies and retry)"
        )

    return variants


# --- short-lived VOD playback cache (cold-start probe) -----------------------------------------
#
# Resolving a Twitch VOD playback URL is TWO serial upstream round trips (GQL
# PlaybackAccessToken, then Usher) and it sat in front of the first frame:
# measured 2026-10-27 on the vod arm — create 1166 ms, resolve poll 838 ms,
# master 133 ms, 430 KB media playlist 220 ms, first fragment 242 ms = 3423 ms,
# i.e. the resolve alone was two thirds of a preview that missed a 3000 ms budget
# it otherwise clears by a wide margin. The resolve is also the only part of that
# chain with multi-second outliers (2.5-3.2 s), and it is IDENTICAL work for the
# same video id.
#
# The cached value is a signed Usher URL, which stays valid for hours, so the TTL
# is short for cleanliness rather than for correctness (120 s). It is NOT a
# correctness trap: `force_refresh=True` exists for the one caller that must not
# be served a URL it already found dead — `preview.hls._twitch_refresh_and_remap`,
# which compares the refreshed URL against the expired one.
_VOD_PLAYBACK_CACHE: Dict[str, Tuple[float, Tuple[str, dict, List[Dict[str, Any]]]]] = {}
# 15 minutes, not the 120 s this started at. The cached value is a signed Usher
# URL that "stays valid for hours" (see above), so 120 s was cleanliness only —
# and it cost a real click: measured 2026-11-07 (falsifier run, vod arm 3 075 ms
# against a 3 000 ms budget) the click's session POST answered at +1 007 ms and
# the resolve then still took until +2 482 ms before the master was even
# requested, because the row's hover warm had been COALESCED away and the cache
# entry had aged out. A VOD's playback path does not change under it; 15 min is
# still short enough that a removed VOD is re-resolved instead of being served
# from a stale entry, and `force_refresh=True` remains the path for the one
# caller that must not reuse a url it found dead.
_VOD_PLAYBACK_CACHE_TTL_SEC = 900.0
# 512, not 64: the grid warm now sends Twitch VOD urls too, and one channels-tab
# load queues 4 per batch across every saved channel — measured 2026-11-07, a
# 64-entry cap let those warms evict the strip's own VOD before its click, and
# the click then paid the full cold resolve (cert6: 4.2 s of resolve after a
# 172 ms body). An entry is a url + headers + a variant list; 512 of them is a
# few MB, the same order as the badge map's 512.
_VOD_PLAYBACK_CACHE_MAX = 512
_VOD_PLAYBACK_CACHE_LOCK = threading.Lock()


def vod_playback_cache_stats() -> Dict[str, Any]:
    """Snapshot for `/api/health`: entries, ceiling and the oldest entry's age.

    Reads the cache under its lock and never resets it. Without this the only
    evidence that a warmed VOD was evicted before its click is a slow resolve
    that looks exactly like a cold one.
    """
    now = time.time()
    with _VOD_PLAYBACK_CACHE_LOCK:
        stamps = [v[0] for v in _VOD_PLAYBACK_CACHE.values()]
    return {
        "vod_playback_cache_entries": len(stamps),
        "vod_playback_cache_max": _VOD_PLAYBACK_CACHE_MAX,
        "vod_playback_cache_oldest_age_s": round(now - min(stamps), 1) if stamps else 0.0,
    }


def _vod_cache_get(vid: str) -> Optional[Tuple[str, dict, List[Dict[str, Any]]]]:
    now = time.time()
    with _VOD_PLAYBACK_CACHE_LOCK:
        hit = _VOD_PLAYBACK_CACHE.get(vid)
        if not hit:
            return None
        stamp, value = hit
        if now - stamp >= _VOD_PLAYBACK_CACHE_TTL_SEC:
            _VOD_PLAYBACK_CACHE.pop(vid, None)
            return None
    master_url, headers, variants = value
    # Copies: callers adjust headers/allowed_hosts and must not mutate the entry.
    return master_url, dict(headers or {}), [dict(v) for v in (variants or [])]


def vod_playback_is_cached(url_or_id: str) -> bool:
    """True when this VOD's playback resolve is already in the process cache.

    The batch warm fills that cache seconds before a click (routers/preview.py),
    and a session created from it resolves in ~140 ms instead of a cold 700-1500
    ms. Asked for ONE reason: `create_session_pending` sizes its inline wait from
    it, so a click whose expensive work is already done answers with a COMPLETE
    body in one round trip instead of `resolving: true` + a poll.
    """
    try:
        return _vod_cache_get(_extract_video_id(url_or_id)) is not None
    except Exception:  # noqa: BLE001 - a probe must never break a create
        return False


def _vod_cache_put(
    vid: str, value: Tuple[str, dict, List[Dict[str, Any]]]
) -> None:
    master_url, headers, variants = value
    # Store COPIES. The entry that was just handed to the caller is the same
    # object, and callers legitimately adjust headers and variant lists — a
    # cached reference would let the first caller seed the next one's mutations.
    entry = (
        master_url,
        dict(headers or {}),
        [dict(v) for v in (variants or [])],
    )
    with _VOD_PLAYBACK_CACHE_LOCK:
        while len(_VOD_PLAYBACK_CACHE) >= _VOD_PLAYBACK_CACHE_MAX:
            oldest = min(_VOD_PLAYBACK_CACHE, key=lambda k: _VOD_PLAYBACK_CACHE[k][0])
            _VOD_PLAYBACK_CACHE.pop(oldest, None)
        _VOD_PLAYBACK_CACHE[vid] = (time.time(), entry)


# --- one resolve per video id at a time -------------------------------------
#
# Two callers ask for the SAME VOD on a click: the hover/expand warm (§52, fired
# from the row) and the preview create that follows it. The cache is only filled
# when the leader FINISHES, so a create that arrives mid-warm used to run the
# whole GQL + Usher round trip a second time and pay the resolve in full.
# MEASURED 2026-10-28: `session_created server_ms` 203 (warm had completed) versus
# 359-437 (warm was still in flight) for the same row, and the failed case was the
# common one because a scripted click arrives ~0-150 ms after the expand.
#
# A waiter never starts a second resolve: it waits for the leader (bounded) and
# re-reads the cache. The timeout is a liveness guard, not a budget — a stuck
# leader means the waiter does the work itself, exactly as before.
_VOD_INFLIGHT: "Dict[str, threading.Event]" = {}
_VOD_INFLIGHT_LOCK = threading.Lock()
_VOD_JOIN_TIMEOUT_SEC = 20.0


def get_vod_playback_sync(
    url_or_id: str, *, origin: str = "auto", force_refresh: bool = False
) -> Tuple[str, dict, List[Dict[str, Any]]]:
    """Fast Twitch VOD playback URL via GQL + Usher (no yt-dlp).

    ``origin`` is the rate-budget tag. ``"auto"`` (background: warms, the
    archive scheduler) is paced against the learned Twitch budget and may sleep
    up to ``MAX_AUTO_WAIT_S``. ``"user"`` is never paced - somebody is staring
    at a spinner. Measured 2026-10-20: a preview click on a Twitch VOD took
    49-57 s because it was admitted as AUTO and slept in the queue, while the
    same resolve is 0.6-1.4 s with no pacing.

    Returns (master_m3u8_url, headers, variant_formats).
    """
    vid = _extract_video_id(url_or_id)
    if not vid:
        raise ValueError(f"Not a Twitch VOD URL or id: {url_or_id}")

    if not force_refresh:
        cached_vod = _vod_cache_get(vid)
        if cached_vod is not None:
            return cached_vod

    if force_refresh:
        return _resolve_vod_playback_uncached(vid, url_or_id, origin)

    leader = None
    with _VOD_INFLIGHT_LOCK:
        waiter = _VOD_INFLIGHT.get(vid)
        if waiter is None:
            leader = threading.Event()
            _VOD_INFLIGHT[vid] = leader
        else:
            leader = None
    if leader is None:
        waiter.wait(_VOD_JOIN_TIMEOUT_SEC)
        followed = _vod_cache_get(vid)
        if followed is not None:
            return followed
        # The leader failed or timed out. Do the work rather than inherit its
        # failure: a warm that 403'd must not decide a click's fate.
        return _resolve_vod_playback_uncached(vid, url_or_id, origin)
    try:
        return _resolve_vod_playback_uncached(vid, url_or_id, origin)
    finally:
        with _VOD_INFLIGHT_LOCK:
            if _VOD_INFLIGHT.get(vid) is leader:
                _VOD_INFLIGHT.pop(vid, None)
        leader.set()


def _resolve_vod_playback_uncached(
    vid: str, url_or_id: str, origin: str
) -> Tuple[str, dict, List[Dict[str, Any]]]:
    """The resolve itself: GQL token, then Usher, then the cloudfront bypass."""
    # Phase split, MEASURED not guessed: a cold VOD click was 8,568 ms against
    # 299-842 ms warm (runs/TC-20261027-preview-3s.md §64.5) and nothing in the
    # log said WHICH phase owned it. One line per cold resolve, three numbers,
    # no extra request: gql = playback access token, usher = master playlist
    # fetch, cf = cloudfront bypass (only when usher failed).
    _t0 = time.monotonic()
    _t_gql = None
    _t_usher = None
    _gql_error = None
    try:
        data = _gql_persisted(
            "PlaybackAccessToken",
            VOD_PLAYBACK_TOKEN_HASH,
            {
                "isLive": False,
                "login": "",
                "isVod": True,
                "vodID": vid,
                "playerType": "embed",
                "platform": "site",
            },
            source=origin,
            timeout=_GQL_PLAYBACK_TOKEN_TIMEOUT_SEC,
        )
    # Narrowed on purpose: `_gql_persisted` reports every TRANSPORT failure as
    # RuntimeError (HTTP 4xx/5xx, URLError/timeout) and a socket timeout raised
    # mid-body arrives as OSError. A TypeError or AttributeError here would be a
    # programming error in the caller, and swallowing it would hide the bug behind
    # a slower path - the two `test_twitch_preview_not_paced` fakes proved that by
    # going green-to-JSONDecodeError instead of failing at the call.
    except (RuntimeError, OSError) as exc:
        # A token that stalls or errors is NOT the VOD's verdict: the cloudfront
        # bypass asks a different query and can still serve the same video. Before
        # this, the exception propagated out of the resolve, so the click failed
        # with no attempt at the path that works (measured shape: gql_ms=3234).
        _gql_error = f"{type(exc).__name__}: {exc}"[:180]
        logger.info(
            "vod resolve: playback token failed vid=%s (%s) - trying the cloudfront bypass",
            vid, _gql_error,
        )
        data = {}
    _t_gql = time.monotonic() - _t0
    token_node = data.get("videoPlaybackAccessToken") or data.get("playbackAccessToken") or {}
    sig = token_node.get("signature")
    token = token_node.get("value")

    if sig and token and _chansub_blocks_every_rendition(token):
        # A SUB-ONLY VOD HAS NO PLAYBACK PATH, and both fallbacks below burn a
        # resolve to prove it: MEASURED 2026-11-10 on `cellbit` 2882165083, the
        # playback token's `chansub.restricted_bitrates` was
        # ["160p30","360p30","480p30","720p60","audio_only","chunked"], Usher
        # answered HTTP 403 with that same token echoed back, and the cloudfront
        # bypass handed back a 87 KB media playlist whose first segment answered
        # `<Code>AccessDenied</Code>` (111 B). The warm pass then recorded the
        # row as the generic `head_failed`, which is why five cellbit rows read
        # cold with no nameable cause. The token is the platform's own verdict:
        # report it as `TwitchVodUnavailable`, the type every caller already
        # maps (preview router, session, transcribe, warm pass).
        raise TwitchVodUnavailable(
            "subscriber-only Twitch VOD: no rendition is playable without a "
            "channel-subscription cookie"
        )

    if sig and token:
        query = urlencode({
            "allow_source": "true",
            "allow_audio_only": "true",
            "playlist_include_framerate": "true",
            "supported_codecs": "h264",
            "platform": "web",
            "p": str(random.randint(1_000_000, 9_999_999)),
            "nauth": token,
            "nauthsig": sig,
        })
        master_url = f"https://usher.ttvnw.net/vod/v2/{vid}.m3u8?{query}"

        headers = twitch_http_headers()
        try:
            req = urllib.request.Request(master_url, headers=headers, method="GET")
            with _GQL_OPENER.open(req, timeout=15) as resp:
                master_text = resp.read().decode("utf-8", errors="replace")
            variants = _parse_hls_master_variants(master_url, master_text)
            _vod_cache_put(vid, (master_url, headers, variants))
            _t_usher = time.monotonic() - _t0
            logger.info(
                "vod resolve phases vid=%s path=usher variants=%d gql_ms=%.0f "
                "usher_ms=%.0f total_ms=%.0f",
                vid, len(variants), (_t_gql or 0.0) * 1000.0,
                ((_t_usher or 0.0) - (_t_gql or 0.0)) * 1000.0,
                (_t_usher or 0.0) * 1000.0,
            )
            return master_url, headers, variants
        except (urllib.error.HTTPError, urllib.error.URLError):
            logger.info("Usher fetch failed for %s — trying cloudfront bypass", vid)

    logger.info("Trying cloudfront CDN bypass for VOD %s", vid)
    video_data = _get_vod_meta_sync(
        vid, token_refused=not bool(sig and token), source=origin
    )
    cf_variants = _resolve_cloudfront_variants(vid, video_data)
    if not cf_variants:
        raise RuntimeError(f"No playable variants for VOD {vid}")
    cf_headers: dict = twitch_http_headers()
    # Use the highest quality variant as the "master" URL placeholder.
    # The synthetic master playlist later built by the caller uses
    # absolute variant URLs, so the base is irrelevant.
    _vod_cache_put(vid, (cf_variants[0]["url"], cf_headers, cf_variants))
    _t_total = time.monotonic() - _t0
    logger.info(
        "vod resolve phases vid=%s path=cloudfront variants=%d gql_ms=%.0f "
        "cf_ms=%.0f total_ms=%.0f gql_error=%s",
        vid, len(cf_variants), (_t_gql or 0.0) * 1000.0,
        (_t_total - (_t_gql or 0.0)) * 1000.0, _t_total * 1000.0,
        _gql_error or "-",
    )
    return cf_variants[0]["url"], cf_headers, cf_variants


def _extract_video_id(url_or_id: str) -> Optional[str]:
    raw = (url_or_id or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+", raw):
        return raw
    # Accept both twitch.tv/videos/{id} and the channel-prefixed form
    # twitch.tv/{channel}/videos/{id} (the latter is what browser share
    # buttons and the acceptance timing URL use).
    m = re.search(r"twitch\.tv/(?:[^/]+/)?videos/(\d+)", raw, re.I)
    if m:
        return m.group(1)
    return None


def _gql_headers() -> Dict[str, str]:
    """Base GQL headers plus bridge cookies when present (additive).

    Existing headers are never replaced — the Cookie header is added only
    when the bridge holds Twitch cookies (auth-token/sp), so requests stay
    identical when the bridge is disabled or empty (regression bar).
    """
    headers = {
        "Client-Id": TWITCH_GQL_CLIENT_ID,
        "Content-Type": "application/json",
    }
    try:
        from services.cookie_bridge import cookie_header

        cookie = cookie_header("twitch")
        if cookie:
            headers["Cookie"] = cookie
    except Exception:
        logger.debug("twitch_gql_service: swallowed in a best-effort path", exc_info=True)
    return headers


def warm_transport(timeout: float = 5.0) -> bool:
    """Prime DNS + TLS + the OS certificate store off the click path.

    `_gql_headers()` only decrypts the cookie bridge; it opens no socket. So
    the FIRST real GQL call in a fresh process still paid
    `_load_windows_store_certs` + `create_default_context` (the 1.3 s stack
    quoted at the top of this module) plus DNS and the TLS handshake - which
    is the cold `get_clip_signed_variants_sync` the owner hit on the first
    clip after a launch (measured 2026-11-23: 3 197 ms cold vs 342-356 ms
    warm). One throwaway handshake at boot moves that off the click.

    Best-effort: a blocked network or a missing gql host just returns False.
    """
    try:
        import socket
        import ssl

        ctx = ssl.create_default_context()
        with socket.create_connection(("gql.twitch.tv", 443), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname="gql.twitch.tv"):
                return True
    except Exception:  # noqa: BLE001 - warm-up only, never a failure mode
        logger.debug("twitch_gql_service: transport warm skipped", exc_info=True)
        return False


def _governor_admit(source: str, kind: str) -> None:
    """Pace one Twitch GQL call against the learned budget. Never raises.

    Only background work waits. This is the reactive half of the story — the
    existing callers still surface 429s as RuntimeError exactly as before.
    """
    try:
        decision = acquire("twitch", source, kind=kind)  # type: ignore[arg-type]
        if decision.allowed or decision.source == "user":
            return
        wait = min(MAX_AUTO_WAIT_S, decision.wait_s)
        if wait > 0:
            logger.debug("rate_budget: pacing Twitch %s for %.1fs (AUTO pool dry)", kind, wait)
            time.sleep(wait)
    except Exception:  # noqa: BLE001 — advisory only, never a new failure mode
        logger.debug("rate_budget: admission check failed", exc_info=True)


# GQL error messages that mean "you are being rate limited", as opposed to every
# other reason a GraphQL response can carry an `errors` array.
#
# PROVENANCE, stated honestly: the SHAPE below is verified from this module's own
# code - `body.get("errors")` then `body["errors"][0].get("message", ...)` at the
# two call sites, and a real canned body of the same shape in
# tests/test_rl_counter.py (`[{"errors": [{"message": "PersistedQueryNotFound"}]}]`).
# No `extensions`/`code` field is read anywhere in this codebase, so the
# classifier deliberately keys on `message` ALONE and invents no field names.
# The MARKER TEXT is not from an archived production body: errors.jsonl holds no
# Twitch rate-limit body (only transport/subscriber errors), so these are the
# narrow, unambiguous rate-limit phrases and nothing looser. A missed marker
# leaves us exactly where we are today (silent); a loose one would pace a
# platform that never limited us, which is the worse failure.
_GQL_RATE_LIMIT_MARKERS = (
    "too many requests",
    "rate limit",
    "rate-limit",
    "ratelimit",
    "exceeded the ratelimit",
    "temporarily blocked",
)


def _gql_errors_indicate_rate_limit(body: Any) -> bool:
    """True when a 200-with-errors is Twitch rate limiting us, not a bad query.

    Twitch signals throttling as **HTTP 200 carrying an `errors` array**, so the
    `HTTPError`/`e.code == 429` branch below is close to unreachable for the one
    platform that talks to it most. That is why the live history had 33 rows and
    not one of them was Twitch.

    FALSE-POSITIVE DISCIPLINE: an `errors` array is also how Twitch reports a bad
    query, a dead channel, an auth failure, a stale persisted hash, or a partial
    response. None of those are rate limits, and none of them may lower a
    ceiling - pacing a platform that never limited us is worse than staying
    silent. So the default is False and only an explicit rate-limit phrase in an
    error message flips it. Anything unreadable (non-dict body, non-list
    `errors`, non-dict entry, missing/non-string message) is False by
    construction, not by exception handling.
    """
    if not isinstance(body, dict):
        return False
    errors = body.get("errors")
    if not isinstance(errors, (list, tuple)) or not errors:
        return False
    for err in errors:
        if not isinstance(err, dict):
            continue
        message = err.get("message")
        if not isinstance(message, str):
            continue
        lowered = message.lower()
        if any(marker in lowered for marker in _GQL_RATE_LIMIT_MARKERS):
            return True
    return False


def _note_gql_rate_limit(body: Any, kind: str, source: str) -> None:
    """Fold a 200-with-errors rate limit into the learned ceiling.

    ``status=429`` is the governor's "this was a rate limit" vocabulary, not a
    claim about the wire: the HTTP status really was 200. The precedent is
    ``youtube_innertube._governor_note_limit(429, ..., "innertube_bot_gate")``
    (youtube_innertube.py:1209), which does the same for a bot wall - a bot wall
    is "a rate limit with a different name" by that module's own comment.

    ``kind`` is ``other`` and that is deliberate, not a fallback. The
    ``rate_limit_events.kind`` column is normalized against a CLOSED allowlist
    (``archive_db.RATE_LIMIT_KINDS``), and it has no class for "a rate limit the
    platform reported inside a 200 body". The two candidates are both lies:
    ``http_429`` claims we saw a 429, and ``bot_gate`` is a different platform's
    different failure. ``other`` is what the column honestly holds, and it is
    already what the governor's own rows carry on the live archive, so these
    events are consistent with the 3 existing ``other`` rows rather than
    inventing a new class. Widening the taxonomy is archive_db's call, not this
    seam's.

    The existing RuntimeError is still raised by the caller: this only adds the
    learning, it never changes what the caller sees.
    """
    try:
        note_limit("twitch", kind=kind, status=429, source=source)
    except Exception:  # noqa: BLE001 - instrumentation must never break a fetch
        logger.debug("rate_budget: note_limit failed for Twitch GQL", exc_info=True)


def _gql_request(
    query: str,
    variables: Dict[str, Any],
    *,
    source: str = "auto",
    timeout: float = 20.0,
) -> Dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        TWITCH_GQL_URL,
        data=payload,
        headers=_gql_headers(),
        method="POST",
    )
    _governor_admit(source, "gql")
    try:
        # Instrumentation: one in-memory increment + in-flight gauge per
        # GQL request (see services.rl_counter). No DB write, no
        # archive_db import, no lock beyond that counter's own.
        with rl_counter.request_scope("twitch"):
            with _GQL_OPENER.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:200]
        if e.code == 429:
            note_limit("twitch", kind="gql", status=429, source=source)
        raise RuntimeError(f"Twitch GQL HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Twitch GQL request failed: {e}") from e

    if body.get("errors"):
        if _gql_errors_indicate_rate_limit(body):
            _note_gql_rate_limit(body, "other", source)
        msg = body["errors"][0].get("message", "Unknown GQL error")
        raise RuntimeError(msg)
    return body.get("data") or {}


def _gql_persisted(
    operation_name: str,
    sha256_hash: str,
    variables: Dict[str, Any],
    *,
    source: str = "auto",
    timeout: float = 20.0,
) -> Dict[str, Any]:
    payload = json.dumps({
        "operationName": operation_name,
        "variables": variables,
        "extensions": {
            "persistedQuery": {"version": 1, "sha256Hash": sha256_hash},
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        TWITCH_GQL_URL,
        data=payload,
        headers=_gql_headers(),
        method="POST",
    )
    _governor_admit(source, "gql_persisted")
    try:
        # Instrumentation: same in-memory count as _gql_request. A
        # persisted-hash miss retries through _gql_persisted_with_fallback
        # and is therefore counted twice - which is correct, the platform
        # saw two requests.
        with rl_counter.request_scope("twitch"):
            with _GQL_OPENER.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:200]
        if e.code == 429:
            note_limit("twitch", kind="gql_persisted", status=429, source=source)
        raise RuntimeError(f"Twitch GQL HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Twitch GQL request failed: {e}") from e

    if isinstance(body, list):
        body = body[0] if body else {}
    if body.get("errors"):
        if _gql_errors_indicate_rate_limit(body):
            _note_gql_rate_limit(body, "other", source)
        msg = body["errors"][0].get("message", "Unknown GQL error")
        raise RuntimeError(msg)
    return body.get("data") or {}


def _gql_persisted_with_fallback(
    op: str,
    primary_hash: str,
    fallback_hash: str,
    variables: Dict[str, Any],
    *,
    source: str = "auto",
) -> Dict[str, Any]:
    try:
        return _gql_persisted(op, primary_hash, variables, source=source)
    except RuntimeError as e:
        if fallback_hash and "PersistedQueryNotFound" in str(e):
            return _gql_persisted(op, fallback_hash, variables, source=source)
        raise



def list_channel_videos_sync(
    login: str,
    limit: int = 100,
    *,
    return_has_more: bool = False,
    source: str = "auto",
    broadcast_types: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Return recent VODs/highlights/uploads for a Twitch channel login.

    return_has_more: when True, return (items, has_more) — has_more is the
    GQL pageInfo.hasNextPage at the stop point, i.e. whether a deeper page
    exists (False when the connection is exhausted OR the request crossed
    TWITCH_VIDEOS_CEILING).

    broadcast_types: optional allow-list of ``broadcastType`` values
    (``ARCHIVE``/``HIGHLIGHT``/``UPLOAD``). Twitch's connection has no
    server-side type filter, so a filtered read pages DEEPER until ``limit``
    matching rows are collected — the caller still gets a full page, and
    ``has_more`` keeps describing the connection, not the filter."""
    login = (login or "").strip().lower()
    if not login:
        return ([], False) if return_has_more else []

    limit = max(1, min(int(limit), TWITCH_VIDEOS_CEILING))
    wanted_types = (
        {str(t).strip().upper() for t in broadcast_types if str(t).strip()}
        if broadcast_types else None
    )

    out: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    has_more = False

    while len(out) < limit:
        batch = min(100, limit - len(out))
        data = _gql_request(
            CHANNEL_VIDEOS_QUERY,
            {"login": login, "first": batch, "after": cursor},
            source=source,
        )
        user = data.get("user")
        if not user:
            has_more = False
            break

        block = user.get("videos") or {}
        page = block.get("pageInfo") or {}
        has_more = bool(page.get("hasNextPage"))
        edges = block.get("edges") or []
        for edge in edges:
            node = edge.get("node") or {}
            vid = str(node.get("id") or "").strip()
            if not vid:
                continue
            node_type = (node.get("broadcastType") or "").upper()
            if wanted_types is not None and node_type not in wanted_types:
                continue
            duration = node.get("lengthSeconds")
            out.append({
                "id": vid,
                "platform": "Twitch",
                "title": node.get("title") or "Untitled",
                "duration": duration,
                "duration_string": _format_duration(duration),
                "created_at": node.get("createdAt") or None,
                "views": node.get("viewCount"),
                "thumbnail_url": node.get("previewThumbnailURL"),
                "url": f"https://www.twitch.tv/videos/{vid}",
                "content_kind": "vod",
                # Twitch's `user.videos` connection is TYPE-AGNOSTIC: it mixes
                # ARCHIVE (a recorded broadcast), HIGHLIGHT (a clip-length edit
                # the broadcaster published as a video) and UPLOAD in one list,
                # with no server-side filter and no field that says which you
                # got. Measured 2026-11-12: `naguura`'s newest 300 rows are
                # 117 ARCHIVE + 180 HIGHLIGHT + 3 UPLOAD, while `gaules`
                # returns a 141 s row between 47 h broadcasts. A consumer that
                # treats a row as a full broadcast (a resume offset, a trim
                # window, a download) is wrong about 60% of that list, and
                # DURATION CANNOT STAND IN: that 141 s `gaules` row is itself
                # broadcastType=ARCHIVE, so a length test condemns a real
                # archive and passes a long highlight. The type is the only
                # honest signal, so it travels with the row.
                "broadcast_type": node_type or None,
                # VOD language = the broadcaster language at stream time
                # (the closest anonymous GQL analogue of the official API's
                # broadcaster_language — 'pt', 'en', ... or None).
                "language": node.get("language") or None,
            })
            if len(out) >= limit:
                break

        if not has_more or len(out) >= limit:
            break
        cursor = page.get("endCursor")

    if return_has_more:
        # Boundary guard: once the request depth is clamped at the ceiling the
        # connection may still report hasNextPage=true (a >1000-VOD channel) —
        # has_more must go False there or show-more loops forever on empty
        # pages at the bound.
        return out, has_more and limit < TWITCH_VIDEOS_CEILING
    return out


CLIP_MAX_DURATION_SEC = 60
# Primary: clips from the last week (small window so even low-view clips surface).
# Fallback to ALL_TIME only if LAST_WEEK returned too few.
TWITCH_CLIPS_RANGE_FILTER = "ALL_TIME"  # fallback

def list_channel_clips_sync(
    login: str, limit: int = 10,
    *,
    range_label: str = "LAST_WEEK",
    sort: str = "date",
    older_than_days: int = 0,
    newer_than_days: int = 0,
    source: str = "auto",
) -> List[Dict[str, Any]]:
    """Return the *limit* most recent clips (<=60s).

    range_label: Twitch GQL ClipsFilter — LAST_DAY/LAST_WEEK/LAST_MONTH/ALL_TIME.
    For ranges >1mo the GQL window must be ALL_TIME; the caller client-filters
    the desired window after this call.

    older_than_days/newer_than_days: era-window paging. When older_than_days
    >0, keep paginating until we have enough clips inside
    [newer_than_days, older_than_days] or pass its older edge — era callers
    (e.g. 6mo) need depth, not just the newest page.

    sort: 'date' (newest first) or 'views' (most viewed first).
    """
    login = (login or "").strip().lower()
    if not login:
        return []

    limit = max(1, min(int(limit), TWITCH_CLIPS_CEILING))
    fetch_n = max(limit, 100)
    older_cutoff: Optional[float] = None
    newer_cutoff: Optional[float] = None
    if older_than_days > 0:
        import time as _time

        older_cutoff = _time.time() - older_than_days * 86400
        newer_cutoff = _time.time() - max(0, newer_than_days) * 86400

    # Enough in-window clips for the UI (10 shown + show-more headroom).
    # Deep page requests scale the target: a show-more page at offset N asks
    # for N+limit clips, so the crawl must not stop short of the page end
    # (probe +1 keeps has_more true while more in-window clips exist).
    _IN_WINDOW_TARGET = 100
    _in_window_target = max(_IN_WINDOW_TARGET, fetch_n + 1)

    def _fetch(filter_label: str = "LAST_WEEK") -> List[Dict[str, Any]]:
        """Fetch clips from Twitch GQL with the given filter, paginating."""
        out: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        # page ceilings for deep era windows. ALL_TIME is NOT
        # date-ordered (popularity order) so early date-stop is unreliable
        # there — cap it lower and rely on the in-window count instead.
        # Upgrade path: raise caps or binary-search the cursor by date.
        if older_cutoff is None:
            max_pages = 5
        elif filter_label == "ALL_TIME":
            max_pages = 3
        else:
            max_pages = 10
        pages = 0
        in_window = 0
        while True:
            variables: Dict[str, Any] = {
                "login": login,
                "limit": 100,
                "criteria": {"filter": filter_label},
            }
            if cursor:
                variables["cursor"] = cursor
            data = _gql_persisted(
                "ClipsCards__User",
                CLIPS_CARDS_USER_HASH,
                variables,
                source=source,
            )
            user = data.get("user")
            if not user:
                raise ValueError(f"Twitch channel not found: {login}")
            for edge in (user.get("clips") or {}).get("edges") or []:
                node = edge.get("node") or {}
                slug = str(node.get("slug") or "").strip()
                if not slug:
                    continue
                duration = node.get("durationSeconds")
                if duration is not None:
                    try:
                        if float(duration) > CLIP_MAX_DURATION_SEC:
                            continue
                    except (TypeError, ValueError):
                        logger.debug("twitch_gql_service: swallowed in a best-effort path", exc_info=True)
                clip_url = node.get("url") or f"https://clips.twitch.tv/{slug}"
                out.append({
                    "id": str(node.get("id") or slug),
                    "platform": "Twitch",
                    "title": node.get("title") or "Untitled",
                    "duration": duration,
                    "duration_string": _format_duration(duration),
                    "created_at": node.get("createdAt") or None,
                    "views": node.get("viewCount"),
                    "thumbnail_url": node.get("thumbnailURL"),
                    "url": clip_url,
                    "channel": login,
                    "content_kind": "clip",
                })
                if len(out) >= fetch_n and older_cutoff is None:
                    break
                if older_cutoff is not None:
                    ts = _iso_ts(node.get("createdAt"))
                    if ts is not None and ts <= (newer_cutoff or ts) and ts >= older_cutoff:
                        in_window += 1
            pages += 1
            pi = (user.get("clips") or {}).get("pageInfo") or {}
            if not pi.get("hasNextPage") or pages >= max_pages:
                break
            if older_cutoff is not None:
                if in_window >= _in_window_target:
                    break
                if filter_label != "ALL_TIME" and sort != "views":
                    # Date-ordered bucket: past the older edge = full window.
                    last_ts = _iso_ts(out[-1].get("created_at")) if out else None
                    if last_ts is not None and last_ts <= older_cutoff:
                        break
            elif len(out) >= fetch_n:
                break
            cursor = pi.get("endCursor")
        return out

    # Map UI range days to the smallest Twitch GQL window that covers it.
    # Today/7d/14d/1mo map directly; 6mo/1y/All must use ALL_TIME (no wider GQL
    # option exists). The caller is responsible for client-side filtering the
    # exact day count via the `days` parameter in the API layer.
    if range_label not in {"LAST_DAY", "LAST_WEEK", "LAST_MONTH", "ALL_TIME"}:
        range_label = "LAST_WEEK"
    parsed = _fetch(range_label)
    # ALL_TIME is NOT date-ordered (see the max_pages note in `_fetch`), so the
    # newest clips can sit past its page cap while a 6-day-old popular clip
    # fills the first page. Measured 2026-11-19 on kingsman265_twitch: days=0
    # served a newest clip 6.39 days old while days=30 served one 0.34 days
    # old — "All" hid clips its own narrower window could see. The month window
    # IS date-ordered, so merge it in and dedupe.
    if range_label == "ALL_TIME" and older_cutoff is None:
        seen = {v.get("id") for v in parsed}
        try:
            parsed.extend(v for v in _fetch("LAST_MONTH") if v.get("id") not in seen)
        except Exception:
            # A second GQL round-trip can be rate-limited. Recency is a bonus,
            # never a reason to fail a request that already has rows.
            logger.debug("twitch_gql_service: ALL_TIME month merge swallowed", exc_info=True)
    # If we asked LAST_DAY/WEEK/MONTH and got nothing back (channel with very
    # few clips), widen to ALL_TIME and merge so the user sees the channel's
    # most-recent content regardless of bucket.
    if not parsed and range_label != "ALL_TIME":
        parsed = _fetch("ALL_TIME")

    if sort == "views":
        parsed.sort(key=lambda v: int(v.get("views") or 0), reverse=True)
    else:
        parsed.sort(key=lambda v: v.get("created_at") or "", reverse=True)
    if older_cutoff is not None:
        # Era window: the API layer filters the exact age window and the UI
        # pages client-side — return the whole deep fetch, not the newest 10.
        return parsed
    return parsed[:limit]


def _twitch_vod_playback_for_estimate(video_id: str) -> tuple[Optional[str], dict, list]:
    """HLS URL, authenticated headers, and formats from one yt-dlp probe."""
    empty_headers: dict = twitch_http_headers()
    try:
        import yt_dlp
        url = f"https://www.twitch.tv/videos/{video_id}"
        with ytdlp_guard.guarded_youtube_dl({
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
        }) as ydl:
            info = ydl.extract_info(url, download=False)
        formats = list(info.get("formats") or [])
        best_url: Optional[str] = None
        best_height = -1
        best_headers: dict = dict(empty_headers)
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            if fmt.get("vcodec") in (None, "none"):
                continue
            proto = (fmt.get("protocol") or "").lower()
            ext = (fmt.get("ext") or "").lower()
            if "m3u8" not in proto and ext not in ("m3u8", "mp4"):
                continue
            fu = (fmt.get("url") or "").strip()
            if not fu:
                continue
            try:
                height = int(fmt.get("height") or 0)
            except (TypeError, ValueError):
                height = 0
            if height >= best_height:
                best_height = height
                best_url = fu
                fmt_headers = fmt.get("http_headers")
                if isinstance(fmt_headers, dict) and fmt_headers:
                    best_headers = {**empty_headers, **fmt_headers}
        return best_url, best_headers, formats
    except Exception as exc:
    # best-effort — return best_url, best_headers, formats
        logger.debug("Twitch VOD playback probe failed %s: %s", video_id, exc)
        return None, empty_headers, []


def _attach_playback_estimate(payload: Dict[str, Any], vid: str) -> None:
    """Fast path: GQL playback token + usher master (~0.6s) instead of the
    yt-dlp probe (~4.7s). Variants carry tbr/fps so enrich_info_dict needs
    no further network. Fall back to the yt-dlp probe on any failure."""
    try:
        m3u8_url, m3u8_headers, formats = get_vod_playback_sync(vid)
        master_parsed = bool(formats)
    except Exception as exc:
        logger.debug("fast VOD playback failed for %s, using yt-dlp probe: %s", vid, exc)
        m3u8_url, m3u8_headers, formats = _twitch_vod_playback_for_estimate(vid)
        master_parsed = False
    from services.size_estimate import enrich_info_dict

    enrich_info_dict(
        payload,
        formats=formats,
        # Fast path already fetched+parsed the master — don't fetch it again.
        m3u8_url=None if master_parsed else m3u8_url,
        m3u8_headers=m3u8_headers,
        is_clip=False,
    )


def get_video_info_sync(url_or_id: str, source: str = "user") -> Dict[str, Any]:
    """Return metadata for a single Twitch VOD.

    *source* is the rate-budget pool this call belongs to. It defaults to
    "user" because every caller of this function is a person waiting on one
    video (the download route's queue metadata, /api/info), and a USER draw is
    never paced (`rate_budget.acquire`: an unrecognised source is coerced to
    "auto" and AUTO waits). MEASURED 2026-11-09 (DM dm-c0abb0e5aebbaeae51f6):
    a 10-POST burst answered 4 fast, stalled 2 473 -> 4 977 ms, then again
    5 317 -> 7 833 and 8 141 -> 10 648 — three stalls of 2.50 / 2.52 / 2.51 s,
    i.e. exactly `_QUEUE_META_TIMEOUT_SEC` (routers/downloads.py:49). The POSTs
    were draining the AUTO pool and then sleeping in `_governor_admit`, so the
    submission paid 2.5 s and returned NO metadata."""
    vid = _extract_video_id(url_or_id)
    if not vid:
        raise ValueError(f"Not a Twitch VOD URL or id: {url_or_id}")

    data = _gql_request(VIDEO_INFO_QUERY, {"id": vid}, source=source)
    node = data.get("video")
    if not node:
        # An ABSENT `video` field is this transport failing to answer; an explicit
        # null is Twitch saying the VOD is gone. Conflating them wrote a terminal
        # verdict for a row the platform still served (measured 2026-11-15 on the
        # clip sibling, where the product answered 404 for a live clip).
        if "video" in data:
            raise RuntimeError(f"Twitch video not found: {vid}")
        raise RuntimeError(
            f"Twitch GQL answered no video field for {vid} (transient, not a verdict)"
        )

    owner = node.get("owner") or {}
    game = node.get("game") or {}
    login = owner.get("login") or owner.get("displayName")
    duration = node.get("lengthSeconds")

    payload = {
        "id": str(node.get("id") or vid),
        "title": node.get("title") or "Untitled",
        "uploader": owner.get("displayName") or login,
        "channel": login,
        "duration": duration,
        "duration_string": _format_duration(duration),
        "thumbnail": node.get("previewThumbnailURL"),
        "views": node.get("viewCount"),
        "category": game.get("displayName"),
        "webpage_url": f"https://www.twitch.tv/videos/{vid}",
        "qualities": [],
        "platform": "Twitch",
        "created_at": node.get("createdAt"),
    }
    _attach_playback_estimate(payload, vid)
    return payload


TWITCH_STREAM_STATUS_QUERY = """
query ChannelStream($login: String!) {
  user(login: $login) {
    # Free on this payload: width=128 answers "service error", 300 is served.
    profileImageURL(width: 300)
    stream {
      id
      title
      viewersCount
      #  2026-09-04: Twitch removed Stream.startedAt from the public
      # schema ("Cannot query field startedAt") — createdAt carries the same
      # ISO-8601 start instant and keeps live detection working.
      createdAt
    }
  }
}
"""

# SOURCE for the 100 bound: Twitch Helix `GET /helix/streams` accepts up to
# 100 `user_login` values in one call (dev.twitch.tv/docs/api/reference/#get-streams).
# We avoid Helix here because it needs an app access token this project does
# not hold (see services/chat_emotes.py:39); the same 100 is used as the
# operation bound of a GQL batch POST, which the GQL endpoint accepts as a
# JSON ARRAY of operations in one request
# (https://gist.github.com/Chronophylos/512675897009f26472dd3cfc6b6744cb —
# "You can append multiple operations").
TWITCH_STATUS_BATCH_LIMIT = 100


def _gql_batch_request(
    operations: List[Tuple[str, Dict[str, Any]]],
    *,
    source: str = "auto",
    timeout: float = 20.0,
) -> List[Dict[str, Any]]:
    """One POST carrying every operation; returns each operation's data.

    A per-operation error is isolated to that slot: one dead/renamed channel
    must not drop the other 65 answers, which is exactly what a single
    all-or-nothing error branch would do.
    """
    payload = json.dumps([
        {"query": query, "variables": variables}
        for query, variables in operations
    ]).encode("utf-8")
    req = urllib.request.Request(
        TWITCH_GQL_URL, data=payload, headers=_gql_headers(), method="POST",
    )
    _governor_admit(source, "gql")
    try:
        with rl_counter.request_scope("twitch"):
            with _GQL_OPENER.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:200]
        if e.code == 429:
            note_limit("twitch", kind="gql", status=429, source=source)
        raise RuntimeError(f"Twitch GQL HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Twitch GQL request failed: {e}") from e
    if not isinstance(body, list):
        raise RuntimeError("Twitch GQL batch response is not an array")
    out: List[Dict[str, Any]] = []
    for part in body:
        if not isinstance(part, dict):
            out.append({})
        elif part.get("errors"):
            if _gql_errors_indicate_rate_limit(part):
                _note_gql_rate_limit(part, "other", source)
            out.append({})
        else:
            out.append(part.get("data") or {})
    return out


def _stream_status_from_data(login: str, data: Optional[dict]) -> Optional[dict]:
    """Normalize one GQL `user(login:)` node to the status dict callers use."""
    try:
        user = (data or {}).get("user") or {}
        stream = user.get("stream")
        from services import archive_db
        archive_db.upsert_channel_avatar("twitch", login, user.get("profileImageURL"))
    except Exception as _swallowed:
        logger.debug("avatar upsert failed for %s: %s", login, _swallowed)
        return None
    if not stream:
        return {"live": False, "started_at": None}
    return {
        "live": True,
        "started_at": stream.get("createdAt") or None,
        "title": stream.get("title") or None,
        "viewers": int(stream.get("viewersCount") or 0),
    }


def get_channels_stream_status_sync(
    logins: Sequence[str], *, source: str = "auto"
) -> Dict[str, Optional[dict]]:
    """Live statuses for many logins, ONE GQL POST per 100 logins.

    None for a login whose slot errored — callers must keep their pre-status
    behavior there, same as the single-channel helper.
    """
    names: List[str] = []
    seen: Set[str] = set()
    for raw in logins or ():
        login = (raw or "").strip().lower()
        if login and login not in seen:
            seen.add(login)
            names.append(login)
    out: Dict[str, Optional[dict]] = {}
    for start in range(0, len(names), TWITCH_STATUS_BATCH_LIMIT):
        chunk = names[start:start + TWITCH_STATUS_BATCH_LIMIT]
        ops = [(TWITCH_STREAM_STATUS_QUERY, {"login": login}) for login in chunk]
        try:
            datas = _gql_batch_request(ops, source=source)
        except Exception as exc:
            logger.debug("twitch status batch failed: %s", exc)
            datas = [{} for _ in chunk]
    if len(datas) < len(chunk):
        # A short array must not leave a login without a status (that
        # would send it down the slow yt-dlp fallback for no reason).
        datas = list(datas) + [{}] * (len(chunk) - len(datas))
    for login, data in zip(chunk, datas):
        out[login] = _stream_status_from_data(login, data)
    return out

# Slack for clock skew when deciding whether a VOD predates the ongoing
# stream: a live broadcast's own VOD is only published after it ends, so a
# live stream + a VOD created more than this far before the stream start
# means the VOD is a PREVIOUS broadcast (never the current one).
VOD_STREAM_START_TOLERANCE_SEC = 300.0


def get_channel_stream_status_sync(login: str) -> Optional[dict]:
    """Live status for a Twitch channel: ``{live, started_at}`` or None.

    One cheap GQL query (channel stream node). ``started_at`` is the ISO-8601
    stream start. None means the query failed transiently — callers MUST
    preserve their pre-status behavior in that case.
    """
    login = (login or "").strip().lower()
    if not login:
        return None
    try:
        data = _gql_request(TWITCH_STREAM_STATUS_QUERY, {"login": login})
    except Exception as _swallowed:
        logger.debug("twitch status request failed for %s: %s", login, _swallowed)
        return None
    return _stream_status_from_data(login, data)


def twitch_video_created_at(vod_id_or_url: str) -> Optional[str]:
    """ISO-8601 ``createdAt`` for a single Twitch VOD (one GQL query).

    Accepts a video id or a twitch.tv/videos/{id} URL (same shapes as
    ``_extract_video_id``). None on parse failure, missing video, or a
    transient query failure.
    """
    vid = _extract_video_id(vod_id_or_url)
    if not vid:
        return None
    try:
        data = _gql_request(VIDEO_INFO_QUERY, {"id": vid})
        video = (data or {}).get("video") or {}
        return video.get("createdAt") or None
    except Exception as _swallowed:
        logger.debug("video info lookup failed for %s: %s, vid", _swallowed)
        return None


def is_vod_previous_broadcast(
    vod_created_at: Optional[str],
    stream_status: Optional[dict],
    *,
    tolerance_sec: float = VOD_STREAM_START_TOLERANCE_SEC,
) -> bool:
    """True when a VOD clearly predates the channel's ONGOING live stream.

    A live broadcast's own VOD is published only after the stream ends, so
    while a stream is live the newest listed VOD is always a PREVIOUS
    broadcast — unless its ``createdAt`` sits within ``tolerance_sec`` of the
    stream start (clock skew; the just-ended broadcast case is covered by
    ``live=False``). Stream offline, missing timestamps, or a failed status
    query (None) all return False — never break replay on transient failure.
    """
    if not stream_status or not stream_status.get("live"):
        return False
    stream_start = _iso_ts(stream_status.get("started_at"))
    vod_ts = _iso_ts(vod_created_at)
    if stream_start is None or vod_ts is None:
        return False
    return abs(stream_start - vod_ts) > tolerance_sec


assert "type: ARCHIVE" not in CHANNEL_VIDEOS_QUERY
assert TWITCH_CLIPS_RANGE_FILTER == "ALL_TIME"
# cobalt self-check: fallback on PersistedQueryNotFound (run: python backend/services/twitch_gql_service.py)
if __name__ == "__main__":
    import unittest.mock as _um

    with _um.patch(
        f"{__name__}._gql_persisted",
        side_effect=[
            RuntimeError("PersistedQueryNotFound"),
            {
                "clip": {
                    "playbackAccessToken": {"signature": "sig", "value": "tok"},
                    "videoQualities": [{"quality": 720, "sourceURL": "https://example.com/vid.mp4"}],
                }
            },
        ],
    ) as _m:
        out = get_clip_signed_variants_sync("fakeslug")
    assert _m.call_count == 2, f"fallback not invoked: {(_m.call_count,)}"
    assert out and out[0].get("url", "").endswith("sig=sig&token=tok"), out
    print("cobalt-hash: ok")
