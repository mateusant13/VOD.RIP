"""Kick datatypes and URL helpers (no Playwright dependency)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

try:
    from pydantic import BaseModel
except ImportError:
    import sys
    print("kick_models: pydantic not installed. Kick features disabled.", file=sys.stderr)
    BaseModel = object  # fallback so the module can still be imported


@dataclass
class KickVideo:
    id: str
    title: str
    duration: Optional[float] = None
    thumbnail: Optional[str] = None
    views: Optional[int] = None
    created_at: Optional[str] = None
    channel: Optional[str] = None
    url: Optional[str] = None
    category: Optional[str] = None
    m3u8_url: Optional[str] = None


@dataclass
class KickChannel:
    slug: str
    username: Optional[str] = None
    channel_id: Optional[int] = None
    followers: Optional[int] = None
    is_live: bool = False
    live_title: Optional[str] = None
    viewers: Optional[int] = None
    playback_url: Optional[str] = None
    # Broadcaster-declared language, WS-3 platform clue. None when absent.
    language: Optional[str] = None
    # Live frame the Kick payload already carries (`livestream.thumbnail`).
    # The strip had NO image source at all until the field reached this model
    # (measured 2026-11-23: 20 live tiles, zero <img>). Optional left empty.
    thumbnail: Optional[str] = None


def format_duration(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


# Path words that are NOT a channel slug. Without this list `extract_slug`
# read `https://kick.com/video/<uuid>` as slug `"video"`, which put the wrong
# channel on every URL the app itself builds in that canonical form.
_KICK_RESERVED_SEGMENTS = frozenset(
    {"video", "videos", "clip", "clips", "category", "categories", "browse",
     "search", "api", "dashboard", "following", "messages"}
)


def extract_slug(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
    except Exception:
        # best-effort
        return None
    if "kick.com" not in (parsed.netloc or "").lower():
        return None
    path = (parsed.path or "").strip("/")
    if not path:
        return None
    first = path.split("/")[0] or None
    if first and first.lower() in _KICK_RESERVED_SEGMENTS:
        return None
    return first


_KICK_UUID = r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}"
# BOTH shapes, because the app builds both: `kick.com/<slug>/videos/<uuid>`
# (Kick's own page) and `kick.com/video/<uuid>` (the canonical URL the archive
# feed and the video router hand to the preview). MEASURED 2026-11-09: the
# singular form was rejected by this very parser — 7 of 12 Kick VOD rows
# answered `session HTTP 400: Not a Kick VOD URL: https://kick.com/video/<id>`
# in the click census, i.e. the app refused the URL it had just generated.
_KICK_VOD_PATH = re.compile(rf"/videos?/({_KICK_UUID})", re.I)
_KICK_BARE_UUID = re.compile(rf"({_KICK_UUID})", re.I)


def extract_vod_id(url: str) -> Optional[str]:
    """Kick VOD id from any supported shape (slug/videos/<id>, video/<id>, bare id)."""
    raw = url or ""
    m = _KICK_VOD_PATH.search(raw) or _KICK_BARE_UUID.search(raw)
    return m.group(1) if m else None


def extract_clip_id(url: str) -> Optional[str]:
    m = re.search(r"/clips/([^/?#]+)", url, re.I)
    if m:
        return m.group(1)
    # Wrong path (/videos/clip_…) or bare id
    m = re.search(r"/videos/(clip_[^/?#]+)", url, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(clip_[A-Za-z0-9]+)", url or "")
    return m.group(1) if m else None


def canonical_kick_clip_url(url: str, *, slug: Optional[str] = None, clip_id: Optional[str] = None) -> str:
    """Normalize any Kick clip reference to ``https://kick.com/{slug}/clips/{id}``."""
    cid = clip_id or extract_clip_id(url)
    if not cid:
        raise ValueError(f"Not a Kick clip URL: {url}")
    ch = slug or extract_slug(url)
    if not ch:
        raise ValueError(f"Kick channel slug missing in clip URL: {url}")
    return f"https://kick.com/{ch}/clips/{cid}"
