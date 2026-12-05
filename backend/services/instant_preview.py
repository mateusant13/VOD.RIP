"""Instant previews — the first 6 seconds of every recent VOD a channel has.

For every saved channel the archive scheduler kicks a background pass that
builds a small local MP4 per candidate VOD, so the click can play IMMEDIATELY
while the real session boots (the overlay in ``src/hooks/useInstantPreview``).

Coverage contract (owner requirement, 2026-10-21): the first
``PREVIEW_VODS_PER_PLATFORM`` videos of EACH platform the channel is saved on —
not one video, not one platform. Two rules make that affordable and honest:

* **One download per distinct video.** A simulcast exists as two VODs (Twitch
  and Kick, or YouTube and Twitch). ``_group_candidates`` folds those into one
  group and the clip is downloaded from the highest-priority platform
  (twitch > kick > youtube — Twitch GQL is the app's most mature extractor, then
  Kick API, then YouTube which is bot-gated). The sidecar keeps ``aliases`` with
  every platform copy, so a click on the KICK url still finds the TWITCH clip.
* **Ranked fill order.** Groups are ranked by recency (0 = newest). The pass
  downloads rank 0 for every channel before rank 1 for any, so the clip the
  owner is most likely to click is the first one that exists.

Storage is one MP4 + one JSON sidecar per group:
``<data_dir>/previews/<channel>__<platform>__<vod_id>.mp4``. Legacy
``<channel>.mp4`` pairs (the one-clip-per-channel era) are still served and are
deleted for a channel once its first ranked clip lands.

The pass is best-effort end to end: any failure (extract, download, gate)
skips that candidate and the next periodic pass retries. YouTube work honours
the process-wide bot-gate (services.yt_gate — the same gate the archive worker
uses): the platform is never hit while the freeze is active, and a gate error we
trigger arms the cooldown so the pacing stays intact. The pass runs on its own
daemon thread so the scheduler loop never blocks on a download (yt-dlp's
process-wide lock serializes real downloads anyway).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from services import hidden_spawn

# Deadline for the lazy clip's ffmpeg stream-copy. The input is a window
# ALREADY fetched to local disk with a byte cap, so this is pure disk
# throughput: 30 s is generous, and the same number prog_head.py:840 uses
# for a local ffprobe. A clip build that exceeds it is DECLINED (the
# caller falls back to the live path) rather than left holding a slot.
_CLIP_FFMPEG_TIMEOUT_S = 30.0

logger = logging.getLogger(__name__)

# The first seconds of the VOD, handed to the player while the real media is
# still cold. OWNER CONTRACT (2026-11-09, verbatim): "it should be warm for 5 or
# 8 seconds until the video is truly loaded cold past that". 4 s measured short
# of that ask; 8 s costs one 1 MB range fetch for a muxed 360p YouTube stream
# (`_slice_from_resolved_youtube`) and a 4 s window on the others.
PREVIEW_DURATION_SEC = 8.0
PREVIEW_VODS_PER_PLATFORM = 8  # owner requirement: the first 8 per platform
PLATFORM_ORDER = ("twitch", "kick", "youtube")
_SLUG_KEYS = {"twitch": "twitchSlug", "kick": "kickSlug", "youtube": "youtubeSlug"}

_worker_thread: Optional[threading.Thread] = None
_worker_lock = threading.Lock()

# --- cache ceiling -----------------------------------------------------------
# MEASURED read-only on this box, 2026-10-21, from <data_dir>/previews
# (H:\VOD.RIP-data\previews, the live archive root): 50 files = 165.5 MB, i.e.
# one 6 s clip per channel. Scaling that to the owner's contract —
# 39 saved channels · 50 (channel, platform) pairs → 400 groups at 8 each, then
# deduped across simulcasts — lands near 1.3 GB at 6 s / 720p.
#
# Two knobs keep that honest rather than accidental:
#   * PREVIEW_DURATION_SEC dropped 6 → 4 s (the overlay only has to cover the
#     session boot; 4 s at 720p ≈ 2.2 MB), and
#   * the ceiling is a TOTAL over the directory (there are now up to 24 clips
#     per channel, so a per-channel count is no longer a meaningful bound).
#
# Eviction is rank-aware: the deepest rank (8th video) goes before the newest
# one, because the owner clicks rank 0 far more often than rank 7. Without that,
# a pass that fills the directory would evict exactly the clips it just built.
# 8 s clips are ~1 MB (muxed 360p) to ~5 MB (Twitch 720p); the owner's contract
# is 8 per channel per platform over 76 channels of this archive, which lands
# near 2 GB. Eviction stays rank-aware, so the ceiling thins the 8th rank first.
PREVIEW_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024
# Room to land a pass's worth of clips before the next sweep.
PREVIEW_CACHE_KEEP_FREE_BYTES = 48 * 1024 * 1024
# Downloads per pass. A full fill is ~400 clips; on this box each clip is 20-90 s
# under Steady Watcher's throttle, so an unbounded pass would hold the worker for
# hours and the scheduler's next kick (which no-ops while it is alive) would
# never land. 40 bounds a pass to roughly 15-45 min while still filling rank 0
# for every channel in the first two passes.
PREVIEW_DOWNLOADS_PER_PASS = 40
# Byte-rate ceiling for the preview fill, ONLY the preview fill.
#
# MEASURED 2026-11-08 on this box: while the fill ran, the I: volume sat at
# busy=193 % / q_avg=1.93 / 51.5 ms per op and the owner felt a stutter in
# whatever else he was doing. Nothing about a four-second 720p clip needs the
# whole line: 2.2 MB at 4 MB/s is half a second, and 4 MB/s is still eight
# times faster than the clip can be watched. A user download never passes
# this, so the owner's own clicks keep the full line — this is a ceiling on
# BACKGROUND work, not on the product.
PREVIEW_MAX_RATE_BPS = 4 * 1024 * 1024

_SCHEMA = 2


def previews_dir() -> Path:
    """Root dir for instant preview files — the shared data root (disk_hygiene.data_dir)."""
    from services.disk_hygiene import data_dir

    return data_dir() / "previews"


def _preview_paths(channel_id: str) -> tuple[Path, Path]:
    """Legacy one-clip-per-channel pair (``<channel>.mp4`` + sidecar).

    Kept because ``heavy_cache.purge`` names it directly; the ranked clips use
    :func:`_clip_paths`.
    """
    cid = str(channel_id or "").strip()
    if not cid:
        raise ValueError("channel_id required")
    d = previews_dir()
    return d / f"{cid}.mp4", d / f"{cid}.json"


def _clip_stem(channel_id: str, platform: str, vod_id: str) -> str:
    """File stem for one ranked clip — never a bare channel id.

    ``channel__platform__vod`` so a click can be matched to the exact VOD and
    two platforms of the same channel never overwrite each other.
    """
    cid = _safe_token(channel_id)
    plat = _safe_token(platform).lower()
    vod = _safe_token(vod_id)
    if not cid or not plat or not vod:
        raise ValueError("channel_id, platform and vod_id required")
    return f"{cid}__{plat}__{vod}"


def _safe_token(value: object) -> str:
    """A filename-safe token: letters, digits, dash and underscore only."""
    return re.sub(r"[^A-Za-z0-9_-]+", "", str(value or ""))[:80]


def _clip_paths(stem: str) -> tuple[Path, Path]:
    d = previews_dir()
    return d / f"{stem}.mp4", d / f"{stem}.json"


def _slug(channel: dict, platform: str) -> str:
    return (channel.get(_SLUG_KEYS[platform]) or "").strip()


def pick_platform(channel: dict) -> Optional[str]:
    """First platform with a slug, in twitch > kick > youtube order."""
    for p in PLATFORM_ORDER:
        if _slug(channel, p):
            return p
    return None


def _platforms_for(channel: dict) -> list[str]:
    """Every platform this channel is saved on, in extraction-priority order."""
    return [p for p in PLATFORM_ORDER if _slug(channel, p)]


def _youtube_gate_active() -> bool:
    from services.yt_gate import youtube_gate_active

    return youtube_gate_active()


def _note_gate_if_youtube(exc: BaseException) -> None:
    """Arm the process-wide YouTube bot-gate when a failure is a gate signal
    (same classifier the archive worker uses — keeps pacing intact)."""
    from services.yt_gate import classify_youtube_gate_error, note_youtube_gate

    if classify_youtube_gate_error(exc):
        # surface/origin: this is the on-demand preview the user is
        # watching — a user-initiated metadata request, not worker traffic.
        note_youtube_gate(str(exc)[:200], surface="metadata", origin="user")


# ---------------------------------------------------------------------------
# Platform legs — module-level so tests inject fakes without network.
# ---------------------------------------------------------------------------

def _fetch_recent_vods(
    channel: dict, platform: str, limit: int = PREVIEW_VODS_PER_PLATFORM
) -> list[dict]:
    """Metadata of the channel's most recent VODs on ONE platform, newest first.

    Reuses the app's existing per-channel newest-VOD fetchers verbatim:
    Twitch GQL videos query (twitch_gql_service), Kick VOD API
    (kick_api_service), YouTube channel-streams extract (youtube_service).
    Returned dicts are the normalized preview contract: {platform, title,
    vod_url, vod_id, video_id, duration_sec, created_at}.
    """
    limit = max(1, min(int(limit), PREVIEW_VODS_PER_PLATFORM))
    if platform == "twitch":
        from services.twitch_gql_service import list_channel_videos_sync

        rows = list_channel_videos_sync(
            _slug(channel, "twitch").lower(), limit=limit, source="user"
        )
        out = []
        for r in rows or []:
            vid = str(r.get("id") or "")
            if not vid:
                continue
            out.append({
                "platform": "twitch",
                "title": r.get("title") or "Untitled",
                "vod_url": f"https://www.twitch.tv/videos/{vid}",
                "vod_id": vid,
                "video_id": None,
                "duration_sec": r.get("duration"),
                "created_at": r.get("created_at"),
            })
        return out
    if platform == "kick":
        from services.kick_api_service import list_channel_videos_api

        vids = list_channel_videos_api(
            _slug(channel, "kick").lower(), limit=limit, origin="user"
        )
        slug = _slug(channel, "kick").lower()
        out = []
        for v in vids or []:
            vid = str(getattr(v, "id", "") or "")
            if not vid:
                continue
            out.append({
                "platform": "kick",
                "title": getattr(v, "title", None) or "Untitled",
                "vod_url": getattr(v, "url", None) or f"https://kick.com/{slug}/videos/{vid}",
                "vod_id": vid,
                "video_id": None,
                "duration_sec": getattr(v, "duration", None),
                "created_at": getattr(v, "created_at", None),
            })
        return out
    # youtube — the uploads tab (/videos) is the channel's newest-first list and
    # in practice already contains past live archives (YouTube files them as
    # videos). Top up from /streams only when the uploads tab came back short,
    # so the common case is ONE channel walk rather than two (each walk costs a
    # rate-governor token and ~8 s).
    from services.youtube_service import list_channel_videos_sync

    slug = _slug(channel, "youtube")
    rows = list(list_channel_videos_sync(slug, limit=limit, playlist="videos") or [])
    if len(rows) < limit:
        try:
            extra = list_channel_videos_sync(slug, limit=limit, playlist="streams") or []
        except Exception:  # noqa: BLE001 — a short uploads list is still usable
            extra = []
        seen = {str(r.get("id") or "") for r in rows}
        for row in extra:
            rid = str(row.get("id") or "")
            if rid and rid not in seen:
                seen.add(rid)
                rows.append(row)
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    out = []
    for r in rows[:limit]:  # impl-gate: allow-SILENT-TRUNCATION — limit is the caller-declared fetch bound
        vid = str(r.get("id") or "")
        if not vid:
            continue
        out.append({
            "platform": "youtube",
            "title": r.get("title") or "Untitled",
            "vod_url": f"https://www.youtube.com/watch?v={vid}",
            "vod_id": None,
            "video_id": vid,
            "duration_sec": r.get("duration"),
            "created_at": r.get("created_at"),
        })
    return out


def _fetch_latest_vod(channel: dict, platform: str) -> Optional[dict]:
    """Back-compat single-VOD leg (tests and older call sites)."""
    rows = _fetch_recent_vods(channel, platform, limit=1)
    return rows[0] if rows else None


def _is_media_url(url: str) -> bool:
    """True only for a host that actually serves video bytes.

    `googlevideo` is YouTube's media CDN; everything else the resolver can hand
    back (thumbnails on `i.ytimg.com`, page URLs) answers a few hundred bytes of
    image or HTML at the same Range request — measured 2026-11-09, one such url
    returned `206 image/webp`.
    """
    low = (url or "").lower()
    return "://" in low and ("googlevideo.com/" in low or "googlevideo.com?" in low)


def _slice_from_resolved_youtube(
    url: str, output_path: Path, start_sec: float, end_sec: float
) -> bool:
    """Trim the window from the app's OWN resolved URL — no yt-dlp extract.

    MEASURED 2026-11-09 (this box, `tmp/probe_clip_real.py`): the yt-dlp path
    paid **28 034 ms** for one 4 s 360p slice (a full extract with cookies plus
    the n-challenge), and for DASH-only videos it failed outright with
    `googlevideo dash clip requires local range fetch` — 4 of 10 YouTube rows
    therefore never got an instant clip at all, which is why the owner's
    "top 8 warm" never held on YouTube (82 of 339 clips).

    The preview resolver already holds a MUXED progressive URL for the same
    video (`_extract_youtube_preview_info`, process-cached, 1.8-2.1 s cold) and
    the app's own range fetch takes ~1 MB in 160-200 ms. Trimming that local
    slice produced a playable **8.01 s** clip (h264 640x360 + aac) end to end
    in 20.7 s cold (`tmp/probe_clip_from_window.py`).

    The bytes are fetched HERE and ffmpeg only copies, because ffmpeg's own
    fetch of the same googlevideo URL answered `403 Forbidden` for 2 of 3 URLs
    while the app's client answered 200 on all 3 (`tmp/probe_fresh_trim.py` vs
    `tmp/probe_window_fetch.py`). Returns False when anything is unavailable so
    the caller keeps its proven path.
    """
    def _decline(reason: str) -> bool:
        logger.info("instant clip: fast path declined for %s (%s)", url, reason)
        return False

    if not output_path:
        return _decline("no output path")
    low = (url or "").lower()
    if "youtube.com" not in low and "youtu.be" not in low:
        return False
    try:
        from services.preview.session import _extract_youtube_preview_info
        from services.ytdlp_hls import (
            _fetch_googlevideo_window_local,
            _googlevideo_byte_range,
            _resolve_ffmpeg_exe,
            _tmpdir,
        )

        # SOURCE ORDER, cheapest first. The warm snapshot holds a muxed
        # progressive URL for this very video already (measured 2026-11-09:
        # the app's range fetch on it answers ~1 MB in 172-283 ms), so a warm
        # row costs THREE TENTHS of a second with no extract at all. Only when
        # there is no snapshot does the resolver run (1.8-5.3 s cold).
        media_url = ""
        headers = {}
        muxed = None
        try:
            from services.youtube_innertube import extract_video_id
            from services.preview.warm import _get_session_snapshot

            vid = extract_video_id(url) or ""
            snap = _get_session_snapshot(vid, 360) if vid else None
            if (
            snap
            and snap.get("kind") == "progressive"
            and _is_media_url(snap.get("entry_url") or "")
        ):
                media_url = snap["entry_url"]
                headers = snap.get("http_headers") or {}
        except Exception:  # noqa: BLE001 - the resolver below is the fallback
            media_url = ""
        if not media_url:
            info = _extract_youtube_preview_info(url) or {}
            muxed = next(
                (
                    f
                    for f in (info.get("formats") or [])
                    if f.get("url")
                    and f.get("vcodec") not in (None, "none")
                    and f.get("acodec") not in (None, "none")
                    # A format entry is not necessarily MEDIA. MEASURED
                    # 2026-11-09 on `PQAsERaqRs4`: the resolver handed back one
                    # "format" whose url answered `206 image/webp` — a
                    # THUMBNAIL. Fetching it wrote 24 bytes and the clip was
                    # declined, which is the right outcome only by the 16 KB
                    # floor. Pin the host so a non-media url is never tried.
                    and _is_media_url(f.get("url"))
                ),
                None,
            )
            if not muxed:
                return _decline("resolver returned no muxed progressive format")
            media_url = muxed["url"]
            headers = info.get("http_headers") or {}
        span = _googlevideo_byte_range(
            media_url, start_sec, end_sec, fmt=muxed, vod_duration=0.0
        )
        if not span:
            return _decline("no byte range for the window")
        first, last = int(span[0] or 0), int(span[1] or 0)
        if last <= first or (last - first) > 48 * 1024 * 1024:
            # One window of a muxed 360p stream is ~1 MB for 8 s; anything far
            # larger means the helper could not bound it — keep the old path.
            return _decline(f"window too large: {last - first} bytes")
        tmpdir = _tmpdir(prefix="instant_clip_")
        try:
            src = os.path.join(tmpdir, "window.mp4")
            started_at = _fetch_googlevideo_window_local(
                media_url, start_sec, end_sec, headers, src, None
            )
            if not os.path.isfile(src) or os.path.getsize(src) < 16 * 1024:
                return _decline("window fetch produced no usable file")
            # The BYTES decide, not the url. A googlevideo url answered `206
            # image/webp` for `PQAsERaqRs4` (measured 2026-11-09) — a spent or
            # mis-assigned entry the host guard cannot see. An MP4 window starts
            # with a box header, so `ftyp` inside the first 64 bytes is the
            # cheapest proof that this is media and not a thumbnail.
            with open(src, "rb") as fh:
                head = fh.read(64)
            if b"ftyp" not in head:
                return _decline(f"window is not a video container (head={head[:16]!r})")
            offset = max(0.0, float(start_sec) - float(started_at or 0.0))
            length = max(0.5, float(end_sec) - float(start_sec) - offset)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            # The BYTES are already local: `-headers` is an HTTP-input option
            # and ffmpeg refuses it on a file input ("Option headers not
            # found", measured 2026-11-09), so the command carries no headers.
            cmd = (
                [_resolve_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error"]
                + [
                    "-ss",
                    f"{offset:.3f}",
                    "-t",
                    f"{length:.3f}",
                    "-i",
                    src,
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(output_path),
                ]
            )
            # BOUNDED: this is a stream-copy of an ALREADY-LOCAL window (the
            # bytes were fetched above), so it has no business waiting on a
            # network and no business outliving the caller's whole preview
            # budget. Without a deadline a wedged ffmpeg holds one of the three
            # `_LAZY_BUILD_SLOTS` forever and every later click queues behind
            # it — the exact shape of the 4 852 ms live arm measured 2026-11-15.
            # 30 s is the house ceiling for a local file read (prog_head.py:840
            # uses the same number for a local ffprobe).
            try:
                proc = hidden_spawn.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=_CLIP_FFMPEG_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return _decline(
                    "ffmpeg copy exceeded %gs" % _CLIP_FFMPEG_TIMEOUT_S
                )
            if proc.returncode != 0:
                return _decline(
                    "ffmpeg copy rc=%d %s" % (proc.returncode, (proc.stderr or b"")[:160])
                )
            if not (output_path.is_file() and output_path.stat().st_size > 0):
                return _decline("ffmpeg wrote no output")
            return True
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 - the proven path must still run
        return _decline(f"exception {type(exc).__name__}: {exc}")


def _download_range(url: str, output_path: Path, start_sec: float, end_sec: float) -> None:
    """Slice start_sec..end_sec of a VOD.

    YouTube first tries the app's own resolved progressive URL (a ~1 MB range
    fetch plus a local copy, measured 0.2-0.4 s warm) and falls back to the
    proven `download_video_sync` clip path (HLS sections with download_ranges /
    ffmpeg trim) when that is unavailable — Twitch and Kick always take the
    fallback, which is the cheap path for them already.
    """
    if _slice_from_resolved_youtube(url, output_path, start_sec, end_sec):
        return
    from deps import settings_mgr
    from services.ytdlp_download import download_video_sync

    output_path.parent.mkdir(parents=True, exist_ok=True)
    download_video_sync(
        url=url,
        output_path=str(output_path),
        quality="720",
        crop_start=start_sec,
        crop_end=end_sec,
        settings_mgr=settings_mgr,
        max_rate_bps=PREVIEW_MAX_RATE_BPS,
    )


# ---------------------------------------------------------------------------
# Identity — one clip per distinct video, however many platforms carry it
# ---------------------------------------------------------------------------

# Titles that say nothing about WHICH stream it was. Matching on these would
# fold unrelated VODs together, and showing the wrong clip is worse than
# showing none (the owner sees the magic, then the wrong content).
_GENERIC_TITLES = {
    "", "untitled", "live", "stream", "live stream", "vod", "new stream",
    "gta vi", "league of legends", "valorant", "minecraft", "just chatting",
}

# Two copies of the same simulcast start within minutes of each other and run
# for the same length; different VODs of one channel essentially never do.
_TIME_TOLERANCE_SEC = 20 * 60
_DURATION_TOLERANCE_SEC = 180.0
_TIGHT_DURATION_SEC = 90.0
_TIGHT_TIME_SEC = 10 * 60


def _norm_title(title: object) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()
    return text


def _vod_ts(vod: dict) -> Optional[float]:
    """Creation time as epoch seconds, or None when the platform omits it."""
    raw = vod.get("created_at")
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        # Heuristic: milliseconds vs seconds.
        return val / 1000.0 if val > 10_000_000_000 else val
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _duration(vod: dict) -> Optional[float]:
    try:
        val = float(vod.get("duration_sec"))
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _same_content(a: dict, b: dict) -> bool:
    """True when two platform VODs are (almost certainly) the same stream.

    Deliberately conservative: a false match shows the wrong clip, which is
    worse than a miss (a miss only means "no instant overlay for this one").
    """
    ta, tb = _norm_title(a.get("title")), _norm_title(b.get("title"))
    da, db = _duration(a), _duration(b)
    sa, sb = _vod_ts(a), _vod_ts(b)
    title_matches = bool(ta) and ta == tb and ta not in _GENERIC_TITLES

    if title_matches:
        if da and db:
            return abs(da - db) <= _DURATION_TOLERANCE_SEC
        if sa and sb:
            return abs(sa - sb) <= _TIME_TOLERANCE_SEC
        return False

    # Different/empty titles: only an unmistakable time + length agreement.
    return bool(
        sa and sb and da and db
        and abs(sa - sb) <= _TIGHT_TIME_SEC
        and abs(da - db) <= _TIGHT_DURATION_SEC
    )


def _same_copy(a: dict, b: dict) -> bool:
    """The very same listing row seen twice — not a cross-platform alias."""
    return (
        a is b
        or (
            str(a.get("platform") or "") == str(b.get("platform") or "")
            and str(a.get("vod_url") or "") == str(b.get("vod_url") or "")
        )
    )


def _group_candidates(per_platform: dict[str, list[dict]]) -> list[dict]:
    """Fold the platforms' newest-VOD lists into distinct content groups.

    ``per_platform`` maps platform -> list of normalized VODs (newest first).
    Each group is ``{"vod": <primary vod>, "aliases": [<other copies>]}`` where
    the primary is the highest-priority platform (twitch > kick > youtube), i.e.
    the one whose extractor is easiest to work with. Groups are ordered by
    recency, so rank 0 is the newest distinct video.
    """
    groups: list[dict] = []
    seq = 0
    for platform in PLATFORM_ORDER:
        for vod in per_platform.get(platform) or []:
            seq += 1
            target = None
            for group in groups:
                if _same_content(vod, group["vod"]) or any(
                    _same_content(vod, alias) for alias in group["aliases"]
                ):
                    target = group
                    break
            if target is None:
                groups.append({"vod": vod, "aliases": [], "_seq": seq})
            elif not _same_copy(vod, target["vod"]):
                target["aliases"].append(vod)

    def _sort_key(group: dict) -> tuple[float, int]:
        ts = _vod_ts(group["vod"])
        return (-(ts if ts is not None else 0.0), group["_seq"])

    groups.sort(key=_sort_key)
    for group in groups:
        group.pop("_seq", None)
    return groups


def _probe_id(latest: dict) -> Optional[str]:
    """Stable identity of the newest VOD the preview gate keys on."""
    return (
        latest.get("vod_url")
        or latest.get("vod_id")
        or latest.get("video_id")
    )


def _alias_row(vod: dict) -> dict:
    return {
        "platform": vod.get("platform"),
        "vod_url": vod.get("vod_url") or "",
        "vod_id": vod.get("vod_id"),
        "video_id": vod.get("video_id"),
        "title": vod.get("title") or "",
    }


# ---------------------------------------------------------------------------
# Cleanup + ceiling
# ---------------------------------------------------------------------------

def _sidecar_channel_id(sidecar: dict, stem: str) -> str:
    cid = str(sidecar.get("channel_id") or "").strip()
    if cid:
        return cid
    # Legacy pair and pre-schema-2 sidecars: the stem IS the channel id.
    return stem.split("__", 1)[0]


def _read_sidecar(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _drop_orphan_previews(known: set) -> int:
    r"""Delete clips whose channel is no longer saved, and count the bytes.

    MEASURED (read-only, 2026-10-13, H:\VOD.RIP-data\previews): 29 of the 66
    files there — 144,735,411 bytes = 138.0 MiB — belonged to channel ids that
    are NOT in saved_channels. The only deletion path before this was
    remove_channel_previews(), which the settings route calls for the one
    channel it is deleting right now, so any other removal (an indexed channel
    being forgotten, a settings file rolled back) left its payload behind
    forever. LRU alone cannot fix that: a channel deleted yesterday has a newer
    mtime than a quiet live channel nobody has refreshed in a month, so the
    ceiling would eat the live one first.
    """
    d = previews_dir()
    if not d.is_dir():
        return 0
    # A channel the heavy_cache policy is holding (48h grace / 1h countdown) is
    # NOT an orphan yet: deleting it here would make the grace window dead code,
    # because this pass runs minutes after the removal.
    try:
        from services.heavy_cache import pending_ids

        protected = pending_ids()
    except Exception:  # noqa: BLE001 - policy unavailable => no protection
        protected = set()
    freed = 0
    for jp in list(d.glob("*.json")):
        sidecar = _read_sidecar(jp) or {}
        cid = _sidecar_channel_id(sidecar, jp.stem)
        if cid in known or cid in protected:
            continue
        mp4 = d / f"{jp.stem}.mp4"
        for path in (jp, mp4):
            try:
                if path.is_file():
                    freed += path.stat().st_size
                    path.unlink()
            except OSError:
                logger.debug("orphan preview cleanup failed for %s", path, exc_info=True)
    for mp4 in list(d.glob("*.mp4")):
        if mp4.with_suffix(".json").is_file():
            continue  # its sidecar was handled (and kept) above
        cid = mp4.stem.split("__", 1)[0]
        if cid in known or cid in protected:
            continue
        try:
            if mp4.is_file():
                freed += mp4.stat().st_size
                mp4.unlink()
        except OSError:
            logger.debug("orphan mp4 cleanup failed for %s", mp4, exc_info=True)
    if freed:
        logger.info("previews cache: dropped %d orphan bytes (%d channels kept)", freed, len(known))
    return freed


def _eviction_key(rank: int, mtime: float) -> tuple[int, float]:
    """Deepest rank first, then oldest — see PREVIEW_CACHE_MAX_BYTES."""
    return (rank, mtime)


def _enforce_preview_cache_ceiling(keep=None) -> int:
    """Bound the previews directory to PREVIEW_CACHE_MAX_BYTES.

    Every clip is one mp4 + its json sidecar, so the pair is evicted together
    (an mp4 with no sidecar is invisible to GET /api/previews/status; a
    sidecar with no mp4 advertises a media_url that 404s). Order: deepest rank
    first (rank 7 before rank 0), then least-recently-used. *keep* names a path
    (or paths) the caller just produced, so a refresh that lands above the
    ceiling still serves itself.

    Best-effort end to end: a file that cannot be unlinked is skipped, never
    raised, because this runs on the scheduler's background thread.
    """
    d = previews_dir()
    if not d.is_dir():
        return 0
    if keep is None:
        keep_paths: set[Path] = set()
    elif isinstance(keep, (str, Path)):
        keep_paths = {Path(keep)}
    else:
        keep_paths = {Path(p) for p in keep}  # type: ignore[union-attr]
    pairs: list[tuple[tuple[int, float], Path, Path, int]] = []
    total = 0
    for jp in d.glob("*.json"):
        mp4 = d / f"{jp.stem}.mp4"
        if not mp4.is_file():
            continue  # dangling sidecar: no media, counts for nothing
        try:
            size = jp.stat().st_size + mp4.stat().st_size
            mtime = mp4.stat().st_mtime
        except OSError:
            continue
        sidecar = _read_sidecar(jp) or {}
        try:
            rank = int(sidecar.get("rank"))
        except (TypeError, ValueError):
            # Legacy/pre-schema pair: evict before any ranked clip.
            rank = 99
        pairs.append((_eviction_key(rank, mtime), mp4, jp, size))
        total += size
    target = PREVIEW_CACHE_MAX_BYTES - PREVIEW_CACHE_KEEP_FREE_BYTES
    if total <= target:
        return 0
    freed = 0
    for _key, mp4, jp, size in sorted(pairs, key=lambda item: item[0]):
        if total - freed <= target:
            break
        if mp4 in keep_paths:
            continue
        for path in (mp4, jp):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("preview eviction failed for %s", path, exc_info=True)
        freed += size
    if freed:
        logger.info(
            "previews cache: evicted %d bytes to stay under %d (dir was %d)",
            freed, PREVIEW_CACHE_MAX_BYTES, total,
        )
    return freed


# ---------------------------------------------------------------------------
# Pass
# ---------------------------------------------------------------------------

def _existing_ids(channel_id: str) -> set[str]:
    """Every vod id already cached for this channel, aliases included.

    A clip built from the Twitch copy covers its Kick alias, so the next pass
    must not download the Kick copy as well just because the Twitch listing
    failed that time.
    """
    d = previews_dir()
    if not d.is_dir():
        return set()
    prefix = f"{_safe_token(channel_id)}__"
    ids: set[str] = set()
    sidecars = list(d.glob(f"{prefix}*.json"))
    # The legacy one-clip pair (<channel>.json) is still served, so its VOD
    # already has an instant clip: counting it here keeps the first ranked pass
    # from downloading the same newest VOD a second time.
    legacy = d / f"{channel_id}.json"
    if legacy.is_file():
        sidecars.append(legacy)
    for jp in sidecars:
        try:
            file_stamp = jp.stat().st_mtime_ns
        except OSError:
            continue
        with _list_lock:
            hit = _list_files.get(jp.stem)
        if hit is not None and hit[0] == file_stamp:
            sidecar = hit[1]
        else:
            sidecar = _read_sidecar(jp)
            with _list_lock:
                _list_files[jp.stem] = (file_stamp, sidecar)
        if not sidecar:
            continue
        for key in ("vod_id", "video_id"):
            value = str(sidecar.get(key) or "")
            if value:
                ids.add(value)
        for alias in sidecar.get("aliases") or []:
            if not isinstance(alias, dict):
                continue
            for key in ("vod_id", "video_id"):
                value = str(alias.get(key) or "")
                if value:
                    ids.add(value)
    return ids


# ---------------------------------------------------------------------------
# Failure backoff for ONE candidate.
#
# Measured 2026-10-27 (runs/TC-20261027-preview-3s.md §42): after the startup
# warm wave finished, the app kept performing ~8-12 YouTube extracts per minute
# on a box at 274 ms disk latency. The producer was this pass retrying the same
# candidates: `yt-dlp: ERROR: [youtube] yuW53Wb8yvE: A pagina precisa ser
# atualizada` for the SAME ids, pass after pass, each attempt paying a full
# extract before failing. A failure that is not a gate signal (so it arms no
# freeze) had no memory at all, so "the next periodic pass retries" meant "every
# pass, forever".
#
# A candidate that fails is now skipped for an exponentially growing window
# (5 min doubling, capped at 1 h, keyed per candidate, cleared on success). That
# is the same shape as rate_budget/probe_gate - bounded work, not a pile of
# retries - and it is deliberately per CANDIDATE: one broken video never delays
# the healthy ones in the same channel.
_BACKOFF_BASE_SEC = 300.0
_BACKOFF_MAX_SEC = 3600.0
_fail_lock = threading.Lock()
_failed: dict[str, tuple[float, int]] = {}
# The map above is per PROCESS, and this app is restarted by its supervisor more
# often than a candidate's window expires: measured 2026-11-27, 1 011 failed
# `yt-dlp [kick:vod] ... NOT_FOUND` extracts in 94 minutes (peak 80/min) while
# the in-memory backoff was reset by every restart, so each restart re-paid 300 s
# of known-bad candidates. Persist AGE (seconds since failure, stable across a
# restart) beside the clips, never `monotonic` (process-relative).
_BACKOFF_STATE_NAME = "preview-backoff.json"
_BACKOFF_STATE_PATH: Optional[Path] = None  # tests point this at a tmp file
_BACKOFF_MAX_ENTRIES = 4096  # a fresh storm never ages out, so the cap evicts oldest
_PERSIST_DEBOUNCE_S = 0.25
_persist_last = 0.0
_backoff_loaded = False


def _backoff_state_file() -> Path:
    """Root of the data dir, NOT the clip cache: `previews/` is a bounded clip
    cache whose sweeper may evict, and whose tests assert no stray sidecars."""
    if _BACKOFF_STATE_PATH is not None:
        return _BACKOFF_STATE_PATH
    from services.disk_hygiene import data_dir

    return data_dir() / _BACKOFF_STATE_NAME


def _load_backoff_locked() -> None:
    """Seed `_failed` from disk once; call with `_fail_lock` held.

    The latch is set ONLY on a definitive answer: the file is absent, the read
    succeeded, or the file is corrupt (a corrupt cache is reset, not retried).
    A transient `OSError` (the file being replaced, a sharing violation) must not
    latch an empty map for the life of the process -- the next call retries.
    """
    global _backoff_loaded
    if _backoff_loaded:
        return
    try:
        text = _backoff_state_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        _backoff_loaded = True
        return
    except OSError:
        return
    _backoff_loaded = True
    try:
        raw = json.loads(text)
    except ValueError:
        return
    if not isinstance(raw, dict):
        return
    now = time.monotonic()
    for key, value in raw.items():
        try:
            age, count = float(value[0]), int(value[1])
        except (TypeError, ValueError, IndexError):
            continue
        if age < 0 or count < 1:
            continue
        window = min(_BACKOFF_BASE_SEC * (2 ** max(0, count - 1)), _BACKOFF_MAX_SEC)
        if age < window:
            _failed[key] = (now - age, count)


def _persist_backoff_locked(force: bool = False) -> None:
    """Write the map as `{key: [age_s, count]}`; call with `_fail_lock` held.

    Debounced: a failure storm (1 011 in 94 min measured) must not cost one file
    write per call, and the map can hold 4 096 keys. Losing the newest increment
    of one candidate costs one retry, never the window itself.
    """
    global _persist_last
    now = time.monotonic()
    if not force and now - _persist_last < _PERSIST_DEBOUNCE_S:
        return
    _persist_last = now
    payload = {
        key: [round(now - ts, 3), count] for key, (ts, count) in _failed.items()
        if 0 <= now - ts < _BACKOFF_MAX_SEC
    }
    path = _backoff_state_file()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:  # a cache that cannot write must never break a preview
        logger.debug("instant preview backoff persist failed", exc_info=True)


def _backoff_key(channel_id: str, group: dict) -> str:
    ids = sorted(_group_ids(group))
    return f"{channel_id}|" + ",".join(ids) if ids else f"{channel_id}|?{_claim_stem(channel_id, group) or ''}"


def _backoff_remaining(key: str) -> float:
    """Seconds still owed on this candidate's backoff (0.0 = attempt it)."""
    with _fail_lock:
        _load_backoff_locked()
        hit = _failed.get(key)
    if not hit:
        return 0.0
    ts, count = hit
    window = min(_BACKOFF_BASE_SEC * (2 ** max(0, count - 1)), _BACKOFF_MAX_SEC)
    return max(0.0, window - (time.monotonic() - ts))


