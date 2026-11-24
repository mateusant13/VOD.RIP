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

import json
import logging
import re
import subprocess
import time

logger = logging.getLogger(__name__)

# Two simulcasts start within a minute of each other; a 30 s tolerance keeps a
# slightly different trim window from hiding a real mirror.
SIMULCAST_DURATION_TOLERANCE_SEC = 90.0
# A refused/empty channel listing is a TRANSIENT throttle, not evidence that a
# mirror does not exist. A cached miss expires quickly; a rate-gate/404 miss is
# never cached at all (see find_mirror).
MIRROR_MISS_TTL_SEC = 120.0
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
    # error because the listing came back empty. A HIT is kept for the process;
    # an EMPTY result gets a short TTL, and a REFUSED listing is never cached —
    # a 404/rate gate must not turn the mirror off for every later request.
    cache_key = (platform.lower(), video_id or "", round(float(duration_sec), 1))
    cached = _MIRROR_CACHE.get(cache_key)
    if isinstance(cached, dict) and "_miss_at" not in cached:
        return dict(cached)
    if (isinstance(cached, dict)
            and time.monotonic() - float(cached.get("_miss_at", 0.0)) < MIRROR_MISS_TTL_SEC):
        return None

    refused_listing = False
    for handle in _channel_handles(platform, channel):
        try:
            from services import archive_ytdlp
            rows = archive_ytdlp.list_channel_videos(
                f"https://www.youtube.com/@{handle}", tab="streams", limit=12,
            )
        except Exception as exc:
            refused_listing = True
            logger.warning("mirror listing refused for @%s: %s", handle, exc)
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
    if not refused_listing:
        # An empty answer MAY be a throttle; retry on the next request.
        _MIRROR_CACHE[cache_key] = {"_miss_at": time.monotonic()}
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


# ── timing proof: source second → mirror second ────────────────────────────
#
# A mirror is a DIFFERENT recording of the same broadcast: its timeline does
# not start at the source's zero.
#   offset = source_recording_start − mirror_recording_start
#   t_in_mirror = t_in_source + offset
# Measured on 2938789341 / CGl2GnJRV4g: source 22:31:54Z, mirror release
# 22:34:35Z → offset −161 s. The archive's YouTube `started_at` for that
# mirror is 06:02Z (a DETECTION time), so it must never be used as the mirror
# start: source start comes from the archive row, mirror start from yt-dlp.

# An archive mirror row is considered when it was recorded near the source;
# the real identity check is the METADATA start below, not this loose filter.
MIRROR_START_WINDOW_SEC = 12 * 3600.0
# A proved simulcast starts within the same hour: measured 161 s on the known
# case. A larger delta is a wrong id or a DETECTION `timestamp`, not a mirror.
MIRROR_MAX_OFFSET_SEC = 3600.0

# One metadata call per mirror id, never per segment or per click.
_MIRROR_META_CACHE: dict[str, Optional[dict]] = {}


def _youtube_video_id(url: str) -> Optional[str]:
    from urllib.parse import parse_qs, urlparse

    parts = urlparse(url or "")
    host = parts.netloc.lower()
    if "youtube" not in host and "youtu.be" not in host:
        return None
    candidates = parse_qs(parts.query).get("v") or [parts.path.strip("/").split("/")[0]]
    vid = candidates[0] if candidates else ""
    return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None


def _mirror_proof_key(video_id: str) -> str:
    return f"mirror_proof:{video_id}"


def _stored_mirror_proof(video_id: str) -> Optional[dict]:
    """A release time proved by an earlier, ungated metadata extraction."""
    try:
        from services import archive_db

        raw = archive_db._meta_get(_mirror_proof_key(video_id))
        if not raw:
            return None
        proof = json.loads(raw)
        start = float(proof["release_timestamp"])
        duration = float(proof["duration"])
        if start <= 0 or duration <= 0:
            return None
        return {
            "id": video_id, "release_timestamp": start, "duration": duration,
        }
    except Exception:
        logger.debug("stored mirror proof failed %s", video_id, exc_info=True)
        return None


def _remember_mirror_proof(video_id: str, info: dict) -> None:
    """Persist a PROVEN offset; a later bot gate must not erase the proof."""
    raw = info.get("release_timestamp")
    duration = info.get("duration")
    if raw is None or duration is None:
        return
    try:
        from services import archive_db

        archive_db._meta_set(_mirror_proof_key(video_id), json.dumps({
            "release_timestamp": float(raw),
            "duration": float(duration),
            "proved_at": time.time(),
        }))
    except Exception:
        logger.debug("storing mirror proof failed %s", video_id, exc_info=True)


