"""Deterministic VOD stitching for the research-thread gallery.

The media leaves are the repo's own entrypoints: ``ytdlp_download.build_url``
plus ``download_video_sync`` (which already dispatches HLS segments, direct
range trims and yt-dlp ``download_sections`` — see ytdlp_download.py:1756),
and ``ytdlp_ffmpeg._run_ffmpeg`` / ``ffmpeg_h264_encode_args`` for muxing.
Everything between those leaves — windowing, the SQLite clip cache, chapter
timeline, receipts and typed refusals — is local, bounded and testable.
"""
from __future__ import annotations

import os

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import hashlib
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

DEFAULT_GALLERY_ROOT = Path("H:/VOD.RIP-data/gallery")  # impl-gate: allow-DEFAULT-PATH-DRIFT — owner contract local://gallery-contract.md §2 mandates this root
DEFAULT_QUALITY = "720p"
DEFAULT_PAD_SEC = 30.0
HOUR_SEC = 3600.0
CLIP_WEIGHT_BONUS = 1.0
MAX_TITLE_CHARS = 90

# Hard ceilings: no unbounded loop, fan-out or in-memory accumulation.
MAX_EVENTS = 400
MAX_SEGMENTS = 64
MAX_TOTAL_SEC = 6 * 3600
MAX_CACHE_ROWS = 512

_CANONICAL_PLATFORM = {
    "youtube": "YouTube",
    "twitch": "Twitch",
    "kick": "Kick",
}

Resolver = Callable[[Mapping[str, Any], Mapping[str, float], str, str], Optional[str]]
Runner = Callable[[list[str]], Any]


class StitchError(RuntimeError):
    """Typed stitch refusal, carrying a stable machine-readable code."""

    code = "stitch_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


class NoMediaError(StitchError):
    """No playable media exists for one or every requested window."""

    code = "no_media"


class StitchLimitExceeded(StitchError):
    """The bounded plan would exceed an event/segment/duration ceiling."""

    code = "limit_exceeded"


class MediaFetchError(StitchError):
    """The repo's downloader could not produce a clip for a window."""

    code = "media_fetch_failed"