def _note_candidate_failure(key: str) -> float:
    """Record a failure; returns the window now owed for it. Survives a restart."""
    with _fail_lock:
        _load_backoff_locked()
        ts, count = _failed.get(key, (0.0, 0))
        count += 1
        _failed[key] = (time.monotonic(), count)
        if len(_failed) > _BACKOFF_MAX_ENTRIES:
            # Two rules, in order: stale entries never need remembering, and a
            # FRESH storm never ages out, so evict the oldest until the cap holds
            # (the earlier age-only rule left 5 000 fresh keys unbounded).
            now = time.monotonic()
            for k, (t, _c) in list(_failed.items()):
                if now - t >= _BACKOFF_MAX_SEC:
                    _failed.pop(k, None)
            if len(_failed) > _BACKOFF_MAX_ENTRIES:
                overflow = len(_failed) - _BACKOFF_MAX_ENTRIES
                for k, _entry in sorted(_failed.items(), key=lambda kv: kv[1][0])[:overflow]:
                    _failed.pop(k, None)
        _persist_backoff_locked()
    return min(_BACKOFF_BASE_SEC * (2 ** max(0, count - 1)), _BACKOFF_MAX_SEC)


def _clear_candidate_failure(key: str) -> None:
    with _fail_lock:
        _load_backoff_locked()
        if _failed.pop(key, None) is not None:
            _persist_backoff_locked(force=True)


