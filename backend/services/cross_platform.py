"""When one platform's VOD is walled, fetch the SAME broadcast elsewhere.

The rule this implements, from the owner: a Twitch VOD behind a subscriber wall
is not the end of the download — the same stream usually exists on YouTube (or
Kick), and the product should go get it instead of reporting failure.

Identity is the hard part, and the naive signal is not enough:
  * a title is not identity (channels rename, and "GTA 6" is many streams);
  * a duration within a minute is good evidence for a simulcast, but a
    coincidence is possible on a long channel;
  * frames are NOT reliable either: measured 2026-11-23 on cellbit's 21 Nov
    broadcast, the Twitch clip is a 9:16 VERTICAL crop while the YouTube source
    is 16:9, so at the same second the frames do not even resemble each other.

So identity is decided by AUDIO (chromaprint). An audio fingerprint survives
re-encoding and is untouched by a video crop, which is exactly the case that
defeats frames. `frames` is kept as a secondary confirmation for the case where
both sides are 16:9.
"""
from __future__ import annotations

import logging
import subprocess
from typing import Optional

logger = logging.getLogger(__name__)

# Two simulcasts start within a minute of each other; a 30 s tolerance keeps a
# slightly different trim window from hiding a real mirror.
SIMULCAST_DURATION_TOLERANCE_SEC = 90.0
# Below this mean Hamming distance (out of 32 bits), chromaprint considers two
# windows the same audio. Re-encoding typically lands far below chance (16).
FINGERPRINT_MATCH_MAX = 6.0


# Chromaprint emits one 32-bit sub-fingerprint per ~0.1238 s of audio.
FP_WORD_SEC = 0.1238


