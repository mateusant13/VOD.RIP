"""Gallery API — list stitched VODs, serve one, and poll a stitch job.

The gallery root is ``data_dir() / "gallery"`` (H:/VOD.RIP-data/gallery in
production; the repo's VODRIP_DATA_DIR fixture in tests).  One directory per
entry holds ``video.mp4``, ``chapters.json`` and ``thumbs/*.jpg``; the same
directory also holds ``job.json`` when a directory was created by a stitch
job.  Job state is ALWAYS read from that file on each status poll — no
process-global cache and no reinterpreting a failed stitch as an empty list.

Integration contract for the seat (this router does not import app.py):
  * services.research.thread(q, *, platform=..., date_from=..., date_to=...)
    -> {"events": [...]}; there is no `days`/`platforms` parameter, so the
    requested window/platforms are mapped onto those names and enforced here.
  * services.stitch.stitch_events(events=..., out_root=<gallery root>,
    gallery_id=..., only_platform=..., titles=...) -> {"id": ..., ...},
    writing <gallery root>/<id>/{video.mp4,chapters.json,thumbs/*.jpg}

  Either lane may name a parameter differently; the flexible argument
 filtering below keeps those renames from dropping a value.  A required
parameter that is never supplied fails as CANNOT-MEASURE instead of silently
producing a partial video.
"""
from __future__ import annotations
import asyncio
import hashlib
from contextlib import suppress

import importlib
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from services.disk_hygiene import data_dir

logger = logging.getLogger(__name__)
router = APIRouter(tags=["gallery"])

ALLOWED_PLATFORMS = ("youtube", "twitch", "kick")
GALLERY_LIST_LIMIT = 500
_CHUNK_BYTES = 256 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
# One background stitch at a time: the owner's ceiling, enforced here rather
# than left to whatever the service lane happens to do with threads.
_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gallery-stitch")
_JOB_LOCK = threading.Lock()
# Gallery cuts reuse the existing stitched MP4. One bounded worker prevents
# concurrent local muxes; completed files are download-once and expire if the
# client never fetches them.
_CUT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gallery-cut")
_CUT_SLOT = threading.BoundedSemaphore(1)
_CUT_LOCK = threading.Lock()
_CUT_ACTIVE_DOWNLOADS: set[str] = set()
_CUT_MAX_RANGES = 8
_CUT_MAX_TOTAL_SEC = 1800.0
_CUT_MAX_OUTPUT_BYTES = 1_000_000_000
_CUT_MAX_PENDING = 2
_CUT_MAX_SCAN = 32
_CUT_TTL_SEC = 3600.0

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_ERROR = "error"
CANNOT_MEASURE = "CANNOT-MEASURE"


class StitchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    days: Optional[int] = Field(7, ge=1, le=365)
    platforms: List[str] = Field(default_factory=lambda: list(ALLOWED_PLATFORMS))
    titles: bool = False
    stitch: bool = True


class GalleryCutRange(BaseModel):
    start_sec: float
    end_sec: float


class GalleryCutRequest(BaseModel):
    ranges: List[GalleryCutRange]


class CannotMeasure(RuntimeError):
    """A required service/model is absent: refuse instead of inventing data."""


def gallery_root() -> Path:
    return data_dir() / "gallery"


def _validate_id(entry_id: str) -> str:
    value = (entry_id or "").strip()
    if not _ID_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail="invalid gallery id")
    return value


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_job(job_id: str, record: Dict[str, Any]) -> None:
    directory = gallery_root() / _validate_id(job_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "job.json"
    tmp = directory / "job.json.tmp"
    with _JOB_LOCK:
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)