def _group_ids(group: dict) -> set[str]:
    """Every platform identity this group covers."""
    ids: set[str] = set()
    for vod in [group["vod"], *(group.get("aliases") or [])]:
        for key in ("vod_id", "video_id"):
            value = str(vod.get(key) or "")
            if value:
                ids.add(value)
    return ids


def _re_rank(stem: str, sidecar: dict, rank: int) -> None:
    """Refresh a cached clip's rank so eviction keeps ordering by usefulness."""
    try:
        current = int(sidecar.get("rank"))
    except (TypeError, ValueError):
        current = None
    if current == rank:
        return
    sidecar["rank"] = rank
    _mp4, json_path = _clip_paths(stem)
    try:
        json_path.write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.debug("preview re-rank failed for %s", json_path, exc_info=True)


def _claim_stem(channel_id: str, group: dict) -> Optional[str]:
    """File stem for a group, or None when the primary platform has no id."""
    vod = group["vod"]
    vod_id = str(vod.get("vod_id") or vod.get("video_id") or "").strip()
    if not vod_id:
        return None
    return _clip_stem(channel_id, vod.get("platform") or "unknown", vod_id)


def _collect_candidates(channel: dict, channel_id: str) -> list[dict]:
    """Newest-VOD lists for every platform of one channel -> ranked groups.

    Applies the gates that must never be bypassed: the platform switch, the
    YouTube bot-gate, the predictive rate budget and the probe gate. Every
    skip is a "try again next pass", never an error.
    """
    from services import probe_gate, rate_budget

    # A dedicated probe key: this pass probes for EIGHT videos, not for "is
    # there a newer one", so the archive scheduler's single-VOD cadence (and the
    # streak the old one-clip pass armed) must not gate it. The backoff that
    # matters here is armed below, on a listing that truly found nothing.
    probe_key = f"preview:{channel_id}"
    per_platform: dict[str, list[dict]] = {}
    for platform in _platforms_for(channel):
        if platform == "youtube" and _youtube_gate_active():
            continue  # bot-gate freeze — never hit YouTube while frozen
        if rate_budget.in_backoff(platform) or rate_budget.auto_exhausted(platform):
            continue  # budget dry — the next (cadence-stretched) pass retries
        if not probe_gate.should_probe(platform, probe_key):
            continue
        try:
            rows = _fetch_recent_vods(channel, platform)
        except Exception as exc:  # noqa: BLE001 — one platform never blocks the rest
            logger.info("instant preview %s %s list failed: %s", channel_id, platform, exc)
            probe_gate.note_probe(platform, probe_key, found_new=False)
            _note_gate_if_youtube(exc)
            continue
        if rows:
            try:
                from services.vod_availability import fresh_verdict_many

                gone = fresh_verdict_many([str(row.get("vod_url") or "") for row in rows])
            except Exception:  # noqa: BLE001 - a marker read must never hide a listing
                gone = {}
            if gone:
                rows = [row for row in rows if str(row.get("vod_url") or "") not in gone]
        if rows:
            per_platform[platform] = rows
            probe_gate.note_probe(
                platform, probe_key, found_new=True, latest_id=_probe_id(rows[0])
            )
        else:
            probe_gate.note_probe(platform, probe_key, found_new=False)
    return _group_candidates(per_platform)


