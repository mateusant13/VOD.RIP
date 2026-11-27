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
from services import hidden_spawn
import time
import threading
from typing import Any, Callable, Optional
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

# Two simulcasts start within a minute of each other; a 30 s tolerance keeps a
# slightly different trim window from hiding a real mirror.
SIMULCAST_DURATION_TOLERANCE_SEC = 90.0
# A refused/empty channel listing is a TRANSIENT throttle, not evidence that a
# mirror does not exist. A cached miss expires quickly; a rate-gate/404 miss is
# never cached at all (see find_mirror).
MIRROR_MISS_TTL_SEC = 120.0
CANDIDATE_SOURCE_TIMEOUT_SEC = 4.0
PLANNER_BUDGET_SEC = 4.5
BROADCAST_START_TOLERANCE_SEC = 900.0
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
    p = hidden_spawn.run(cmd, capture_output=True, timeout=timeout)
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



def _all_mirror_proofs() -> dict[str, dict]:
    """All persisted mirror proofs in ONE read, not one query per archive row."""
    try:
        from services import archive_db

        out: dict[str, dict] = {}
        for row in archive_db.query(
            "SELECT key, value FROM semantic_meta WHERE key LIKE ?",
            ("mirror_proof:%",),
        ):
            key = str(row["key"] or "")
            video_id = key.split(":", 1)[1] if ":" in key else ""
            try:
                proof = json.loads(row["value"])
                start = float(proof["release_timestamp"])
                duration = float(proof["duration"])
            except (ValueError, KeyError, TypeError):
                continue
            if start > 0 and duration > 0:
                out[video_id] = {
                    "id": video_id, "release_timestamp": start,
                    "duration": duration,
                }
        return out
    except Exception:
        logger.debug("bulk mirror proof read failed", exc_info=True)
        return {}



def _all_stored_plans() -> dict[str, dict]:
    """Fresh persisted mirror plans in ONE read, not one `_meta_get` per row.

    The boot warm used to call `mirror_plan_for_source` for every walled video
    sequentially; each call re-read the same `mirror_plan:%` key. On a restart
    none of that changes the answer — the plans are already on disk — so the
    whole pass is duplicate work. Content key: video id plus `proved_at` TTL.
    """
    try:
        from services import archive_db

        out: dict[str, dict] = {}
        for row in archive_db.query(
            "SELECT key, value FROM semantic_meta WHERE key LIKE ?",
            ("mirror_plan:%",),
        ):
            key = str(row["key"] or "")
            video_id = key.split(":", 1)[1] if ":" in key else ""
            try:
                proof = json.loads(row["value"])
                if time.time() - float(proof.get("proved_at") or 0.0) > MIRROR_MISS_TTL_SEC:
                    continue
                plan = proof.get("plan")
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(plan, dict) and plan.get("url"):
                out[video_id] = plan
        return out
    except Exception:
        logger.debug("bulk stored plan read failed", exc_info=True)
        return {}


def warm_walled_plans() -> None:
    """Fill `mirror_plan:` for walled sources in a background pass at boot.

    Plans already persisted for this video id (and still inside their TTL) are
    skipped: a restart must not redo the same work. The remaining rows are
    resolved in a bounded batch instead of one blocking loop. Boot readiness
    never waits on this pass.
    """
    def _run() -> None:
        try:
            from services import archive_db

            rows = archive_db.query(
                "SELECT platform, video_id FROM videos "
                "WHERE vod_unavailable_at IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 20"
            ) or []
        except Exception:
            logger.debug("walled-plan warm read failed", exc_info=True)
            return
        stored = _all_stored_plans()
        pending = [
            row for row in rows
            if str(row["video_id"] or "") not in stored
        ]
        skipped = len(rows) - len(pending)
        started = time.monotonic()

        def _one(row: dict) -> None:
            try:
                plan = mirror_plan_for_source(
                    platform=str(row["platform"] or ""),
                    video_id=str(row["video_id"] or ""),
                    network=False,
                )
                logger.info(
                    "walled-plan warm platform=%s video=%s resolved=%s",
                    row["platform"], row["video_id"], bool(plan),
                )
            except Exception:
                logger.debug("walled-plan warm failed", exc_info=True)

        if pending:
            with ThreadPoolExecutor(
                max_workers=min(4, len(pending)), thread_name_prefix="walled-plan-warm"
            ) as pool:
                list(pool.map(_one, pending))
        logger.info(
            "walled-plan warm: rows=%d cached=%d resolved=%d ms=%d",
            len(rows), skipped, len(pending),
            int((time.monotonic() - started) * 1000),
        )

    threading.Thread(target=_run, daemon=True, name="mirror-plan-warm").start()