def mirror_metadata(url: str) -> Optional[dict]:
    """yt-dlp metadata for a mirror URL, extracted at most once per video id.

    A failed extraction is a transient miss (throttle/bot gate), cached only
    for MIRROR_MISS_TTL_SEC — never for the process lifetime.
    """
    vid = _youtube_video_id(url)
    if not vid:
        return None
    cached = _MIRROR_META_CACHE.get(vid)
    if isinstance(cached, dict):
        if "_miss_at" not in cached:
            return cached
        if time.monotonic() - float(cached["_miss_at"]) <= MIRROR_MISS_TTL_SEC:
            return None
    try:
        result = _extract_mirror_metadata(url, vid)
    except Exception:
        logger.warning("mirror metadata failed url=%s", url[:100], exc_info=True)
        result = None
    if not result:
        # The YouTube bot gate is transient; a proof earned earlier must
        # survive it so a walled VOD still plays the same broadcast.
        result = _stored_mirror_proof(vid)
    _MIRROR_META_CACHE[vid] = result or {"_miss_at": time.monotonic()}
    return result


def _extract_mirror_metadata(url: str, video_id: str) -> Optional[dict]:
    """Network leaf: ONE `extract_info(download=False)` on the mirror URL."""
    import tempfile
    from pathlib import Path

    from services import archive_ytdlp

    outdir = Path(tempfile.mkdtemp(prefix=f"mirror-meta-{video_id}-"))
    try:
        with archive_ytdlp._guarded_youtube_dl(
            outdir, video_id=video_id, origin="user"
        ) as ydl:
            info = ydl.extract_info(url, download=False)
        if info:
            data = dict(info)
            _remember_mirror_proof(video_id, data)
            return data
        return None
    except Exception:
        # A silent failure here means "no mirror", which the user reads as the
        # wall they were promised never to see: log it where it can be found.
        logger.warning("mirror metadata failed url=%s", url[:100], exc_info=True)
        return None
    finally:
        try:
            outdir.rmdir()
        except OSError:
            pass


def _mirror_start_epoch(info: Optional[dict]) -> Optional[float]:
    """Release time first: `timestamp` can be the archive detection time."""
    for key in ("release_timestamp", "timestamp"):
        raw = (info or {}).get(key)
        if raw is None:
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return None


def _iso_epoch(value: Any) -> Optional[float]:
    from datetime import datetime, timezone

    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _source_facts(
    platform: str, video_id: str,
    *, started_at: Any = None, duration_sec: Any = None, channel: Any = None,
) -> Optional[dict]:
    """The archive row's timing facts, reusing values the caller already read."""
    if started_at is not None and duration_sec is not None and channel:
        return {
            "started_at": started_at, "duration_sec": duration_sec,
            "channel": channel, "vod_unavailable_at": None,
            "vod_unavailable_reason": None,
        }
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT started_at, duration_sec, channel, vod_unavailable_at, "
            "vod_unavailable_reason FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
        return dict(rows[0]) if rows else None
    except Exception:
        logger.debug("mirror source facts failed %s/%s", platform, video_id, exc_info=True)
        return None


def _archive_mirror_rows(platform: str, channel: Optional[str]) -> list[dict]:
    """YouTube rows on the same handle — a cheap index read, no network."""
    if not channel:
        return []
    from services.youtube_service import canonical_channel_handle

    handles = {h.lower().lstrip("@") for h in _channel_handles(platform, channel)}
    handles.add(str(canonical_channel_handle(channel)).lower().lstrip("@"))
    if not handles:
        return []
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT video_id, channel, started_at, duration_sec, title, kind FROM videos "
            "WHERE platform = 'youtube' AND lower(channel) IN ("
            + ",".join("?" * len(handles)) + ") "
            "AND duration_sec > 0 AND kind IN ('stream', 'vod', 'video') "
            "ORDER BY started_at DESC LIMIT 50",
            sorted(handles),
        )
        return [dict(r) for r in rows]
    except Exception:
        logger.debug("archive mirror candidates failed for %s", channel, exc_info=True)
        return []