def _write_sidecar(
    json_path: Path, channel_id: str, group: dict, rank: int, platform: str
) -> None:
    vod = group["vod"]
    sidecar = {
        "schema": _SCHEMA,
        "channel_id": channel_id,
        "platform": platform,
        "title": vod.get("title") or "",
        "vod_url": vod.get("vod_url") or "",
        "vod_id": vod.get("vod_id"),
        "video_id": vod.get("video_id"),
        "rank": rank,
        "duration_sec": PREVIEW_DURATION_SEC,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "aliases": [_alias_row(a) for a in group.get("aliases") or []],
    }
    json_path.write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")


def _download_group(channel_id: str, group: dict, rank: int) -> Optional[Path]:
    """Download one group's first seconds; returns the mp4 written, else None."""
    stem = _claim_stem(channel_id, group)
    if stem is None:
        return None
    mp4_path, json_path = _clip_paths(stem)
    platform = group["vod"].get("platform") or "unknown"
    url = group["vod"].get("vod_url") or ""
    if not url:
        return None
    try:
        _download_range(url, mp4_path, 0.0, PREVIEW_DURATION_SEC)
    except Exception:
        # A failed download must not leave a stale sidecar advertising a
        # preview whose mp4 is missing/truncated — drop the pair.
        json_path.unlink(missing_ok=True)
        mp4_path.unlink(missing_ok=True)
        raise
    if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
        raise RuntimeError("preview download produced no output")
    _write_sidecar(json_path, channel_id, group, rank, platform)
    if platform == "youtube":
        _kick_prog_head_warm(url)
    logger.info(
        "instant preview %s rank=%d: %s %s (first %.0fs)%s",
        channel_id, rank, platform, url, PREVIEW_DURATION_SEC,
        f" +{len(group.get('aliases') or [])} alias(es)" if group.get("aliases") else "",
    )
    return mp4_path