def _plan_proof_key(video_id: str) -> str:
    return f"mirror_plan:{video_id}"


def _stored_plan(video_id: str) -> Optional[dict]:
    """A previously proved winner for this source broadcast, not a guess."""
    try:
        from services import archive_db

        raw = archive_db._meta_get(_plan_proof_key(video_id))
        if not raw:
            return None
        proof = json.loads(raw)
        if time.time() - float(proof.get("proved_at") or 0.0) > MIRROR_MISS_TTL_SEC:
            return None
        plan = proof.get("plan")
        return dict(plan) if isinstance(plan, dict) and plan.get("url") else None
    except Exception:
        logger.debug("stored mirror plan failed %s", video_id, exc_info=True)
        return None


def _remember_plan(video_id: str, plan: dict) -> None:
    try:
        from services import archive_db

        archive_db._meta_set(_plan_proof_key(video_id), json.dumps({
            "plan": plan, "proved_at": time.time(),
        }))
    except Exception:
        logger.debug("storing mirror plan failed %s", video_id, exc_info=True)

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


_CANDIDATE_CACHE: dict[tuple, Optional[dict]] = {}


def _epoch_of(value: Any) -> Optional[float]:
    """An epoch from either an ISO timestamp or a numeric yt-dlp field."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if float(value) > 0 else None
    return _iso_epoch(value)


def _archive_broadcast_rows(channel: Optional[str]) -> list[dict]:
    """Archive rows on the same handle, ANY platform — a cheap index read."""
    if not channel:
        return []
    from services.youtube_service import canonical_channel_handle

    handles = {h.lower().lstrip("@") for h in _channel_handles("twitch", channel)}
    handles.add(str(canonical_channel_handle(channel)).lower().lstrip("@"))
    handles.add(str(channel).lower().lstrip("@"))
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT platform, video_id, channel, started_at, ended_at, duration_sec, "
            "title, kind, vod_unavailable_at FROM videos "
            "WHERE lower(channel) IN (" + ",".join("?" * len(handles)) + ") "
            "AND duration_sec > 0 AND kind IN ('stream', 'vod', 'video', 'live') "
            "ORDER BY started_at DESC LIMIT 200",
            sorted(handles),
        )
        return [dict(r) for r in rows]
    except Exception:
        logger.debug("archive mirror candidates failed for %s", channel, exc_info=True)
        return []


def _page_url(platform: str, channel: str) -> str:
    if platform == "twitch":
        return f"https://www.twitch.tv/{channel}"
    if platform == "kick":
        return f"https://kick.com/{channel}"
    return f"https://www.youtube.com/@{channel}/live"


def _platform_vod_rows(platform: str, channel: str, limit: int = 12) -> list[dict]:
    """Public channel listing for one platform. A refusal raises, never vetoes."""
    platform = platform.lower()
    if platform == "youtube":
        from services import youtube_service

        return youtube_service.list_channel_videos_sync(
            f"https://www.youtube.com/@{channel}", limit=limit, enrich=False,
        )
    if platform == "kick":
        from services import kick_api_service

        return kick_api_service.list_channel_videos_sync(
            f"https://kick.com/{channel}", limit=limit,
        )
    if platform == "twitch":
        from services import twitch_gql_service

        return twitch_gql_service.list_channel_videos_sync(channel, limit=limit)
    return []


def _platform_live_status(platform: str, channel: str) -> Optional[dict]:
    """One platform's live arm: broadcast start + playable HLS master.

    A platform that cannot report a START (Kick's channel payload has no
    started_at, and YouTube's live payload has no publish time) yields a dict
    with `live=True` and no `started_at`: the caller logs CANNOT-MEASURE rather
    than inventing a DVR offset. Tests patch THIS seam, not the network libs.
    """
    from services import live_capture

    platform = platform.lower()
    out: dict = {"live": False, "started_at": None, "platform": platform}
    if platform == "twitch":
        from services import twitch_gql_service

        status = twitch_gql_service.get_channel_stream_status_sync(channel) or {}
        out.update(status)
        out["live"] = bool(status.get("live"))
        out["url"] = _page_url(platform, channel)
        if out["live"]:
            info = live_capture.twitch_live_info(channel) or {}
            if not info.get("reason_code"):
                out["master_url"] = info.get("url") or ""
                out["headers"] = info.get("headers") or {}
    elif platform == "kick":
        from services import kick_api_service

        try:
            info = kick_api_service.get_channel_info_sync(
                f"https://kick.com/{channel}",
            ) or {}
        except Exception as exc:
            logger.info("kick live status unavailable: %s", exc)
            return out
        out["live"] = bool(info.get("is_live"))
        out["started_at"] = info.get("started_at") or info.get("live_started_at")
        out["url"] = _page_url(platform, channel)
        if out["live"]:
            live = live_capture.kick_live_info(channel) or {}
            if not live.get("reason_code"):
                out["master_url"] = live.get("url") or ""
                out["headers"] = live.get("headers") or {}
    elif platform == "youtube":
        info = live_capture.youtube_live_info(channel) or {}
        out["live"] = bool(info.get("url") and not info.get("reason_code"))
        out["started_at"] = info.get("started_at") or info.get("release_timestamp")
        out["url"] = _page_url(platform, channel)
        if out["live"]:
            out["master_url"] = info.get("url") or ""
            out["headers"] = info.get("headers") or {}
            out["preview_url"] = info.get("preview_url") or ""
            out["preview_height"] = int(info.get("preview_height") or 0)
            out["preview_ladder"] = info.get("preview_ladder") or []
    if not out["live"]:
        return out
    out["playable_without_login"] = bool(str(out.get("master_url") or ""))
    return out


def _candidate(
    *,
    platform: str, kind: str, video_id: str, start: float,
    duration: float, evidence: str, url: str = "", title: Any = None,
    channel: Any = None, master_url: str = "", headers: Optional[dict] = None,
    preview_url: str = "", preview_height: int = 0,
    preview_ladder: Optional[list] = None,
) -> dict:
    platform = platform.strip().lower()
    if not url:
        url = _page_url(platform, str(channel or "")) if kind == "live" else (
            f"https://www.youtube.com/watch?v={video_id}" if platform == "youtube"
            else f"https://www.twitch.tv/videos/{video_id}" if platform == "twitch"
            else f"https://kick.com/{channel}/videos/{video_id}"
        )
    return {
        "platform": platform, "kind": kind, "video_id": str(video_id or ""),
        "broadcast_start": float(start), "duration_sec": float(duration or 0.0),
        "url": url, "master_url": master_url, "headers": dict(headers or {}),
        "title": title, "channel": channel, "evidence": evidence,
        "playable_without_login": True,
        "preview_url": preview_url, "preview_height": preview_height,
        "preview_ladder": list(preview_ladder or []),
    }

def _guarded_source(name: str, fn: Callable[[], list[dict]]) -> list[dict]:
    try:
        return fn()
    except Exception as exc:
        logger.warning("candidate source %s failed: %s", name, exc)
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
    network: bool = True,
) -> Optional[dict]:
    """Pick the SAME broadcast on any platform, or its in-progress live DVR.

    Identity is the broadcast's own wall-clock start: a candidate must START
    within BROADCAST_START_TOLERANCE_SEC of the source. VOD candidates must
    also agree with their own public metadata on duration (90 s); an in-flight
    live candidate has no duration to compare — its start proves it, and the
    requested source second maps to a DVR offset of `crop + dvr_start_sec`
    (equal to `offset_sec`, because a live starts at the broadcast start).

    Ranking, in order: playable without login, VOD before live, smallest
    broadcast-start delta, then smallest |offset|. A walled/locked candidate
    never enters the ranking. YouTube is ONE source of candidates, never the
    answer by default: archive rows and public listings are read on Kick and
    Twitch too, and each platform's live status supplies the live arm.

    `walled` is the CALLER's verdict, not a second DB read.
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
    try:
        source_duration = float(facts.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        source_duration = 0.0
    src_channel = str(facts.get("channel") or "") or None
    if not src_channel:
        return None

    cached_plan = _stored_plan(str(video_id))
    if cached_plan:
        cached_plan["mirrored_from"] = source_url or cached_plan.get("mirrored_from") or ""
        return cached_plan

    candidates: dict[tuple, dict] = {}
    offers: dict[str, list[dict]] = {}

    def _archive_source() -> list[dict]:
        out: list[dict] = []
        metadata_lookups = 0
        t0 = time.monotonic()
        proofs = _all_mirror_proofs()
        proof_ms = (time.monotonic() - t0) * 1000.0
        t_rows = time.monotonic()
        rows = _archive_broadcast_rows(src_channel)
        row_ms = (time.monotonic() - t_rows) * 1000.0
        for row in rows:
            row_platform = str(row.get("platform") or "").lower()
            if row_platform not in ("twitch", "kick", "youtube"):
                continue
            if row_platform == platform and str(row.get("video_id")) == str(video_id):
                continue
            if row.get("vod_unavailable_at"):
                continue
            row_id = str(row.get("video_id") or "")
            if not row_id:
                continue
            row_duration = float(row.get("duration_sec") or 0.0)
            kind = "live" if (
                row.get("ended_at") is None
                and str(row.get("kind") or "").lower() == "live"
            ) else "vod"
            if row_platform == platform and kind == "live":
                continue
            if row_platform == "youtube":
                info = proofs.get(row_id)
                if not info:
                    if proofs or metadata_lookups >= 1:
                        continue
                    metadata_lookups += 1
                    url = f"https://www.youtube.com/watch?v={row_id}"
                    info = mirror_metadata(url)
                if not info:
                    continue
                start = _mirror_start_epoch(info)
                try:
                    public_duration = float((info or {}).get("duration") or 0.0)
                except (TypeError, ValueError):
                    continue
                if start is None or public_duration <= 0:
                    continue
                if abs(public_duration - row_duration) > SIMULCAST_DURATION_TOLERANCE_SEC:
                    continue
                evidence = "start-epoch match from YouTube release time; metadata duration confirms the archive row"
            else:
                start = _iso_epoch(row.get("started_at"))
                public_duration = row_duration
                evidence = "start-epoch match from archive row; same-handle cross-platform broadcast"
            if start is None or abs(start - source_start) > BROADCAST_START_TOLERANCE_SEC:
                continue
            if kind == "vod" and row_platform != "youtube" and not duration_is_simulcast(
                    source_duration, public_duration):
                continue
            out.append(_candidate(
                platform=row_platform, kind=kind, video_id=row_id, start=start,
                duration=public_duration, evidence=evidence,
                url=None, title=row.get("title"), channel=row.get("channel"),
            ))
        logger.info(
            "candidate source archive local proof_ms=%.1f rows_ms=%.1f "
            "total_ms=%.1f rows=%d offers=%d",
            proof_ms, row_ms, (time.monotonic() - t0) * 1000.0,
            len(rows), len(out),
        )
        return out

    def _listing_source(listing_platform: str) -> list[dict]:
        out: list[dict] = []
        try:
            rows = _platform_vod_rows(listing_platform, src_channel)
        except Exception as exc:
            logger.warning(
                "broadcast listing refused platform=%s channel=%s: %s",
                listing_platform, src_channel, exc,
            )
            return out
        for item in rows or []:
            row_id = str(item.get("id") or item.get("video_id") or "")
            if not row_id or (listing_platform == platform and row_id == str(video_id)):
                continue
            if item.get("vod_unavailable_at") or item.get("locked"):
                continue
            start = _epoch_of(
                item.get("release_timestamp") or item.get("created_at")
                or item.get("started_at")
            )
            duration = float(item.get("duration") or 0.0)
            if start is None or duration <= 0:
                continue
            if abs(start - source_start) > BROADCAST_START_TOLERANCE_SEC:
                continue
            if not duration_is_simulcast(source_duration, duration):
                continue
            out.append(_candidate(
                platform=listing_platform, kind="vod", video_id=row_id,
                start=start, duration=duration,
                evidence="start-epoch match from channel listing; public duration within 90 s",
                url=item.get("url") or "", title=item.get("title"),
                channel=src_channel,
            ))
        return out

    def _live_source(live_platform: str) -> list[dict]:
        out: list[dict] = []
        status = _platform_live_status(live_platform, src_channel) or {}
        if not status.get("live"):
            return out
        start = _epoch_of(status.get("started_at"))
        if start is None:
            logger.info(
                "CANNOT-MEASURE live start platform=%s channel=%s — no DVR offset",
                live_platform, src_channel,
            )
            return out
        if abs(start - source_start) > BROADCAST_START_TOLERANCE_SEC:
            return out
        if status.get("playable_without_login") is False:
            return out
        out.append(_candidate(
            platform=live_platform, kind="live",
            video_id=str(status.get("videoId") or status.get("id") or src_channel),
            start=start, duration=float(status.get("duration_sec") or 0.0),
            evidence="start-epoch match with an in-progress live stream; DVR offset from its start",
            url=status.get("url") or "", title=status.get("title"),
            channel=src_channel, master_url=status.get("master_url") or "",
            headers=status.get("headers"),
            preview_url=status.get("preview_url") or "",
            preview_height=int(status.get("preview_height") or 0),
            preview_ladder=status.get("preview_ladder"),
        ))
        return out

    # The archive source is a LOCAL SQLite read: it is authoritative and runs
    # inline, never raced against a network deadline. Only then do the gated
    # platform sources start, concurrently and bounded.
    try:
        offers["archive"] = _archive_source()
    except Exception as exc:
        logger.warning("candidate source archive failed: %s", exc)
        offers["archive"] = []
    sources: list[tuple[str, Callable[[], list[dict]]]] = [
        *[(f"listing:{p}", lambda p=p: _listing_source(p))
          for p in ("kick", "twitch", "youtube")],
        *[(f"live:{p}", lambda p=p: _live_source(p))
          for p in ("kick", "twitch", "youtube")],
    ]
    if not network:
        sources = []
    threads: list[tuple[str, threading.Thread]] = []
    for name, fn in sources:
        thread = threading.Thread(
            target=lambda n=name, f=fn: offers.__setitem__(n, _guarded_source(n, f)),
            daemon=True, name=f"mirror-source-{name}",
        )
        thread.start()
        threads.append((name, thread))
    deadline = time.monotonic() + PLANNER_BUDGET_SEC
    for name, thread in threads:
        remaining = min(CANDIDATE_SOURCE_TIMEOUT_SEC, deadline - time.monotonic())
        if remaining <= 0:
            logger.warning("candidate source %s skipped: planner budget exhausted", name)
            continue
        thread.join(timeout=remaining)
        if thread.is_alive():
            logger.warning(
                "candidate source %s missed %.1fs deadline; dropped",
                name, CANDIDATE_SOURCE_TIMEOUT_SEC,
            )

    has_vod = False
    for name in ("archive", *[item[0] for item in sources]):
        for cand in offers.get(name) or []:
            if cand["kind"] == "live" and has_vod:
                continue  # a finished VOD always outranks a live DVR
            if cand["kind"] == "vod":
                has_vod = True
            key = (cand["platform"], cand["video_id"], cand["kind"])
            if key not in candidates:
                candidates[key] = cand
    best: Optional[tuple[tuple, dict]] = None
    for cand in candidates.values():
        delta = cand["broadcast_start"] - source_start
        offset = -delta
        if abs(offset) > MIRROR_MAX_OFFSET_SEC:
            continue
        rank = (
            0 if cand.get("playable_without_login") else 1,
            0 if cand["kind"] == "vod" else 1,
            abs(delta), abs(offset),
        )
        cand["offset_sec"] = round(offset, 3)
        cand["delta_sec"] = round(delta, 3)
        if best is None or rank < best[0]:
            best = (rank, cand)
    if best is None:
        logger.info(
            "no proved mirror platform=%s video=%s channel=%s candidates=%d "
            "source_start=%s",
            platform, video_id, src_channel, len(candidates), source_start,
        )
        return None
    cand = best[1]
    offset = float(cand["offset_sec"])
    evidence = (
        f"ranked by playability, vod-before-live, start delta {abs(cand['delta_sec']):.1f}s "
        f"and |offset| {abs(offset):.1f}s: {cand['evidence']}"
    )
    plan = {
        "url": cand["master_url"] or cand["url"],
        "video_url": cand["url"],
        "platform": cand["platform"],
        "kind": cand["kind"],
        "video_id": cand["video_id"],
        "channel": cand.get("channel"),
        "title": cand.get("title"),
        "duration_sec": float(cand.get("duration_sec") or 0.0),
        "offset_sec": round(offset, 3),
        "start_sec": round(cand["broadcast_start"], 3),
        "source_start_sec": round(source_start, 3),
        "mirror_start_sec": round(cand["broadcast_start"], 3),
        "broadcast_start_delta_sec": float(cand["delta_sec"]),
        "dvr_start_sec": round(offset, 3) if cand["kind"] == "live" else 0.0,
        "headers": cand.get("headers") or {},
        "preview_url": cand.get("preview_url") or "",
        "preview_height": int(cand.get("preview_height") or 0),
        "preview_ladder": cand.get("preview_ladder") or [],
        "mirrored_from": source_url or f"{platform}/{video_id}",
        "evidence": evidence,
    }
    _remember_plan(str(video_id), plan)
    return plan