def _job_record(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOB_LOCK:
        return _read_json(gallery_root() / _validate_id(job_id) / "job.json")


def _patch_job(job_id: str, **changes: Any) -> Dict[str, Any]:
    record = _job_record(job_id) or {"id": job_id}
    record.update(changes)
    record["updated_at"] = _now()
    _write_job(job_id, record)
    return record


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_manifest(path: Path) -> Optional[Dict[str, Any]]:
    manifest = _read_json(path)
    if manifest is None or "total_sec" not in manifest:
        return manifest
    old_duration = manifest.pop("total_sec")
    manifest.setdefault("duration_sec", old_duration)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("could not migrate gallery manifest %s", path, exc_info=True)
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
    return manifest


def _entry_manifest(entry_id: str) -> Dict[str, Any]:
    manifest = _read_manifest(gallery_root() / entry_id / "chapters.json")
    if manifest is None:
        raise HTTPException(status_code=404, detail="gallery entry not found")
    return manifest


@router.get("/api/gallery")
def list_gallery() -> Dict[str, Any]:
    """Summaries of finished entries only; job-only directories stay hidden."""
    root = gallery_root()
    entries: List[Dict[str, Any]] = []
    omitted = 0
    if root.is_dir():
        for directory in sorted(root.iterdir()):
            if not directory.is_dir() or not _ID_RE.fullmatch(directory.name):
                continue
            manifest = _read_manifest(directory / "chapters.json")
            if manifest is None:
                continue
            if len(entries) >= GALLERY_LIST_LIMIT:
                omitted += 1
                continue
            chapters = manifest.get("chapters")
            chapters = chapters if isinstance(chapters, list) else []
            first = chapters[0] if chapters and isinstance(chapters[0], dict) else {}
            entries.append(
                {
                    "id": directory.name,
                    "title": manifest.get("title") or directory.name,
                    "duration_sec": manifest.get("duration_sec", 0),
                    "chapter_count": len(chapters),
                    "thumbnail": manifest.get("thumbnail") or first.get("thumbnail"),
                    "video_url": f"/api/gallery/{directory.name}/video"
                    if (directory / "video.mp4").is_file()
                    else None,
                }
            )
    return {"entries": entries, "omitted": omitted}


@router.get("/api/gallery/{entry_id}")
def get_gallery_entry(entry_id: str) -> Dict[str, Any]:
    entry = _validate_id(entry_id)
    manifest = _entry_manifest(entry)
    chapters = manifest.get("chapters")
    narrative = manifest.get("narrative")
    return {
        **manifest,
        "id": entry,
        "duration_sec": manifest.get("duration_sec", 0),
        "has_video": (gallery_root() / entry / "video.mp4").is_file(),
        "chapters": chapters if isinstance(chapters, list) else [],
        "narrative": narrative if isinstance(narrative, list) else [],
    }


def _range_bounds(header: str, size: int) -> tuple[int, int]:
    match = _RANGE_RE.fullmatch(header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        raise HTTPException(status_code=400, detail="invalid Range header")
    first, last = match.group(1), match.group(2)
    if not first:
        suffix = int(last)
        if suffix <= 0 or size <= 0:
            raise HTTPException(status_code=400, detail="unsatisfiable Range header")
        return max(0, size - suffix), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if size <= 0 or start >= size or start > end:
        raise HTTPException(status_code=400, detail="unsatisfiable Range header")
    return start, min(end, size - 1)


@router.get("/api/gallery/{entry_id}/video")
def gallery_video(entry_id: str, request: Request):
    entry = _validate_id(entry_id)
    video = gallery_root() / entry / "video.mp4"
    if not video.is_file():
        raise HTTPException(status_code=404, detail="gallery video not found")
    size = video.stat().st_size
    header = request.headers.get("range")
    if header:
        start, end = _range_bounds(header, size)
        status = 206
    else:
        start, end, status = 0, max(0, size - 1), 200
    length = max(0, end - start + 1)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-cache",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _chunks():
        with video.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        _chunks(), media_type="video/mp4", status_code=status, headers=headers
    )


def _probe_gallery_video(source: Path) -> tuple[str, float, bool]:
    """One hidden ffprobe reads the actual duration and available A/V streams."""
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe, _resolve_ffprobe_exe
    from services import hidden_spawn

    ffmpeg = _resolve_ffmpeg_exe()
    ffprobe = _resolve_ffprobe_exe(ffmpeg)
    if not ffprobe:
        raise HTTPException(status_code=503, detail="ffprobe is unavailable for gallery cuts")
    try:
        result = hidden_spawn.run(
            [
                ffprobe, "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,codec_name", "-of", "json", str(source),
            ],
            capture_output=True, text=True, timeout=20,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"gallery media probe failed: {exc}") from exc
    if result.returncode != 0:
        raise HTTPException(status_code=409, detail="gallery media streams could not be inspected")
    try:
        payload = json.loads(result.stdout or "{}")
        duration = float(payload["format"]["duration"])
        streams = payload.get("streams") or []
        has_video = any(s.get("codec_type") == "video" for s in streams if isinstance(s, dict))
        has_audio = any(s.get("codec_type") == "audio" for s in streams if isinstance(s, dict))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail="gallery media probe returned invalid metadata") from exc
    if not math.isfinite(duration) or duration <= 0 or not has_video:
        raise HTTPException(status_code=409, detail="gallery media has no measurable video duration")
    return ffmpeg, duration, has_audio