def _kick_prog_head_warm(url: str) -> None:
    """Warm the head (ftyp+moov) of the YouTube VOD we just cached a clip of.

    The instant clip covers the first 4 s of the click. What it does NOT cover
    is the browser's `loadedmetadata`, and that is pure container: measured
    2026-10-21 on a 7.5 h VOD, the clip's own stream carries a leading `moov` of
    8.02 MB ending at byte 8,407,328, so the player could not start until it had
    pulled that much through the app — 8.0 s at 1.9 MB/s, and the 4 s overlay
    ran out first. With the head on disk the same request is served locally and
    the player starts on the clip's heels instead of eight seconds behind it.

    Best-effort and non-blocking: the warm runs on GESTURE_WARM_EXECUTOR behind
    the existing WARM_WORK_SEMAPHORE, so it cannot crowd out a click.
    """
    try:
        from services.preview.session import kickoff_youtube_prog_head_warm

        kickoff_youtube_prog_head_warm(url, prefer_height=360)
    except Exception:  # noqa: BLE001 — a cache warm must never fail a pass
        logger.debug("prog head warm kickoff failed for %s", url, exc_info=True)


def _drop_legacy_pair(channel_id: str) -> None:
    """Delete the one-clip-per-channel pair once a ranked clip covers it.

    The legacy file is invisible to the ranked pass but would linger forever
    (its channel is still saved, so the orphan sweep keeps it) and would be
    advertised by /api/previews/status with no rank. It is only dropped when a
    ranked clip carries the SAME VOD — dropping it merely because some ranked
    clip exists would delete rank 0 when the pass skipped rank 0 precisely
    because the legacy clip already covered it.
    """
    d = previews_dir()
    if not d.is_dir():
        return
    legacy_json = d / f"{channel_id}.json"
    legacy = _read_sidecar(legacy_json)
    if not legacy:
        return
    legacy_ids = {
        str(legacy.get(k) or "") for k in ("vod_id", "video_id")
    } - {""}
    if not legacy_ids:
        return
    cid = _safe_token(channel_id)
    for jp in d.glob(f"{cid}__*.json"):
        sidecar = _read_sidecar(jp)
        if not sidecar:
            continue
        for vod in [sidecar, *(sidecar.get("aliases") or [])]:
            if not isinstance(vod, dict):
                continue
            for key in ("vod_id", "video_id"):
                if str(vod.get(key) or "") in legacy_ids:
                    for path in (legacy_json, d / f"{channel_id}.mp4"):
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            logger.debug("legacy preview cleanup failed for %s", path, exc_info=True)
                    return