def audio_fingerprint(
    url: str, start: float = 0.0, duration: Optional[float] = None,
    timeout: int = 3600,
) -> bytes:
    """Raw chromaprint sub-fingerprints for a media URL.

    `-fp_format 0` is the BINARY format. The muxer DEFAULTS to a base64
    *compressed* payload, which decodes to a length that is not a multiple of 4
    and matches nothing — measured 2026-11-23: the default format gave
    1 358 bytes, while `-fp_format 0` gives a clean word array. This is the
    difference between a working matcher and one that scores noise (a
    re-encoded copy of a clip scored 13.89/32 with the default and 0.30/32
    with the raw format).
    """
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", url]
    if duration:
        cmd += ["-t", f"{duration:.2f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "11025",
            "-f", "chromaprint", "-fp_format", "0", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if not p.stdout:
        raise RuntimeError("chromaprint produced nothing")
    raw = p.stdout
    return raw[: len(raw) // 4 * 4]


def fingerprint_match(ref: bytes, hay: bytes) -> tuple[float, int]:
    """Best mean Hamming distance of `ref` slid through `hay`, and its offset.

    Returns (mean_bits_different, word_offset). Lower is better; a match is a
    window whose mean is far below the 16-bit chance level.
    """
    import numpy as np

    c = np.frombuffer(ref, dtype="<u4").astype(np.uint32)
    h = np.frombuffer(hay, dtype="<u4").astype(np.uint32)
    n = c.size
    if n < 20 or h.size < n:
        return 99.0, -1

    def dist(off: int) -> int:
        return int(np.unpackbits(
            np.ascontiguousarray(c ^ h[off:off + n]).view(np.uint8)
        ).sum()) / n

    best = (99.0, -1)
    # stride 4 first (0.5 s), then refine +/-6 words: the clip is 42 s here, so
    # a 0.5 s stride cannot skip it, and the refine pass lands it exactly.
    for off in range(0, h.size - n + 1, 4):
        d = dist(off)
        if d < best[0]:
            best = (d, off)
    if best[1] >= 0:
        for off in range(max(0, best[1] - 6), min(h.size - n, best[1] + 6) + 1):
            d = dist(off)
            if d < best[0]:
                best = (d, off)
    return best


def same_broadcast_by_audio(
    clip_url: str, candidate_url: str,
) -> tuple[bool, float, int]:
    """True when the clip's audio really appears inside the candidate.

    A clip is short (<= 60 s) and the candidate can be 11 h, so the candidate is
    STREAMED through ffmpeg and only its fingerprint is kept — never the audio
    itself, which would be gigabytes.
    """
    try:
        ref = audio_fingerprint(clip_url)
        hay = audio_fingerprint(candidate_url)
    except Exception:
        logger.debug("fingerprint failed", exc_info=True)
        return False, 99.0, -1
    mean, off = fingerprint_match(ref, hay)
    return mean < FINGERPRINT_MATCH_MAX, mean, off


def duration_is_simulcast(
    a_sec: Optional[float], b_sec: Optional[float],
    tolerance: float = SIMULCAST_DURATION_TOLERANCE_SEC,
) -> bool:
    if not a_sec or not b_sec:
        return False
    return abs(float(a_sec) - float(b_sec)) <= tolerance


# ── mirror discovery ────────────────────────────────────────────────────────
#
# A channel's streams are published on different platforms under different
# titles ("EL BRASILERO QUE EN 12 HORAS…" on Twitch vs "CELLBIT JOGANDO GTA 6
# COMO NUNCA VISTO ANTES" on YouTube), so a title match finds nothing. A
# broadcast is instead recognised by WHAT HAPPENED IN IT, and the cheap
# cross-platform handle on that is a twitch CLIP: it carries
# `videoOffsetSeconds` (an exact second in its own VOD) and public clips exist
# for walls that hide the VOD itself.

def find_mirror_candidates(
    title: str,
    duration_sec: Optional[float],
    youtube_handle: Optional[str],
    *,
    tolerance: float = SIMULCAST_DURATION_TOLERANCE_SEC,
    limit: int = 12,
) -> list[dict]:
    """List same-platform candidates whose duration says "same stream".

    Duration is the cheap filter, not the verdict: on a long-running channel a
    coincidental length is possible, so every candidate this returns still has
    to pass `verify_by_clip_audio`. Keeping it separate means the expensive
    audio pass runs on a handful of rows instead of a whole channel.
    """
    if not youtube_handle or not duration_sec:
        return []
    try:
        from services import archive_ytdlp

        rows = archive_ytdlp.list_channel_videos(
            f"https://www.youtube.com/@{youtube_handle.lstrip('@')}",
            tab="streams",
            limit=max(limit, 6),
        )
    except Exception:
        logger.debug("mirror listing failed", exc_info=True)
        return []
    out = []
    for r in rows:
        d = r.get("duration")
        if not duration_is_simulcast(duration_sec, d, tolerance):
            continue
        out.append({
            "platform": "youtube",
            "video_id": r.get("id") or r.get("video_id"),
            "title": r.get("title"),
            "duration_sec": d,
            "url": f"https://www.youtube.com/watch?v={r.get('id') or r.get('video_id')}",
        })
    return out


# ── the download-time fallback ──────────────────────────────────────────────

# Mirror answers, per broadcast. Never survives a process, and never keys on a
# trim: the value is the broadcast's own mirror, not a window of it.
_MIRROR_CACHE: dict[tuple, Optional[dict]] = {}

# Only a WALL is retried on another platform. A network error has its own retry
# path, and a mirror cannot fix a URL that is genuinely broken.
_WALL_MARKERS = (
    "subscriber-only",
    "subscriber only",
    "does not have access to this",
    "must be logged into an account",
    "no rendition is playable",
    "channel sub",
)


def is_access_wall(exc: BaseException) -> bool:
    """True when the failure is a paywall/login wall, not a network fault."""
    text = str(exc).lower()
    return any(m in text for m in _WALL_MARKERS)


def _channel_handles(platform: str, channel: Optional[str]) -> list[str]:
    """YouTube channel handles to try for a Twitch/Kick login.

    A streamer's live archive usually lives on a dedicated "-lives" handle
    (cellbit -> CellbitLives), which a title/path guess would never find.
    """
    if not channel:
        return []
    c = channel.strip().lstrip("@")
    # `-Lives` first: it is the real archive handle (cellbit -> CellbitLives).
    # Measured 2026-11-23: `cellbitLive` (no "s") is a 404, so trying it before
    # the right one wasted a round trip on every mirror search.
    out = [f"{c}Lives", c, f"{c}Live", f"{c}lives"]
    seen: list[str] = []
    for h in out:
        if h.lower() not in [x.lower() for x in seen]:
            seen.append(h)
    return seen


def find_mirror(
    *,
    platform: str,
    channel: Optional[str],
    duration_sec: Optional[float],
    title: str = "",
    video_id: Optional[str] = None,
) -> Optional[dict]:
    """The first candidate on another platform that looks like the same stream.

    Cheap filters only (platform + duration). The expensive audio proof is a
    separate call so a walled download pays for it at most once per candidate.
    """
    if platform.lower() not in ("twitch", "kick"):
        return None
    if not duration_sec:
        # A WALL ALSO KILLS THE PROBE: yt-dlp's metadata extract raises on a
        # subscriber-only VOD, so `expected_duration` is None exactly when the
        # mirror matters most (measured 2026-11-23, cellbit 2936467645). Ask the
        # archive/GQL for the length instead of giving up.
        duration_sec = broadcast_duration_sec(platform, channel, video_id)
    if not duration_sec:
        return None

    # CACHE PER BROADCAST. A mirror search costs 2-4 yt-dlp channel listings,
    # and one broadcast is downloaded as MANY windows: MEASURED 2026-11-23, 22
    # sequential cuts of the same cellbit broadcast made 22 identical searches,
    # YouTube started throttling, and 11 windows failed with the ORIGINAL wall
    # error because the listing came back empty. The answer for one broadcast
    # cannot change between its own windows.
    cache_key = (platform.lower(), video_id or "", round(float(duration_sec), 1))
    if cache_key in _MIRROR_CACHE:
        cached = _MIRROR_CACHE[cache_key]
        return dict(cached) if cached else None

    for handle in _channel_handles(platform, channel):
        try:
            from services import archive_ytdlp
            rows = archive_ytdlp.list_channel_videos(
                f"https://www.youtube.com/@{handle}", tab="streams", limit=12,
            )
        except Exception:
            logger.debug("mirror listing failed for @%s", handle, exc_info=True)
            continue
        for r in rows or []:
            d = r.get("duration")
            if duration_is_simulcast(duration_sec, d):
                vid = r.get("id") or r.get("video_id")
                if vid:
                    found = {
                        "platform": "youtube",
                        "video_id": vid,
                        "title": r.get("title"),
                        "duration_sec": d,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "handle": handle,
                    }
                    _MIRROR_CACHE[cache_key] = found
                    return dict(found)
    # A throttle is not evidence of absence, but repeating the listing this
    # second will not help either; cache the miss for this broadcast only.
    _MIRROR_CACHE[cache_key] = None
    return None


def verify_mirror_with_clip(
    clip_url: str, mirror_url: str,
) -> tuple[bool, float]:
    """Prove a mirror really carries the broadcast a clip came from.

    `same_broadcast_by_audio` is the arbiter: a clip is a 9:16 crop of a 16:9
    source on these channels, so frames cannot decide it, while audio is
    untouched by a crop. MEASURED 2026-11-23: the right mirror scored 2.59/32
    bits and the two wrong videos on the same channel scored ~14/32 (chance
    is 16), so the separation is wide and not a coincidence.

    Used to confirm a candidate BEFORE a user waits on a multi-hour mirror.
    """
    try:
        ref = audio_fingerprint(clip_url)
        # Probe a bounded window when the mirror is long: the clip is at most a
        # minute, so a whole-11h scan is unnecessary for a yes/no answer once
        # the duration filter has already narrowed the field.
        hay = audio_fingerprint(mirror_url, start=0, duration=1500)
        mean, _ = fingerprint_match(ref, hay)
        return mean < FINGERPRINT_MATCH_MAX, mean
    except Exception:
        logger.debug("clip verification failed", exc_info=True)
        return False, 99.0


def broadcast_id_of(platform: str, url: str) -> Optional[str]:
    """The platform's own id for this broadcast (`/videos/<id>` -> `<id>`)."""
    from urllib.parse import urlparse

    segs = [x for x in urlparse(url).path.split("/") if x]
    if platform == "twitch" and segs[:1] == ["videos"] and len(segs) > 1:
        return segs[1]
    if platform == "kick" and "videos" in segs:
        i = segs.index("videos")
        return segs[i + 1] if len(segs) > i + 1 else None
    return None


def channel_of_broadcast(platform: str, url: str) -> Optional[str]:
    """Which channel owns this broadcast URL.

    A Twitch VOD path is `/videos/<id>` — it does NOT carry the channel, so the
    login has to be asked for (GQL `video(id:) { owner { login } }`). A clip
    path carries it, and a Kick VOD carries a UUID that also needs a lookup.
    """
    from urllib.parse import urlparse

    segs = [x for x in urlparse(url).path.split("/") if x]
    if not segs:
        return None
    if platform == "twitch":
        if "clip" in segs:
            i = segs.index("clip")
            return segs[i - 1] if i > 0 else None
        if segs[0] == "videos" and len(segs) > 1:
            vid = segs[1]
            try:
                import json
                import urllib.request

                q = ('query($id: ID!){video(id:$id){owner{login}}}')
                req = urllib.request.Request(
                    "https://gql.twitch.tv/gql",
                    data=json.dumps({"query": q, "variables": {"id": vid}}).encode(),
                    headers={
                        "Client-Id": "kimne78kx3ncx6brgo4mv6wki5h1ko",
                        "Content-Type": "application/json",
                    },
                )
                body = json.loads(urllib.request.urlopen(req, timeout=20).read())
                owner = ((body.get("data") or {}).get("video") or {}).get("owner") or {}
                return owner.get("login")
            except Exception:
                logger.debug("twitch owner lookup failed for %s", vid, exc_info=True)
                return None
        return segs[0]
    if platform == "kick":
        return segs[0] if segs else None
    return None


def broadcast_duration_sec(
    platform: str, channel: Optional[str], video_id: Optional[str] = None,
) -> Optional[float]:
    """Length of a channel's most recent broadcast, from the archive first.

    Used when the download probe is blocked by the wall itself: the archive row
    or Twitch's GQL length describes the broadcast without touching the media.
    """
    try:
        from services import archive_db

        if video_id:
            # THE row being downloaded, not "the channel's newest": a channel
            # publishes daily, so the newest row is a different broadcast and
            # its duration would filter the right mirror out.
            rows = archive_db.query(
                "SELECT duration_sec FROM videos WHERE platform = ? AND video_id = ?",
                (platform.lower(), video_id),
            )
        elif channel:
            rows = archive_db.query(
                "SELECT duration_sec FROM videos WHERE platform = ? "
                "AND lower(channel) = lower(?) AND duration_sec > 0 "
                "ORDER BY started_at DESC LIMIT 1",
                (platform.lower(), channel),
            )
        else:
            rows = []
        if rows and rows[0]["duration_sec"]:
            return float(rows[0]["duration_sec"])
    except Exception:
        logger.debug("archive duration lookup failed", exc_info=True)
    if platform.lower() == "twitch":
        try:
            import json
            import urllib.request

            q = "query($l:String!){user(login:$l){videos(first:1,type:ARCHIVE){edges{node{lengthSeconds}}}}}"
            req = urllib.request.Request(
                "https://gql.twitch.tv/gql",
                data=json.dumps({"query": q, "variables": {"l": channel}}).encode(),
                headers={
                    "Client-Id": "kimne78kx3ncx6brgo4mv6wki5h1ko",
                    "Content-Type": "application/json",
                },
            )
            body = json.loads(urllib.request.urlopen(req, timeout=20).read())
            edges = (((body.get("data") or {}).get("user") or {}).get("videos") or {}).get("edges") or []
            if edges:
                return float(edges[0]["node"]["lengthSeconds"])
        except Exception:
            logger.debug("gql duration lookup failed", exc_info=True)
    return None