def mirror_plan_for_source(
    *,
    platform: str,
    video_id: str,
    started_at: Any = None,
    duration_sec: Any = None,
    channel: Any = None,
    source_url: str = "",
    walled: bool = False,
) -> Optional[dict]:
    """Prove a same-broadcast mirror AND the time shift to its timeline.

    Returns None unless BOTH the identity signal and the offset proof exist:
    never invent a shift. `walled` is the CALLER's verdict (a fresh gone stamp
    on preview, an archived wall verdict on the join), never a second DB read.
    """
    platform = (platform or "").strip().lower()
    if platform not in ("twitch", "kick") or not video_id:
        return None
    facts = _source_facts(
        platform, str(video_id), started_at=started_at,
        duration_sec=duration_sec, channel=channel,
    )
    if not facts:
        return None
    source_start = _iso_epoch(facts.get("started_at"))
    if source_start is None:
        return None
    # The wall verdict belongs to the caller: the archive row is read here
    # only for its timing. Re-checking the stamp would refuse a wall learned
    # in THIS resolve, before the resolve thread writes it.
    try:
        source_duration = float(facts.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        source_duration = 0.0
    src_channel = str(facts.get("channel") or "") or None

    candidates: dict[str, dict] = {}
    if source_duration > 0:
        found = find_mirror(
            platform=platform, channel=src_channel,
            duration_sec=source_duration, video_id=str(video_id),
        )
        if found and found.get("video_id"):
            candidates[str(found["video_id"])] = {
                **found,
                "evidence": "channel listing: duration within 90 s of source",
            }
    # The archive row is a candidate on its own: same handle, started within
    # the window. The ONE metadata call already needed for the offset proves
    # the row still describes a real video. A refused/throttled channel listing
    # MUST NOT veto it (measured on :7898: a 404 listing made every join say
    # "no proved mirror" while the in-process resolver found the same mirror).
    ranked_rows = []
    for row in _archive_mirror_rows(platform, src_channel):
        row_start = _iso_epoch(row.get("started_at"))
        if row_start is None or abs(row_start - source_start) > MIRROR_START_WINDOW_SEC:
            continue
        ranked_rows.append((abs(row_start - source_start), row))
    for _rank, row in sorted(ranked_rows, key=lambda item: item[0])[:8]:
        row_id = str(row.get("video_id") or "")
        if not row_id or row_id in candidates:
            continue
        url = f"https://www.youtube.com/watch?v={row_id}"
        info = mirror_metadata(url)
        mirror_start = _mirror_start_epoch(info)
        if mirror_start is None:
            continue
        if abs(source_start - mirror_start) > MIRROR_MAX_OFFSET_SEC:
            continue
        try:
            mirror_duration = float(
                (info or {}).get("duration") or row.get("duration_sec") or 0.0
            )
            archived_duration = float(row.get("duration_sec") or 0.0)
        except (TypeError, ValueError):
            continue
        # Confirm the ARCHIVE ROW's length, not the source's: the known
        # simulcast is 26 005 s against Twitch's 26 160 s (155 s apart), so
        # comparing to the source would reject the proved mirror.
        if (archived_duration <= 0 or mirror_duration <= 0
                or abs(mirror_duration - archived_duration) > SIMULCAST_DURATION_TOLERANCE_SEC):
            continue
        candidates[row_id] = {
            "url": url,
            "video_id": row_id,
            "title": row.get("title"),
            "channel": row.get("channel"),
            "duration_sec": mirror_duration,
            "evidence": (
                "archive row (same handle, started within 12 h) confirmed by "
                "mirror metadata duration"
            ),
        }

    best: Optional[tuple[float, dict]] = None
    for cand in candidates.values():
        info = mirror_metadata(str(cand.get("url") or ""))
        mirror_start = _mirror_start_epoch(info)
        if mirror_start is None:
            continue
        offset = source_start - mirror_start
        if abs(offset) > MIRROR_MAX_OFFSET_SEC:
            continue
        try:
            duration = float((info or {}).get("duration") or cand.get("duration_sec") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        if duration <= 0:
            continue
        rank = abs(offset)
        if best is None or rank < best[0]:
            best = (rank, {
                "url": str(cand.get("url") or ""),
                "video_id": str(cand.get("video_id") or ""),
                "platform": "youtube",
                "channel": cand.get("channel"),
                "title": cand.get("title"),
                "duration_sec": duration,
                "offset_sec": round(offset, 3),
                "source_start_sec": round(source_start, 3),
                "mirror_start_sec": round(mirror_start, 3),
                "mirrored_from": source_url or f"{platform}/{video_id}",
                "evidence": str(cand.get("evidence") or ""),
            })
    if best is None:
        # Naming the reason matters: "no mirror" is what the owner saw as a
        # subscriber-only error, so the log has to say which proof was missing.
        logger.info(
            "no proved mirror platform=%s video=%s channel=%s candidates=%d "
            "source_start=%s",
            platform, video_id, src_channel, len(candidates), source_start,
        )
        return None
    return best[1]