def _user_busy(quiet_sec: float = 6.0, max_wait_s: float = 15.0) -> bool:
    """True when the owner is using the app (after briefly waiting for quiet).

    The fill is eight clips per platform per channel — hours of background
    downloads on this box once Steady Watcher's throttle is applied. None of
    that may compete with a click, so the loop asks the same question the boot
    warm asks (``services.user_activity``) and stands down while the app is in
    use; the next pass picks up where this one stopped. A gate module that is
    unavailable reads as "not busy", so the fill still works without it.
    """
    try:
        from services.user_activity import wait_until_idle
    except Exception:  # noqa: BLE001 - gate optional by design
        return False
    try:
        return not wait_until_idle(quiet_sec=quiet_sec, max_wait_s=max_wait_s)
    except Exception:  # noqa: BLE001 - a gate must never fail a pass
        return False


# ---------------------------------------------------------------------------
# Lazily-built clip for the VOD the user actually clicked
# ---------------------------------------------------------------------------
#
# The pass fills ranks 0..7 of every channel, which is a best effort on a clock:
# it stands down while the app is in use (`_user_busy`), it is bounded by
# PREVIEW_CACHE_MAX_BYTES, and a channel whose row set changed after the last
# pass has no clip for the row that was just clicked. MEASURED 2026-11-09 on the
# browser falsifier: the `vod` arm's click landed on row 6 of a channel whose
# clip set was 21 minutes stale, waited 3 201 ms for the remote session, and
# missed the 3 000 ms budget by 201 ms — with a warm clip in hand the same click
# paints in 300-900 ms.
#
# So the click asks for its OWN clip: one bounded slice of the exact video that
# was opened, single-flighted per video, deduped against whatever the pass has
# already written, and served from `/api/previews/<stem>/media` like every other
# clip. Cost: the same `_download_range` the pass uses (~0.3 s on a warm
# YouTube snapshot, ~1-3 s cold elsewhere), never more than one per video.
_LAZY_LOCK = threading.Lock()
_LAZY_INFLIGHT: dict[str, threading.Event] = {}
_LAZY_TTL_S = 900.0
# HOW MANY SLICE BUILDS MAY RUN AT ONCE. Each lazy build is a yt-dlp extract plus
# an ffmpeg copy, and the falsifier opens N cards INSIDE ONE browser, so N clicks
# used to mean N concurrent extracts on a box the owner is also using.
# MEASURED 2026-11-15: a nine-cell matrix run put a YouTube LIVE at 4 852 ms —
# the only failing arm — and the same URL measured alone answered in 484 ms with
# every preview call under 100 ms. The live's own clip build is doomed (a live
# has no end; `ensure_clip(wait_s=25)` spent 12 422 ms to answer None), and nine
# of those competing with the sessions is what the run actually paid for.
# Three is the house ceiling for a fan-out on this machine.
_LAZY_BUILD_SLOTS = threading.Semaphore(3)


def lazy_build_slots_free() -> int:
    """Slots currently unused — read by tests and by the failure log."""
    return _LAZY_BUILD_SLOTS._value  # noqa: SLF001 - a Semaphore exposes no getter

_TWITCH_VOD_RE = re.compile(r"twitch\.tv/videos/(\d+)", re.I)
_KICK_VOD_RE = re.compile(r"kick\.com/(?:[^/]+/)?videos?/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", re.I)
_YOUTUBE_VOD_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([\w-]{11})", re.I)


def _opened_ids(url: str) -> Optional[tuple[str, str]]:
    """(platform, vod_id) for an opened URL, or None for a shape we do not clip."""
    raw = url or ""
    m = _TWITCH_VOD_RE.search(raw)
    if m:
        return "twitch", m.group(1)
    m = _KICK_VOD_RE.search(raw)
    if m:
        return "kick", m.group(1)
    m = _YOUTUBE_VOD_RE.search(raw)
    if m:
        return "youtube", m.group(1)
    return None


def _channel_id_for(vod_id: str, platform: str) -> str:
    """The saved channel's id for a VOD, so a lazy clip joins the pass's family."""
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT channel FROM videos WHERE video_id=? AND lower(platform)=? LIMIT 1",
            (vod_id, platform),
        )
        channel = (rows[0][0] if rows else "") or ""
    except Exception:  # noqa: BLE001 - a lookup miss must never block the clip
        channel = ""
    channel = channel.strip()
    if channel:
        return channel
    # Not in the archive (a fresh upload, or an id spelled with a prefix): the
    # stem still has to be unique per video, and the UI matches on vod id.
    return f"click-{platform}"


def _lazy_entry(stem: str, sidecar: dict) -> dict:
    return {
        "clip_id": stem,
        "channel_id": _sidecar_channel_id(sidecar, stem),
        "platform": sidecar.get("platform"),
        "title": sidecar.get("title") or "",
        "vod_url": sidecar.get("vod_url") or "",
        "vod_id": sidecar.get("vod_id"),
        "video_id": sidecar.get("video_id"),
        "rank": int(sidecar.get("rank") or 0),
        "generated_at": sidecar.get("generated_at") or "",
        "aliases": sidecar.get("aliases") or [],
        "media_url": f"/api/previews/{stem}/media",
    }


def _existing_clip(stem: str) -> Optional[dict]:
    mp4_path, json_path = _clip_paths(stem)
    if not (mp4_path.is_file() and mp4_path.stat().st_size > 0):
        return None
    sidecar = _read_sidecar(json_path)
    if not sidecar:
        return None
    age = time.time() - mp4_path.stat().st_mtime
    if age > (_LAZY_TTL_S * 4):
        return None  # the pass will rebuild it; do not serve a half-day-old slice
    return _lazy_entry(stem, sidecar)