def _cut_store() -> Path:
    directory = gallery_root() / "_cuts"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cleanup_cut_file(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.debug("gallery cut cleanup failed", exc_info=True)
    with _CUT_LOCK:
        _CUT_ACTIVE_DOWNLOADS.discard(path)


def _prune_cut_store(directory: Path) -> int:
    """Prune expired owned artifacts and return the bounded pending count."""
    cutoff = time.time() - _CUT_TTL_SEC
    pending = 0
    with _CUT_LOCK:
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= _CUT_MAX_SCAN:
                        raise HTTPException(
                            status_code=503,
                            detail="gallery cut store exceeds its bounded inventory",
                        )
                    if not entry.is_file():
                        continue
                    path = Path(entry.path)
                    if not path.name.endswith(".mp4"):
                        continue
                    try:
                        stale = entry.stat().st_mtime < cutoff
                    except OSError:
                        stale = False
                    key = str(path)
                    if stale and key not in _CUT_ACTIVE_DOWNLOADS:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pending += 1
                        continue
                    pending += 1
        except FileNotFoundError:
            return 0
    return pending


def _run_gallery_cut(
    ffmpeg: str,
    has_audio: bool,
    source: Path,
    work_path: Path,
    final_path: Path,
    ranges: List[GalleryCutRange],
    cancel_event: threading.Event,
) -> str:
    try:
        from services.ytdlp_ffmpeg import (
            _run_ffmpeg, ffmpeg_h264_encode_args, probe_ts_duration,
        )

        command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-filter_complex_threads", "1"]
        filters: list[str] = []
        video_labels: list[str] = []
        audio_labels: list[str] = []
        for index, interval in enumerate(ranges):
            duration = interval.end_sec - interval.start_sec
            command.extend((
                "-threads", "1", "-ss", f"{interval.start_sec:.6f}",
                "-t", f"{duration:.6f}", "-i", str(source),
            ))
            video_labels.append(f"[v{index}]")
            filters.append(
                f"[{index}:v:0]trim=duration={duration:.6f},setpts=PTS-STARTPTS[v{index}]"
            )
            if has_audio:
                audio_labels.append(f"[a{index}]")
                filters.append(
                    f"[{index}:a:0]atrim=duration={duration:.6f},asetpts=PTS-STARTPTS[a{index}]"
                )
        if has_audio:
            joined = "".join(v + a for v, a in zip(video_labels, audio_labels, strict=True))
            filters.append(f"{joined}concat=n={len(ranges)}:v=1:a=1[vout][aout]")
        else:
            filters.append(f"{''.join(video_labels)}concat=n={len(ranges)}:v=1:a=0[vout]")
        command.extend(("-filter_complex", ";".join(filters), "-map", "[vout]"))
        if has_audio:
            command.extend(("-map", "[aout]"))
        encoder_args = ffmpeg_h264_encode_args("libx264") or []
        command.extend((
            *encoder_args, "-threads", "2", "-fs", str(_CUT_MAX_OUTPUT_BYTES),
            "-f", "mp4", str(work_path),
        ))
        _run_ffmpeg(command, cancel_event=cancel_event)
        if cancel_event.is_set():
            raise RuntimeError("gallery cut cancelled")
        if not work_path.is_file() or work_path.stat().st_size <= 0:
            raise RuntimeError("FFmpeg produced no gallery cut")
        if work_path.stat().st_size >= _CUT_MAX_OUTPUT_BYTES:
            raise RuntimeError("gallery cut exceeded its 1 GB output ceiling")
        actual_duration = probe_ts_duration(str(work_path), ffmpeg)
        expected_duration = sum(r.end_sec - r.start_sec for r in ranges)
        if abs(actual_duration - expected_duration) > max(0.5, 0.1 * len(ranges)):
            raise RuntimeError(
                f"gallery cut duration mismatch: expected {expected_duration:.3f}s, "
                f"got {actual_duration:.3f}s (possibly output size ceiling)"
            )
        os.replace(work_path, final_path)
        return str(final_path)
    except BaseException:
        for path in (work_path, final_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("gallery cut failure cleanup failed", exc_info=True)
        raise


@router.post("/api/gallery/{entry_id}/cut")
async def create_gallery_cut(entry_id: str, req: GalleryCutRequest) -> Dict[str, str]:
    """Cut ordered ranges from this gallery's local montage; never fetch sources."""
    entry = _validate_id(entry_id)
    if not req.ranges or len(req.ranges) > _CUT_MAX_RANGES:
        raise HTTPException(
            status_code=400,
            detail=f"ranges must contain 1..{_CUT_MAX_RANGES} intervals",
        )
    if not _CUT_SLOT.acquire(blocking=False):
        raise HTTPException(
            status_code=503, detail="another gallery cut is running",
            headers={"Retry-After": "5"},
        )

    cancel_event = threading.Event()
    directory: Path | None = None
    work: Path | None = None
    final: Path | None = None
    worker_future = None
    try:
        entry_dir = gallery_root() / entry
        root_resolved = gallery_root().resolve()
        if entry_dir.is_symlink() or entry_dir.resolve().parent != root_resolved:
            raise HTTPException(status_code=404, detail="gallery video not found")
        source = entry_dir / "video.mp4"
        if source.is_symlink() or not source.is_file():
            raise HTTPException(status_code=404, detail="gallery video not found")
        loop = asyncio.get_running_loop()
        worker_future = loop.run_in_executor(_CUT_EXECUTOR, _probe_gallery_video, source)
        try:
            ffmpeg, duration, has_audio = await asyncio.shield(worker_future)
        except asyncio.CancelledError:
            cancel_event.set()
            try:
                await asyncio.shield(worker_future)
            except BaseException:
                pass
            raise
        worker_future = None
        total = 0.0
        for interval in req.ranges:
            start, end = float(interval.start_sec), float(interval.end_sec)
            if not math.isfinite(start) or not math.isfinite(end):
                raise HTTPException(status_code=400, detail="range times must be finite")
            if start < 0 or end <= start or end > duration:
                raise HTTPException(
                    status_code=400,
                    detail=f"ranges must satisfy 0 <= start < end <= {duration:.3f}",
                )
            total += end - start
        if total > _CUT_MAX_TOTAL_SEC:
            raise HTTPException(
                status_code=400,
                detail=f"selected ranges exceed {_CUT_MAX_TOTAL_SEC:.0f} seconds",
            )
        directory = _cut_store()
        pending = _prune_cut_store(directory)
        if pending >= _CUT_MAX_PENDING:
            raise HTTPException(
                status_code=503, detail="gallery cut downloads are at capacity",
                headers={"Retry-After": "5"},
            )

        cut_id = uuid.uuid4().hex
        stem = f"{entry}--{cut_id}"
        work = directory / f"{stem}.work.mp4"
        final = directory / f"{stem}.mp4"
        worker_future = loop.run_in_executor(
            _CUT_EXECUTOR,
            _run_gallery_cut,
            ffmpeg, has_audio, source, work, final, req.ranges, cancel_event,
        )
        try:
            await asyncio.shield(worker_future)
        except asyncio.CancelledError:
            cancel_event.set()
            try:
                await asyncio.shield(worker_future)
            except BaseException:
                pass
            raise
        return {"download_url": f"/api/gallery/{entry}/cut/{cut_id}"}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("gallery cut failed for %s", entry)
        raise HTTPException(status_code=500, detail=f"gallery cut failed: {exc}") from exc
    finally:
        if worker_future is not None and not worker_future.done():
            cancel_event.set()
            try:
                await asyncio.shield(worker_future)
            except BaseException:
                pass
        if cancel_event.is_set() and final is not None:
            _cleanup_cut_file(str(final))
        for path in (work,):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.debug("gallery cut request cleanup failed", exc_info=True)
        _CUT_SLOT.release()


@router.get("/api/gallery/{entry_id}/cut/{cut_id}")
def download_gallery_cut(entry_id: str, cut_id: str, request: Request):
    entry = _validate_id(entry_id)
    if not re.fullmatch(r"[0-9a-f]{32}", cut_id or ""):
        raise HTTPException(status_code=400, detail="invalid cut id")
    if request.headers.get("range"):
        raise HTTPException(status_code=416, detail="gallery cut downloads do not support Range")
    path = gallery_root() / "_cuts" / f"{entry}--{cut_id}.mp4"
    key = str(path)
    with _CUT_LOCK:
        if not path.is_file():
            raise HTTPException(status_code=404, detail="gallery cut not found or expired")
        try:
            expired = time.time() - path.stat().st_mtime >= _CUT_TTL_SEC
        except OSError:
            expired = True
        if expired:
            path.unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="gallery cut not found or expired")
        if key in _CUT_ACTIVE_DOWNLOADS:
            raise HTTPException(status_code=409, detail="gallery cut download is already in progress")
        _CUT_ACTIVE_DOWNLOADS.add(key)
    try:
        return FileResponse(
            path,
            media_type="video/mp4",
            filename=f"{entry}-cut.mp4",
            background=BackgroundTask(_cleanup_cut_file, key),
        )
    except BaseException:
        _cleanup_cut_file(key)
        raise


@router.get("/api/gallery/{job_id}/status")
def gallery_stitch_status(job_id: str) -> Dict[str, Any]:
    record = _job_record(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail="stitch job not found")
    return record


def _resolve(module_name: str, names: tuple[str, ...]):
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise CannotMeasure(f"{module_name} unavailable: {exc}") from exc
    for name in names:
        candidate = getattr(module, name, None)
        if callable(candidate):
            return candidate
    raise CannotMeasure(f"{module_name} has none of {', '.join(names)}")


def _call_supported(function, kwargs: Dict[str, Any]):
    """Pass only parameters the callee declares (or all if it takes **kw)."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return function(**kwargs)
    accepts_extra = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
    if accepts_extra:
        return function(**kwargs)
    supported = {key: value for key, value in kwargs.items() if key in signature.parameters}
    return function(**supported)


def _titles_ready() -> bool:
    from services.hour_titles import probe_local_model

    return probe_local_model().present


def _thread_events(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    thread = _resolve("services.research", ("thread",))
    platforms = [item for item in payload.get("platforms") or [] if item]
    # Default = ALL platforms + every twin VOD. One explicit platform is the
    # only admissible filter; partial lists are rejected at the API boundary.
    only_platform = platforms[0] if len(platforms) == 1 else None
    # research.thread's real signature is
    # (q, *, platform, channel, date_from, date_to, window_sec, max_hops,
    #  use_vector, refresh): it has no `days`/`query`/`platforms` parameter, so
    # a kwargs name it does not declare is dropped by _call_supported and the
    # user's window is silently ignored. Map the request onto those names.
    days = payload.get("days")
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = 0
    date_from: Optional[str] = None
    date_to = None if days is None else datetime.now(timezone.utc).date().isoformat()
    if days_int > 0:
        try:
            from datetime import timedelta

            date_from = (
                datetime.now(timezone.utc).date() - timedelta(days=days_int)
            ).isoformat()
        except (TypeError, ValueError, OSError):
            date_from = ""
    result = _call_supported(thread, {
        "q": payload["query"],
        "platform": only_platform,
        "date_from": date_from,
        "date_to": date_to,
    })
    events = result.get("events") if isinstance(result, dict) else result
    if not isinstance(events, list):
        raise CannotMeasure("research.thread returned no event list")
    if only_platform:
        return [e for e in events if e.get("platform") == only_platform]
    # thread() has no `platforms` list parameter: it returns every platform it
    # found, so the requested set is enforced here or a list is silently widened.
    wanted = set(platforms) or set(ALLOWED_PLATFORMS)
    return [e for e in events if e.get("platform") in wanted]


def _run_stitch_job(job_id: str, payload: Dict[str, Any]) -> None:
    _patch_job(job_id, status=JOB_RUNNING)
    try:
        if payload["stitch"] and payload["titles"] and not _titles_ready():
            raise CannotMeasure("LFM 2.5 mini model unavailable — refusing to invent chapter titles")
        events = _thread_events(payload)
        # research.thread emits plural `sources`; twins/legacy rows carry the
        # singular `source`. Reading only one shape under-reported twins.
        twins_injected = sum(
            1 for e in events
            if e.get("source") == "twin" or "twin" in (e.get("sources") or [])
        )
        kept_events = events[:50]
        events_omitted = len(events) - len(kept_events)
        if not payload["stitch"]:
            _patch_job(
                job_id,
                status=JOB_DONE,
                text_only=True,
                event_count=len(events), twins_injected=twins_injected,
                events=kept_events,
                events_omitted=events_omitted,
                entry_id=None,
                error=None,
            )
            return
        stitch = _resolve("services.stitch", ("stitch", "run", "stitch_events"))
        # services.stitch.stitch_events declares out_root/gallery_id, NOT
        # out_dir/gallery_root: a dropped kwarg here wrote the video to the
        # H:/VOD.RIP-data/gallery default while chapters were polled under
        # VODRIP_DATA_DIR. Pass the names the callee actually declares.
        gallery_id = job_id
        result = _call_supported(
            stitch,
            {
                "events": events,
                "query": payload["query"],
                "days": payload["days"],
                "platforms": list(payload["platforms"]),
                "only_platform": payload.get("only_platform"),
                "titles": payload["titles"],
                "out_root": str(gallery_root()),
                "gallery_id": gallery_id,
                "gallery_root": str(gallery_root()),
                "out_dir": str(gallery_root()),
                "entry_id": gallery_id,
                "id": gallery_id,
            },
        )
        entry_id = job_id
        if isinstance(result, dict):
            entry_id = str(result.get("id") or result.get("entry_id") or job_id)
            _validate_id(entry_id)
        _patch_job(
            job_id,
            status=JOB_DONE,
            entry_id=entry_id,
            event_count=len(events), twins_injected=twins_injected,
            error=None,
        )
    except Exception as exc:  # the job MUST end in a typed state, never hang
        code = CANNOT_MEASURE if isinstance(exc, CannotMeasure) or CANNOT_MEASURE in str(exc).upper() else "STITCH_FAILED"
        if code != CANNOT_MEASURE:
            logger.exception("gallery stitch job %s failed", job_id)
        _patch_job(
            job_id,
            status=JOB_ERROR,
            error={"code": code, "message": str(exc) or type(exc).__name__},
        )


@router.post("/api/gallery/stitch", status_code=202)
def start_stitch(req: StitchRequest) -> Dict[str, Any]:
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=422, detail="query must be non-empty")
    platforms = [item.strip().lower() for item in req.platforms]
    if not platforms or any(item not in ALLOWED_PLATFORMS for item in platforms):
        raise HTTPException(
            status_code=422, detail=f"platforms must be a non-empty subset of {ALLOWED_PLATFORMS}"
        )
    # A 2-of-3 list looks like a filter but silently deletes a platform.
    if 1 < len(set(platforms)) < len(ALLOWED_PLATFORMS):
        raise HTTPException(
            status_code=422,
            detail="platforms must be all three or exactly one; pass one to force a platform",
        )
    payload = {
        "query": query,
        "days": req.days,
        "platforms": list(dict.fromkeys(platforms)),
        "only_platform": platforms[0] if len(set(platforms)) == 1 else None,
        "stitch": req.stitch,
        "titles": req.titles,
    }
    identity = {**payload, "narrative_version": 3} if req.stitch and req.titles else payload
    if req.days is None:
        identity = {**identity, "archive_search_version": 1}
    digest = json.dumps(identity, sort_keys=True, ensure_ascii=False)
    job_id = "job-" + hashlib.sha256(digest.encode("utf-8")).hexdigest()[:16]
    existing = _job_record(job_id)
    if existing is None or existing.get("status") == JOB_ERROR:
        _write_job(
            job_id,
            {
                "id": job_id,
                "status": JOB_QUEUED,
                **payload,
                "created_at": _now(),
                "updated_at": _now(),
                "error": None,
            },
        )
        _JOB_EXECUTOR.submit(_run_stitch_job, job_id, payload)
    record = _job_record(job_id) or payload
    return {
        "id": job_id,
        "status": record.get("status", JOB_QUEUED),
        "status_url": f"/api/gallery/{job_id}/status",
        "platforms": list(record.get("platforms") or payload["platforms"]),
        "only_platform": record.get("only_platform"),
    }