def cache_key(video_id: str, start_sec: float, end_sec: float, quality: str) -> str:
    """Stable cache identity for exactly one (video, window, quality)."""
    payload = json.dumps(
        [str(video_id), round(float(start_sec), 3), round(float(end_sec), 3), str(quality)],
        ensure_ascii=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf8")).hexdigest()


def segments_from_events(
    events: Sequence[Mapping[str, Any]],
    *,
    pad: float = DEFAULT_PAD_SEC,
    max_events: int = MAX_EVENTS,
    max_segments: int = MAX_SEGMENTS,
    max_total_sec: float = MAX_TOTAL_SEC,
) -> list[dict[str, Any]]:
    """Turn thread events into padded, clamped, per-VOD merged cut windows.

    Overlapping windows of the same VOD are merged so one network fetch serves
    every event in them. The result is sorted by (start, end, video, platform)
    and is independent of dict insertion order.
    """
    rows = list(events)
    if len(rows) > max_events:
        raise StitchLimitExceeded(
            f"{len(rows)} events exceeds the {max_events}-event ceiling",
            limit="events", value=len(rows), ceiling=max_events,
        )
    if pad < 0:
        raise StitchError("pad must be >= 0", limit="pad", value=pad)

    padded: list[dict[str, Any]] = []
    for row in rows:
        platform = str(row.get("platform") or "").strip().lower()
        if platform not in _CANONICAL_PLATFORM:
            raise StitchError(
                f"unsupported platform {platform!r}", code_detail="bad_platform",
            )
        video_id = str(row.get("video_id") or "").strip()
        if not video_id:
            raise StitchError("event has no video_id", code_detail="bad_event")
        raw_start = row.get("start_sec")
        raw_end = row.get("end_sec")
        if raw_start is None or raw_end is None:
            raise StitchError("event has no time range", code_detail="bad_event")
        try:
            start = float(raw_start)
            end = float(raw_end)
        except (TypeError, ValueError) as exc:
            raise StitchError("event has an invalid time range") from exc
        if not (math.isfinite(start) and math.isfinite(end)) or end <= start:
            raise StitchError("event has an invalid time range")
        padded.append({
            "platform": platform,
            "video_id": video_id,
            "start": max(0.0, start - pad),
            "end": end + pad,
            "events": [dict(row)],
        })

    padded.sort(key=lambda s: (s["start"], s["end"], s["video_id"], s["platform"]))
    merged: list[dict[str, Any]] = []
    for item in padded:
        current = merged[-1] if merged else None
        if (
            current is not None
            and current["platform"] == item["platform"]
            and current["video_id"] == item["video_id"]
            and item["start"] <= current["end"]
        ):
            current["end"] = max(current["end"], item["end"])
            current["events"].extend(item["events"])
        else:
            merged.append(item)

    if len(merged) > max_segments:
        raise StitchLimitExceeded(
            f"{len(merged)} segments exceeds the {max_segments}-segment ceiling",
            limit="segments", value=len(merged), ceiling=max_segments,
        )
    total = sum(s["end"] - s["start"] for s in merged)
    if total > max_total_sec:
        raise StitchLimitExceeded(
            f"{total:.1f}s exceeds the {max_total_sec}s total-duration ceiling",
            limit="total_sec", value=total, ceiling=max_total_sec,
        )
    for segment in merged:
        segment["duration"] = segment["end"] - segment["start"]
        segment["clip_hint"] = any(ev.get("clip") for ev in segment["events"])
    return merged


def _event_weight(event: Mapping[str, Any]) -> float:
    """A clip is an extra hint, never a requirement: it only weights titles."""
    try:
        score = float(event.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    clip = event.get("clip")
    bonus = 0.0 if not clip else CLIP_WEIGHT_BONUS
    return score + bonus


def _title(event: Mapping[str, Any]) -> str:
    snippet = " ".join(str(event.get("snippet") or "").split())
    if not snippet:
        snippet = f"{event.get('platform', '?')}/{event.get('video_id', '?')}"
    return snippet[:MAX_TITLE_CHARS]


def build_chapters(
    segments: Sequence[Mapping[str, Any]],
    total_sec: float,
    gallery_id: str,
) -> list[dict[str, Any]]:
    """Bucket events into 1h chapters of the STITCHED timeline (not wall time)."""
    if total_sec <= 0:
        return []
    hours = max(1, math.ceil(total_sec / HOUR_SEC))
    last_hour = hours - 1
    buckets: dict[int, list[tuple[float, int, dict]]] = {h: [] for h in range(hours)}
    cursor = 0.0
    index = 0
    for segment in segments:
        start, end = float(segment["start"]), float(segment["end"])
        for event in segment["events"]:
            midpoint = (float(event["start_sec"]) + float(event["end_sec"])) / 2.0
            inside = min(max(midpoint, start), end) - start
            hour = min(int((cursor + inside) // HOUR_SEC), last_hour)
            buckets[hour].append((_event_weight(event), index, dict(event)))
            index += 1
        cursor += end - start

    chapters: list[dict[str, Any]] = []
    for hour in range(hours):
        items = buckets[hour]
        ordered = sorted(items, key=lambda item: item[1])
        best = min(items, key=lambda item: (-item[0], item[1])) if items else None
        chapters.append({
            "hour": hour + 1,
            "start_sec": hour * HOUR_SEC,
            "end_sec": min(total_sec, (hour + 1) * HOUR_SEC),
            "title": _title(best[2]) if best else f"Hora {hour + 1:02d} — sem eventos",
            "title_source": "events-fallback" if best else "none",
            "thumbnail": f"thumbs/{gallery_id}_h{hour + 1}.jpg",
            "events": [item[2] for item in ordered],
        })
    return chapters


def _build_source_narrative(
    segments: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Group events by source-VOD hour and point each group into the montage.

    Source hours are independent for every VOD. ``start_sec`` points to the
    earliest event start on the assembled timeline, not its source timestamp;
    the midpoint is used only to choose the event's source hour.
    """
    groups: dict[tuple[str, str, int], dict[str, Any]] = {}
    cursor = 0.0
    for segment in segments:
        segment_start = float(segment["start"])
        segment_end = float(segment["end"])
        for event in segment["events"]:
            source_start = float(event["start_sec"])
            source_midpoint = (float(event["start_sec"]) + float(event["end_sec"])) / 2.0
            source_hour = max(0, int(source_midpoint // HOUR_SEC))
            montage_sec = cursor + min(max(source_start, segment_start), segment_end) - segment_start
            platform = str(event.get("platform") or "").strip().lower()
            video_id = str(event.get("video_id") or "").strip()
            key = (platform, video_id, source_hour)
            group = groups.get(key)
            if group is None:
                group = {
                    "platform": platform,
                    "video_id": video_id,
                    "source_hour": source_hour,
                    "start_sec": montage_sec,
                    "title": "",
                    "title_source": "events-fallback",
                    "events": [],
                }
                groups[key] = group
            group["start_sec"] = min(float(group["start_sec"]), montage_sec)
            group["events"].append(dict(event))

        cursor += segment_end - segment_start

    # This sort is for the manifest's montage references only. Title context
    # below is scoped to one source VOD and ordered by source hour.
    return sorted(
        groups.values(),
        key=lambda item: (float(item["start_sec"]), item["platform"], item["video_id"], item["source_hour"]),
    )


def _title_source_narrative(narrative: list[dict[str, Any]], *, query: str = "") -> None:
    """Title source-hour groups without carrying context across different VODs."""
    from services.hour_titles import MAX_CHAPTERS, generate_hour_titles

    by_vod: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in narrative:
        by_vod.setdefault((item["platform"], item["video_id"]), []).append(item)

    for groups in by_vod.values():
        ordered = sorted(groups, key=lambda item: item["source_hour"])
        # The LFM helper intentionally bounds work. Keep all remaining groups
        # visible and give them an explicit deterministic fallback title.
        lfm_groups = ordered[:MAX_CHAPTERS]
        if lfm_groups:
            title_rows = [
                {"hour": item["source_hour"] + 1, "events": item["events"], "query": query}
                for item in lfm_groups
            ]
            titles = generate_hour_titles(title_rows, extractive=True)
            if len(titles) != len(lfm_groups):
                raise RuntimeError("hour title generator returned an incomplete narrative")
            for item, title in zip(lfm_groups, titles, strict=True):
                item["title"] = title
                item["title_source"] = "lfm2.5"

        for item in ordered[MAX_CHAPTERS:]:
            best = max(item["events"], key=_event_weight)
            snippets = best.get("snippets")
            snippet = " ".join(str(value).strip() for value in snippets if value) if isinstance(snippets, list) else ""
            item["title"] = (" ".join(snippet.split()) or _title(best))[:MAX_TITLE_CHARS]
            item["title_source"] = "events-fallback-limit"


def _default_resolver(
    event: Mapping[str, Any],
    window: Mapping[str, float],
    output_path: str,
    quality: str,
    max_rate_bps: Optional[float] = None,
) -> str:
    """Fetch one cut through the downloader the app itself uses."""
    from services import ytdlp_download

    platform = _CANONICAL_PLATFORM[str(event.get("platform") or "").lower()]
    url = ytdlp_download.build_url(str(event.get("video_id") or ""), platform)
    return ytdlp_download.download_video_sync(
        url,
        output_path,
        quality=quality,
        crop_start=float(window["start"]),
        crop_end=float(window["end"]),
        max_rate_bps=max_rate_bps,
    )


def _default_runner(cmd: list[str]) -> None:
    from services.ytdlp_ffmpeg import _run_ffmpeg

    _run_ffmpeg(cmd)


def _codec_decision(
    clips: Sequence[str], requested: str, ffmpeg_exe: str,
) -> tuple[str, str]:
    """Pick stream copy only when the real clips' codecs actually match.

    At most three bounded ffprobe calls (first/middle/last); a probe that
    cannot be read is reported in the receipt instead of being treated as a
    successful stream-copy decision.
    """
    from services.ytdlp_ffmpeg import (
        normalize_video_encoder, probe_segment_codec, resolve_concat_encoder,
    )

    indexes = sorted({0, len(clips) // 2, len(clips) - 1}) if clips else []
    probes = [probe_segment_codec(clips[i], ffmpeg_exe) for i in indexes]
    usable = [p for p in probes if p.get("video_codec") and p.get("audio_codec")]
    if not usable:
        mode, note = requested, "unavailable"
    elif len(usable) != len(probes):
        mode, note = requested, "partial"
    elif len({
        (p.get("video_codec"), p.get("audio_codec"), p.get("pix_fmt"))
        for p in usable
    }) > 1:
        mode, note = resolve_concat_encoder(None, {}, requested), "mismatch"
    else:
        mode, note = resolve_concat_encoder(None, usable[0], requested), "ok"
    return (mode if mode == "copy" else normalize_video_encoder(mode)), note

def _connect_cache(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stitch_cache ("
        "key TEXT PRIMARY KEY, path TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0, "
        "created REAL NOT NULL)"
    )
    conn.commit()
    return conn


def _cache_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT path FROM stitch_cache WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    path = Path(str(row[0]))
    if path.is_file():
        return str(path)
    conn.execute("DELETE FROM stitch_cache WHERE key=?", (key,))
    conn.commit()
    return None


def _cache_put(conn: sqlite3.Connection, key: str, path: Path, cache_dir: Path) -> None:
    size = path.stat().st_size if path.is_file() else 0
    conn.execute(
        "INSERT OR REPLACE INTO stitch_cache(key, path, size, created) VALUES (?,?,?,?)",
        (key, str(path), size, time.time()),
    )
    rows = conn.execute(
        "SELECT key, path FROM stitch_cache ORDER BY created ASC, key ASC"
    ).fetchall()
    root = cache_dir.resolve()
    for stale_key, stale_path in rows[: max(0, len(rows) - MAX_CACHE_ROWS)]:
        conn.execute("DELETE FROM stitch_cache WHERE key=?", (stale_key,))
        candidate = Path(str(stale_path))
        if candidate.resolve().is_relative_to(root) and candidate.is_file():
            candidate.unlink(missing_ok=True)
    conn.commit()


def _gallery_id(segments: Sequence[Mapping[str, Any]], quality: str) -> str:
    canonical = [
        [s["platform"], s["video_id"], round(s["start"], 3), round(s["end"], 3)]
        for s in segments
    ]
    raw = json.dumps([canonical, quality], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf8")).hexdigest()[:12]


def stitch_events(
    events: Sequence[Mapping[str, Any]],
    *,
    out_root: str | Path = DEFAULT_GALLERY_ROOT,
    gallery_id: Optional[str] = None,
    quality: str = DEFAULT_QUALITY,
    pad: float = DEFAULT_PAD_SEC,
    resolver: Optional[Resolver] = None,
    runner: Optional[Runner] = None,
    ffmpeg_exe: Optional[str] = None,
    cache_db: Optional[str | Path] = None,
    max_events: int = MAX_EVENTS,
    max_segments: int = MAX_SEGMENTS,
    max_total_sec: float = MAX_TOTAL_SEC,
    max_rate_bps: Optional[float] = None,
    codec: str = "copy",
    only_platform: Optional[str] = None,
    archive_db: Optional[str] = None,
    titles: bool = False,
    query: str = "",
) -> dict[str, Any]:
    """Stitch thread events into one gallery video with hourly chapters.

    ``resolver`` and ``runner`` are injectable only at the two external
    boundaries (media download and ffmpeg); every other operation is real.
    """
    events = list(events)
    # Default path: expand every event to the same live on other platforms.
    # An explicit only_platform still injects twins OF that platform only.
    twin_stats = {"twins_injected": 0, "twins_available": 0}
    db = str(archive_db or os.environ.get("VODRIP_ARCHIVE_DB") or "")
    if db and os.path.isfile(db):
        from services import vod_twins

        expanded = vod_twins.expand_events(
            events, vod_twins.load_videos(db), only_platform=only_platform
        )
        events = expanded["events"][:MAX_EVENTS]
        twin_stats = expanded["stats"]
    segments = segments_from_events(
        events, pad=pad, max_events=max_events,
        max_segments=max_segments, max_total_sec=max_total_sec,
    )
    if not segments:
        raise NoMediaError("no thread events produced a media window")

    gid = gallery_id or _gallery_id(segments, quality)
    root = Path(out_root)
    gallery_dir = root / gid
    cache_dir = root / "_cache"
    thumbs_dir = gallery_dir / "thumbs"
    gallery_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    fetch = resolver or (
        lambda event, window, output, q: _default_resolver(
            event, window, output, q, max_rate_bps=max_rate_bps,
        )
    )
    execute = runner or _default_runner
    ffmpeg = ffmpeg_exe or ""
    if not ffmpeg:
        from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe

        ffmpeg = _resolve_ffmpeg_exe()

    clips: list[str] = []
    cache_hits = 0
    conn = _connect_cache(Path(cache_db) if cache_db else root / "stitch-cache.sqlite3")
    skipped: set[int] = set()
    twin_fallbacks: list[dict] = []

    def _twin_alternates(segment: dict) -> list[dict]:
        """Bounded alternates: one twin per platform, only the requested scope."""
        seen_platforms: set[str] = set()
        alternates: list[dict] = []
        for event in events:
            if event.get("twin_of") != f"{segment['platform']}/{segment['video_id']}":
                continue
            platform = str(event.get("platform") or "")
            if only_platform and platform != only_platform:
                continue
            if platform in seen_platforms:
                continue
            seen_platforms.add(platform)
            alternates.append(event)
        return alternates

    def _adopt_twin(segment: dict, idx: int, cause: str) -> bool:
        """Drop the walled window when a twin exists; it keeps its own segment."""
        alternates = _twin_alternates(segment)
        if not alternates:
            return False
        skipped.add(idx)
        twin_fallbacks.append({
            "failed": f"{segment['platform']}/{segment['video_id']}",
            "window": [float(segment["start"]), float(segment["end"])],
            "adopted": [f"{e.get('platform')}/{e.get('video_id')}" for e in alternates],
            "events": len(list(events)),
            "cause": cause,
        })
        return True

    def _skip_failed(segment: dict, idx: int, cause: str) -> bool:
        """True when this failure can be dropped without aborting the stitch.

        A window is droppable when it adopted a twin, when a twin was already
        adopted for another window, or when the failing window IS a twin. Only
        a lone non-twin wall keeps its original typed error.
        """
        if _adopt_twin(segment, idx, cause):
            return True
        if skipped or str(segment.get("source") or "") == "twin":
            skipped.add(idx)
            twin_fallbacks.append({
                "failed": f"{segment['platform']}/{segment['video_id']}",
                "window": [float(segment["start"]), float(segment["end"])],
                "adopted": [],
                "events": len(list(events)),
                "cause": cause,
            })
            return True
        return False

    try:
        for idx, segment in enumerate(segments):
            if idx in skipped:
                continue
            key = cache_key(segment["video_id"], segment["start"], segment["end"], quality)
            hit = _cache_get(conn, key)
            if hit:
                clips.append(hit)
                cache_hits += 1
                continue
            destination = cache_dir / f"{key}.mp4"
            try:
                produced = fetch(
                    segment["events"][0],
                    {"start": segment["start"], "end": segment["end"]},
                    str(destination),
                    quality,
                )
            except StitchError as exc:
                # Every failure mode consults the twin, not only a bare raise:
                # a typed NoMediaError is exactly the subscriber wall the twin
                # is meant to survive.
                cause = "NoMediaError" if isinstance(exc, NoMediaError) else "MediaFetchError"
                if _skip_failed(segment, idx, cause):
                    continue
                raise
            except Exception as exc:
                # A subscriber-only VOD must not abort the stitch while the
                # same live exists on another platform: skip this window and
                # keep the twin segment already present in the event list.
                if _skip_failed(segment, idx, "MediaFetchError"):
                    continue
                raise MediaFetchError(
                    f"media fetch failed for {segment['platform']}/{segment['video_id']}: {exc}"
                ) from exc
            if not produced or not Path(produced).is_file():
                if _skip_failed(segment, idx, "NoMediaError"):
                    continue
                raise NoMediaError(
                    f"no playable media for {segment['platform']}/{segment['video_id']} "
                    f"[{segment['start']:.1f},{segment['end']:.1f}]",
                    video_id=segment["video_id"],
                )
            clips.append(str(produced))
            _cache_put(conn, key, Path(produced), cache_dir)
    finally:
        conn.close()
    if skipped:
        segments = [s for i, s in enumerate(segments) if i not in skipped]
        if not segments:
            raise NoMediaError("every media window failed and no twin VOD was playable")

    total_sec = sum(float(s["duration"]) for s in segments)
    chapters = build_chapters(segments, total_sec, gid)
    narrative = _build_source_narrative(segments) if titles else []
    if narrative:
        _title_source_narrative(narrative, query=query)

    codec_mode, codec_probe = _codec_decision(clips, codec, ffmpeg)
    concat_txt = cache_dir / f"{gid}-concat.txt"
    concat_txt.write_text(
        "".join(f"file '{Path(p).as_posix()}'\n" for p in clips), encoding="utf8"
    )
    video_path = gallery_dir / "video.mp4"
    cmd: list[str] = [
        ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
        "-i", str(concat_txt),
    ]
    if codec_mode == "copy":
        cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
    else:
        from services.ytdlp_ffmpeg import ffmpeg_h264_encode_args

        encode_args = ffmpeg_h264_encode_args(codec_mode)
        if encode_args:
            cmd += encode_args
        else:
            cmd += ["-c", "copy"]
            codec_mode = "copy"
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(video_path)]
    execute(cmd)

    for chapter in chapters:
        execute([
            ffmpeg, "-y", "-loglevel", "error",
            "-ss", f"{chapter['start_sec']:.3f}",
            "-i", str(video_path),
            "-frames:v", "1", "-q:v", "5",
            str(gallery_dir / chapter["thumbnail"]),
        ])

    receipt = {
        "id": gid,
        "quality": quality,
        "pad_sec": pad,
        "video": str(video_path),
        "chapters_path": str(gallery_dir / "chapters.json"),
        "thumbs": [str(gallery_dir / c["thumbnail"]) for c in chapters],
        "segments": segments,
        "chapters": chapters,
        "narrative": narrative,
        "total_sec": total_sec,
        "codec_mode": codec_mode,
        "twin_fallbacks": twin_fallbacks,
        "stats": {
            "events": len(list(events)),
            "segments": len(segments),
            "cache_hits": cache_hits,
            "chapters": len(chapters),
            "clip_hints": sum(1 for s in segments if s["clip_hint"]),
            "twins_injected": twin_stats.get("twins_injected", 0),
            "twin_substitutions": sum(1 for f in twin_fallbacks if f["adopted"]),
            "skipped_windows": len(skipped),
            "codec_probe": codec_probe,
        },
    }
    (gallery_dir / "chapters.json").write_text(
        json.dumps(
            {
                **{k: receipt[k] for k in ("id", "quality", "pad_sec", "codec_mode", "chapters", "narrative", "stats")},
                "duration_sec": total_sec,
            },
            ensure_ascii=False, indent=2,
        ),
        encoding="utf8",
    )
    return receipt