def _warm_head_ready(url: str, platform: str) -> bool:
    """Is this VOD's opening already on disk? — the status route's own answer.

    Disk only (`/api/preview/warm/status` is the same call), so asking costs a
    stat, and it is the fact that decides whether a clip is worth slicing.
    """
    try:
        if platform == "YouTube":
            from services.preview.prog_head import prog_head_status

            return bool(prog_head_status(url).get("ready"))
        from services.preview.vod_head import vod_head_status

        return bool(vod_head_status(url, platform).get("ready"))
    except Exception:  # noqa: BLE001 - a status probe must never block a click
        return False


def ensure_clip(url: str, *, wait_s: float = 2.5) -> Optional[dict]:
    """An instant clip for exactly this opened VOD, built on demand.

    Returns the entry when the clip is on disk (reused if the pass already made
    it), or None when the URL is not a VOD shape, the build failed, or it needs
    longer than `wait_s`. A second click on the same video waits on the first
    build instead of slicing twice.

    A WARM ROW IS NOT SLICED. The clip exists to cover a remote session that has
    nothing to show; when the head is on disk the session paints in ~300 ms from
    its own bytes, so a slice here downloads the same seconds a second time, on
    the click's own thread, competing with the serve it was meant to hide.
    Measured 2026-11-09 (`verify-warm-instant.mjs`): the API log carried 248
    `POST /api/previews/clip` — one ffmpeg slice per click — and the warm arms'
    spread (316 ms … 3 493 ms) tracked which clicks paid it. The overlay is
    unaffected for COLD rows: it is what makes those clicks playable at all.

    `wait_s` is 2.5 s — a CLICK's budget, not a download's. Measured on this box:
    a YouTube slice from the warm snapshot answers in 369 ms, a Kick VOD in
    1.1-3.3 s, a Twitch VOD in 4.8-11.3 s. The build is never abandoned: past
    `wait_s` it keeps running on its thread (the playable 8.03 s clip was on
    disk 7 s after a request this call had already answered null for), so the
    answer inside the window is the FAST case and the slow case lands in the
    registry for the next open while the remote session covers the click.
    """
    ids = _opened_ids(url)
    if not ids:
        return None
    platform, vod_id = ids
    if _warm_head_ready(url, platform):
        return None
    channel_id = _channel_id_for(vod_id, platform)
    try:
        stem = _clip_stem(channel_id, platform, vod_id)
    except ValueError:
        return None
    done = _existing_clip(stem)
    if done:
        return done

    with _LAZY_LOCK:
        event = _LAZY_INFLIGHT.get(stem)
        owner = event is None
        if owner:
            event = threading.Event()
            _LAZY_INFLIGHT[stem] = event

    if not owner:
        event.wait(timeout=wait_s)
        result = _existing_clip(stem)
        return result

    def _build() -> None:
        # BOUNDED: see `_LAZY_BUILD_SLOTS`. A build that cannot take a slot waits
        # for one instead of stacking another extract beside it.
        acquired = _LAZY_BUILD_SLOTS.acquire(timeout=max(0.0, wait_s))
        mp4_path, json_path = _clip_paths(stem)
        try:
            if not acquired:
                logger.info("instant clip on click: no build slot within %.1fs for %s", wait_s, url)
                return
            _download_range(url, mp4_path, 0.0, PREVIEW_DURATION_SEC)
            if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
                raise RuntimeError("lazy clip download produced no output")
            _write_sidecar(
                json_path,
                channel_id,
                {"vod": {"platform": platform, "vod_url": url, "vod_id": vod_id,
                         "video_id": vod_id, "title": ""}},
                0,
                platform,
            )
            logger.info("instant clip on click: %s %s (%ds)", channel_id, vod_id, PREVIEW_DURATION_SEC)
        except Exception as exc:  # noqa: BLE001 - the remote session is still the path
            json_path.unlink(missing_ok=True)
            mp4_path.unlink(missing_ok=True)
            logger.info("instant clip on click failed for %s: %s", url, exc)
        finally:
            if acquired:
                _LAZY_BUILD_SLOTS.release()
            with _LAZY_LOCK:
                _LAZY_INFLIGHT.pop(stem, None)
            event.set()

    threading.Thread(target=_build, name=f"instant-clip-{vod_id}", daemon=True).start()
    event.wait(timeout=wait_s)
    return _existing_clip(stem)


def run_pass(channels) -> None:
    """Best-effort pass over every saved channel. Any failure skips the
    candidate and retries on the next pass — never raises out of the loop."""
    known = {str(ch.get("id") or "").strip() for ch in (channels or []) if isinstance(ch, dict)}
    known.discard("")
    # 1. Reclaim what no saved channel owns any more — the measured leak.
    _drop_orphan_previews(known)
    # 2. Bound the directory BEFORE the downloads: the pass must not write
    #    into an over-ceiling directory and then evict what it just produced.
    _enforce_preview_cache_ceiling()

    # 3. Collect every channel's candidates first, then fill RANK BY RANK:
    #    rank 0 for all channels before rank 1 for any. One channel with eight
    #    slow YouTube extracts must not starve the other 38 channels' top clip.
    prepared: list[tuple[str, list[dict]]] = []
    for ch in channels or []:
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("id") or "").strip()
        if not cid:
            continue
        try:
            prepared.append((cid, _collect_candidates(ch, cid)))
        except Exception as exc:  # noqa: BLE001 — one channel never blocks the rest
            logger.info("instant preview %s skipped: %s", cid, exc)
            _note_gate_if_youtube(exc)

    fresh: list[Path] = []
    existing_by_channel = {cid: _existing_ids(cid) for cid, _groups in prepared}
    max_rank = max((len(groups) for _cid, groups in prepared), default=0)
    downloaded = 0
    for rank in range(max_rank):
        for cid, groups in prepared:
            if rank >= len(groups):
                continue
            if downloaded >= PREVIEW_DOWNLOADS_PER_PASS:
                logger.info(
                    "instant preview: pass budget of %d clip(s) reached at rank=%d",
                    PREVIEW_DOWNLOADS_PER_PASS, rank,
                )
                _enforce_preview_cache_ceiling(keep=fresh)
                return
            group = groups[rank]
            if _user_busy():
                logger.info("instant preview: yielding to user activity at rank=%d", rank)
                _enforce_preview_cache_ceiling(keep=fresh)
                return
            cached_ids = existing_by_channel[cid]
            if _group_ids(group) & cached_ids:
                # Same content already cached (possibly from the other platform
                # of a simulcast) — refresh its rank, never re-download.
                stem = _claim_stem(cid, group)
                if stem:
                    mp4_path, json_path = _clip_paths(stem)
                    sidecar = _read_sidecar(json_path) if mp4_path.is_file() else None
                    if sidecar is not None:
                        _re_rank(stem, sidecar, rank)
                continue
            backoff_key = _backoff_key(cid, group)
            owed = _backoff_remaining(backoff_key)
            if owed > 0.0:
                # A candidate that just failed is not retried every pass: the
                # attempt itself costs a full extract, and a box already at
                # 274 ms disk latency cannot afford the same failure twice a
                # minute (see the backoff comment above _BACKOFF_BASE_SEC).
                logger.info(
                    "instant preview %s rank=%d in backoff for %.0fs more: %s",
                    cid, rank, owed, group["vod"].get("vod_url") or "",
                )
                continue
            try:
                written = _download_group(cid, group, rank)
                if written is not None:
                    fresh.append(written)
                    cached_ids.update(_group_ids(group))
                    downloaded += 1
                    _clear_candidate_failure(backoff_key)
            except Exception as exc:  # noqa: BLE001 — one clip never blocks the rest
                url = str(group["vod"].get("vod_url") or "")
                try:
                    from services.vod_availability import is_terminal_gone, remember_gone

                    if is_terminal_gone(exc, url):
                        remember_gone(url, str(exc))
                except Exception:  # noqa: BLE001 - a verdict write never fails the pass
                    logger.debug("instant preview: terminal verdict write failed for %s", url, exc_info=True)
                window = _note_candidate_failure(backoff_key)
                logger.info(
                    "instant preview %s rank=%d skipped for %.0fs: %s",
                    cid, rank, window, exc,
                )
                _note_gate_if_youtube(exc)
        if rank == 0:
            # Every channel got its top clip — retire the legacy pair for the
            # channels whose ranked clips now exist.
            for cid, _groups in prepared:
                _drop_legacy_pair(cid)

    # 4. One more sweep catches the clips this pass just added — but never the
    #    ones it just wrote, which the caller is about to read.
    _enforce_preview_cache_ceiling(keep=fresh)


def refresh_async(channels=None) -> None:
    """Kick a background pass (one at a time — a slow download pass never
    queues behind itself). Called from the archive scheduler pass, so a
    channel add/edit (kick_scheduler_pass) also refreshes previews."""
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_thread = threading.Thread(
            target=run_pass, args=(list(channels or []),), daemon=True,
            name="instant-preview",
        )
        _worker_thread.start()


def remove_channel_previews(channel_id: str) -> int:
    """Delete every preview file of a channel; returns the files removed.

    Covers the ranked clips (``<channel>__<platform>__<vod>``) and the legacy
    one-clip-per-channel pair. Called by the settings route when a channel is
    deleted, and by ``heavy_cache.purge`` when its grace window expires.
    """
    cid = str(channel_id or "").strip()
    if not cid:
        return 0
    d = previews_dir()
    if not d.is_dir():
        return 0
    token = _safe_token(cid)
    removed = 0
    for jp in list(d.glob("*.json")):
        sidecar = _read_sidecar(jp) or {}
        if _sidecar_channel_id(sidecar, jp.stem) != cid and not jp.stem.startswith(f"{token}__"):
            continue
        for path in (jp, d / f"{jp.stem}.mp4"):
            try:
                if path.is_file():
                    path.unlink()
                    removed += 1
            except OSError:
                logger.debug("instant preview cleanup failed for %s", path, exc_info=True)
    return removed


# The status listing is a directory scan: one `glob`, one `json.loads` and one
# `is_file` per cached clip — about 1 500 files on this box's library. Measured
# 2026-10-30 while the owner's other apps held 15-17 of 20 cores: GET
# /api/previews/status answered in 1 191-3 876 ms for a 134 631-byte body, and
# the strip and the click queued behind those scans (afterwards: 80-112 ms).
#
# Two layers, because the scan is what costs and the content almost never
# changes: a key that answers a hit without a single `json.loads` (the directory
# entry stats come from the same directory read), and a per-file mtime map so an
# mtime bump (one clip added) re-reads ONE sidecar instead of 1 500. Both are
# self-invalidating; there is no hook to forget.
#
# The key is the directory mtime PLUS every sidecar's (name, mtime, size), not
# the directory mtime alone: rewriting an existing file in place does NOT move a
# directory's mtime, so `_re_rank` (same stem, new rank) or a sidecar that gained
# aliases kept serving the previous listing until an unrelated file appeared.
_list_cache: tuple[tuple[int, tuple], list[dict]] | None = None
_list_files: dict[str, tuple[int, dict | None]] = {}
_list_lock = threading.Lock()
_list_scan_lock = threading.Lock()


def _list_stamp() -> Optional[tuple[int, tuple]]:
    """Cache key for the status listing, or None when the dir cannot be read."""
    d = previews_dir()
    try:
        dir_stamp = d.stat().st_mtime_ns
        # `os.scandir` carries the entry stats on Windows: no extra syscall per
        # file (a `glob` + `stat` walk over 1 500 sidecars would cost more than
        # the `json.loads` the cache exists to skip).
        with os.scandir(d) as it:
            files = []
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue  # deleted between the listing and the stat
                files.append((entry.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    files.sort()
    return dir_stamp, tuple(files)


def list_previews() -> list[dict]:
    """Status entries for GET /api/previews/status — one per complete
    mp4+sidecar pair, sorted by channel then rank."""
    global _list_cache
    stamp = _list_stamp()
    if stamp is None:
        return []
    with _list_lock:
        if _list_cache is not None and _list_cache[0] == stamp:
            return list(_list_cache[1])
    # Single flight: the app polls this on mount and after every channel save,
    # and the falsifier's arms load five fresh pages in a row. Without the lock
    # each of them repeated the same 1 500-file scan.
    with _list_scan_lock:
        stamp = _list_stamp()
        if stamp is None:
            return []
        with _list_lock:
            if _list_cache is not None and _list_cache[0] == stamp:
                return list(_list_cache[1])
        rows = _scan_previews()
        with _list_lock:
            _list_cache = (stamp, rows)
    return list(rows)


def _scan_previews() -> list[dict]:
    d = previews_dir()
    if not d.is_dir():
        return []
    out: list[dict] = []
    # A WARM ENTRY FOR A VOD THAT IS GONE IS A 404 WITH A CLIP ATTACHED.
    #
    # Measured 2026-11-15 on the live server: of 28 Kick warm entries, 7 answered
    # `404 KickNotFound: Kick VOD not found` on the click and 12 more never became
    # ready (15 s each). The clip on disk outlived its VOD, and the click handed
    # the client an entry the resolve path immediately rejected - the worst shape,
    # because the overlay plays a clip of a video the platform deleted.
    #
    # The verdict is already recorded (`videos.vod_unavailable_at`, written by the
    # resolve path) and this scan never read it - the same defect the channel list
    # had. One read per entry is affordable here: the scan is cached behind
    # `_list_stamp`, and `fresh_verdict` answers None on any DB failure, so a
    # broken archive degrades to today's listing instead of an empty one.
    for jp in d.glob("*.json"):
        if not (d / f"{jp.stem}.mp4").is_file():
            continue  # mp4 evicted — never advertise a media_url that 404s
        sidecar = _read_sidecar(jp)
        if not sidecar:
            continue
        try:
            from services.vod_availability import fresh_verdict

            if fresh_verdict(str(sidecar.get("vod_url") or "")):
                continue  # platform says it is gone: do not advertise it
        except Exception:  # noqa: BLE001 - a marker read never hides a real preview
            logger.debug("instant_preview: verdict read failed for %s", jp.stem, exc_info=True)
        try:
            rank = int(sidecar.get("rank") or 0)
        except (TypeError, ValueError):
            rank = 0
        out.append({
            "clip_id": jp.stem,
            "channel_id": _sidecar_channel_id(sidecar, jp.stem),
            "platform": sidecar.get("platform"),
            "title": sidecar.get("title") or "",
            "vod_url": sidecar.get("vod_url") or "",
            "vod_id": sidecar.get("vod_id"),
            "video_id": sidecar.get("video_id"),
            "rank": rank,
            "generated_at": sidecar.get("generated_at") or "",
            "aliases": sidecar.get("aliases") or [],
            "media_url": f"/api/previews/{jp.stem}/media",
        })
    out.sort(key=lambda row: (row["channel_id"], row["rank"], row["platform"] or ""))
    return out


# --- self-check (pure logic; no network, no DB) -----------------------------

assert pick_platform({"id": "a", "twitchSlug": "t", "kickSlug": "k", "youtubeSlug": "y"}) == "twitch"
assert pick_platform({"id": "a", "twitchSlug": "", "kickSlug": "k", "youtubeSlug": "y"}) == "kick"
assert pick_platform({"id": "a", "twitchSlug": " ", "kickSlug": "", "youtubeSlug": "y"}) == "youtube"
assert pick_platform({"id": "a", "twitchSlug": "", "kickSlug": "", "youtubeSlug": ""}) is None
assert pick_platform({}) is None
assert _platforms_for({"twitchSlug": "t", "kickSlug": "", "youtubeSlug": "y"}) == ["twitch", "youtube"]

_T = {"platform": "twitch", "title": "Ranked grind", "duration_sec": 3600,
      "created_at": "2026-10-20T10:00:00Z", "vod_id": "1", "video_id": None}
_K = {"platform": "kick", "title": "ranked  GRIND!", "duration_sec": 3605,
      "created_at": "2026-10-20T10:02:00Z", "vod_id": "k1", "video_id": None}
_OTHER = {"platform": "twitch", "title": "Another day", "duration_sec": 1200,
          "created_at": "2026-10-19T10:00:00Z", "vod_id": "2", "video_id": None}
assert _same_content(_T, _K) is True  # simulcast: same title + length
assert _same_content(_T, _OTHER) is False
_G = _group_candidates({"twitch": [_T, _OTHER], "kick": [_K]})
assert len(_G) == 2, _G  # the simulcast folded into one group
assert _G[0]["vod"]["platform"] == "twitch", "newest first, easiest platform wins"
assert _G[0]["aliases"][0]["platform"] == "kick"
assert _G[1]["vod"]["vod_id"] == "2"
assert _clip_stem("ch_1", "twitch", "12345") == "ch_1__twitch__12345"
assert _eviction_key(7, 100.0) > _eviction_key(0, 0.0)  # deepest rank evicted first
