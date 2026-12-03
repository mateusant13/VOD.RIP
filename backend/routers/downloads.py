"""
Download routes — start, cancel, pause, resume, SSE streaming.
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from models.schemas import DownloadRequest

from deps import download_mgr, settings_mgr, INFO_EXECUTOR
from services.live_capture import download_live_stream
from services.size_estimate import estimate_bytes_for_selection
from services.url_validation import is_sensible_vod_url
from services.ytdlp_service import detect_platform
from utils import (
    build_clip_output_path,
    build_output_path,
    download_func_for_entry,
    download_dir,
    download_kind_dir,
    classify_download_kind,
    fetch_queue_meta,
    remove_download_history,
    require_hls_crop,
    safe_makedirs,
)

logger = logging.getLogger(__name__)


def _with_mirror_payload(state):
    """Attach the download worker's mirror proof to the queue/UI payload.

    The worker returns a path (a `str` subclass that carries the fields), but
    the download manager only keeps that path. The sidecar is the durable copy;
    reading it here keeps the API additive and needs no manager change.
    """
    output = str(getattr(state, "output_file", "") or "")
    if not output:
        return state
    try:
        payload = json.loads(
            Path(output + ".mirror.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return state
    if isinstance(payload, dict) and payload.get("mirrored_from"):
        state.extra = {**(state.extra or {}), **payload}
    return state

router = APIRouter(tags=["downloads"])


def _log_download_api_ok(download_id: str, platform: str, url: str, *, kind: str) -> None:
    logger.info(
        "download API 200 started id=%s platform=%s kind=%s url=%s",
        download_id[:12],
        platform,
        kind,
        url[:100],
    )

_QUEUE_META_TIMEOUT_SEC = 2.5


async def _resolve_queue_meta(req: DownloadRequest, platform: str) -> dict:
    """Use client-provided metadata when available; else short best-effort fetch."""
    if req.title or req.thumbnail or req.channel or req.duration:
        return {
            "title": req.title,
            "channel": req.channel,
            "thumbnail": req.thumbnail,
            "duration": req.duration,
            "duration_string": None,
        }
    try:
        return await asyncio.wait_for(
            fetch_queue_meta(req.url, platform),
            timeout=_QUEUE_META_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        logger.debug("Queue meta fetch timed out for %s", req.url[:80])
        return {}



def _sidecar_kwargs(req: DownloadRequest, opts) -> dict:
    include_t = req.include_transcript
    if include_t is None:
        include_t = bool(getattr(opts, "download_transcript_sidecar", True))
    return {
        "include_transcript": bool(include_t),
        "include_chat": bool(req.include_chat),
        "chat_start_sec": req.chat_start_sec,
        "chat_end_sec": req.chat_end_sec,
        # 'srt' (default, editor-importable subtitles) | 'srt+txt' | 'txt'
        "transcript_formats": getattr(opts, "download_transcript_sidecar_format", "srt"),
    }



# validate URL is a supported Kick/Twitch URL before starting download
# This prevents "not-a-url" entries from polluting the queue/history
def _estimate_raw_bytes(
    meta: dict,
    quality: str | None,
    audio_only: bool,
) -> int | None:
    """Full-length byte estimate for the requested quality / audio-only mode."""
    sizes = meta.get("size_by_quality") or {}
    full_dur = meta.get("duration") or 0.0
    if not sizes or full_dur <= 0:
        return meta.get("estimated_bytes")
    q = (quality or "source").strip().lower()
    if audio_only and "audio" in sizes:
        q = "audio"
    return estimate_bytes_for_selection(
        duration_sec=full_dur,
        quality=q,
        size_by_quality=sizes,
        full_duration_sec=full_dur,
    )


def _validate_download_url(url: str) -> str:
    """Validate URL is a supported Kick/Twitch URL. Returns platform."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            raise HTTPException(status_code=400, detail="URL must be http or https")
        host = parsed.netloc.lower()
        if host in ("kick.com", "www.kick.com") or host.endswith(".kick.com"):
            if not is_sensible_vod_url(url):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Kick URL — use /videos/{id} (numeric >= 100,000 or UUID) or /clips/",
                )
            return "Kick"
        if host in ("twitch.tv", "www.twitch.tv", "clips.twitch.tv") or host.endswith(".twitch.tv"):
            if not is_sensible_vod_url(url):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Twitch URL — VOD id must be numeric >= 1,000,000 or a clip URL",
                )
            return "Twitch"
        path = parsed.path.strip("/")
        if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", path):
            return "Kick"
        if re.match(r"^\d+$", path):
            if not is_sensible_vod_url(url):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Twitch URL — VOD id must be numeric >= 1,000,000",
                )
            return "Twitch"
        if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com") or host == "youtu.be":
            if not is_sensible_vod_url(url):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid YouTube URL — use watch, shorts, or youtu.be links",
                )
            return "YouTube"
    except HTTPException:
        raise
    except Exception:
        logger.debug("downloads: swallowed in a best-effort path", exc_info=True)
    raise HTTPException(status_code=400, detail="Unsupported URL — only Kick, Twitch, and YouTube URLs are accepted")


@router.post("/api/download/video")
async def download_video(req: DownloadRequest):
    opts = settings_mgr.get()
    platform = _validate_download_url(req.url)
    require_hls_crop(req, platform)
    meta = await _resolve_queue_meta(req, platform)
    output = build_output_path(req, opts, meta)
    safe_makedirs(Path(output).parent)
    download_func = None
    if platform == "Kick":
        from services.kick_api_service import download_vod_sync as kick_download_vod
        download_func = kick_download_vod
        # NO SILENT TRIM. download_video and download_clip used to shorten the
    # requested crop to fit a 1 GB cap, so a 30-minute 1080p window silently
    # became a shorter one. What the user asked for is what downloads;
    # estimated_bytes is only the progress bar's denominator.
    est = _estimate_raw_bytes(meta, req.quality or opts.quality, req.audio_only)
    download_id = download_mgr.start_download(
        url=req.url,
        output_file=output,
        quality=req.quality or opts.quality,
        crop_start=req.crop_start,
        crop_end=req.crop_end,
        download_func=download_func,
        download_type="audio" if req.audio_only else "video",
        audio_only=req.audio_only,
        audio_codec=req.audio_codec,
        settings_mgr=settings_mgr,
        title=meta.get("title"),
        channel=meta.get("channel"),
        thumbnail=meta.get("thumbnail"),
        duration=meta.get("duration"),
        duration_string=meta.get("duration_string"),
        estimated_bytes=est,
        **_sidecar_kwargs(req, opts),
    )
    _log_download_api_ok(download_id, platform, req.url, kind="video")
    return {"download_id": download_id, "status": "started"}


@router.post("/api/download/clip")
async def download_clip(req: DownloadRequest):
    opts = settings_mgr.get()
    platform = _validate_download_url(req.url)
    meta = await _resolve_queue_meta(req, platform)
    output = build_clip_output_path(req, opts, meta)
    safe_makedirs(Path(output).parent)
    crop_start = req.crop_start
    crop_end = req.crop_end
    if crop_start is not None and crop_end is not None and crop_end <= crop_start:
        raise HTTPException(status_code=400, detail="crop_end must be after crop_start")
        est = _estimate_raw_bytes(meta, req.quality or opts.quality, req.audio_only)
    # Kick clips are HLS streams — route through kick_download_vod
    # (same proven path as Kick VODs) instead of yt-dlp.
    download_func = None
    if platform == "Kick":
        from services.kick_api_service import download_vod_sync as kick_download_vod
        download_func = kick_download_vod
    download_id = download_mgr.start_download(
        url=req.url,
        output_file=output,
        quality=req.quality or opts.quality,
        crop_start=crop_start,
        crop_end=crop_end,
        download_func=download_func,
        download_type="audio" if req.audio_only else "clip",
        audio_only=req.audio_only,
        audio_codec=req.audio_codec,
        settings_mgr=settings_mgr,
        title=meta.get("title"),
        channel=meta.get("channel"),
        thumbnail=meta.get("thumbnail"),
        duration=meta.get("duration"),
        duration_string=meta.get("duration_string"),
        estimated_bytes=est,
        **_sidecar_kwargs(req, opts),
    )
    _log_download_api_ok(download_id, platform, req.url, kind="clip")
    return {"download_id": download_id, "status": "started"}


class LiveDownloadRequest(BaseModel):
    url: str
    platform: str
    title: str
    channel: str = ""
    headers: dict = {}


def _build_live_output_path(channel: str, title: str, platform: str) -> str:
    """Build output filename for a live recording.

    reuses UserSettings output dir. Upgrade to a dedicated output dir
    for DVR recordings when the settings schema supports it.
    """
    settings = settings_mgr.get()
    out_dir = download_kind_dir(settings, "live")
    safe_ch = re.sub(r"[^\w.-]", "_", (channel or "live").strip())
    safe_title = re.sub(r"[^\w.-]", "_", (title or "stream").strip())
    out_dir.mkdir(parents=True, exist_ok=True)
    candidate = out_dir / f"{safe_ch}_{safe_title}_{platform}.mp4"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{safe_ch}_{safe_title}_{platform}_{counter}.mp4"
        counter += 1
    return str(candidate)


@router.post("/api/download/live")
async def download_live(req: LiveDownloadRequest):
    """Start recording a live HLS stream to disk.

    The returned download_id is a regular download job that can be cancelled
    or monitored via the existing /api/download/{id} endpoints.
    """
    output = _build_live_output_path(req.channel, req.title, req.platform)
    safe_makedirs(Path(output).parent)

    def _live_download_func(
        url,
        output_path,
        cancel_event,
        progress_hook=None,
        register_abort=None,
        register_temp_dir=None,
        pause_event=None,
        **kwargs,
    ):
        return download_live_stream(
            url=url,
            output_path=output_path,
            headers=req.headers,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
            register_abort=register_abort,
            register_temp_dir=register_temp_dir,
            pause_event=pause_event,
            **kwargs,
        )

    download_id = download_mgr.start_download(
        url=req.url,
        output_file=output,
        download_type="live",
        download_func=_live_download_func,
        settings_mgr=settings_mgr,
        title=req.title,
        channel=req.channel,
        platform=req.platform,
    )
    logger.info(
        "live download API 200 started id=%s platform=%s url=%s",
        download_id[:12],
        req.platform,
        req.url[:100],
    )
    return {"download_id": download_id, "status": "started", "platform": req.platform}


@router.get("/api/downloads")
async def list_downloads():
    return [_with_mirror_payload(s) for s in download_mgr.get_active_and_history()]


@router.post("/api/download/{download_id}/resume")
async def resume_download(download_id: str):
    opts = settings_mgr.get()
    entry = download_mgr.get_resumable_entry(download_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Download not found or not resumable")
    new_id = download_mgr.resume(
        download_id,
        download_func=download_func_for_entry(entry),
        settings_mgr=settings_mgr,
    )
    if not new_id:
        raise HTTPException(status_code=404, detail="Download not found or not resumable")
    return {"download_id": new_id, "resumed": True}


@router.get("/api/download/{download_id}")
async def get_download(download_id: str):
    state = download_mgr.get(download_id)
    if not state:
        raise HTTPException(status_code=404, detail="Download not found")
    return _with_mirror_payload(state)


@router.post("/api/download/{download_id}/cancel")
async def cancel_download(download_id: str):
    # `download_mgr.cancel` force-stops the worker with a ~2.5s synchronous
    # loop (set cancel event, run abort hooks, kill ffmpeg, poll deadline). Run
    # it off the event loop so the process loop + other connections are not
    # blocked for that window; the request still takes ~2.5s to answer because
    # the thread is awaited, but nothing else in the loop stalls.
    success = await asyncio.to_thread(download_mgr.cancel, download_id)
    return {"cancelled": success}


@router.post("/api/download/{download_id}/pause")
async def pause_download(download_id: str):
    success = download_mgr.pause(download_id)
    if not success:
        raise HTTPException(status_code=404, detail="Download not found or not pausable")
    return {"paused": True}


@router.post("/api/download/{download_id}/remove")
async def remove_download_history(download_id: str):
    """Remove a finished download from history."""
    from utils import remove_download_history as remove_dl_history
    return remove_dl_history(download_id, download_mgr)


class JoinSegment(BaseModel):
    url: str
    start_sec: float
    end_sec: float
    title: str = ""
    platform: str | None = None
    video_id: str | None = None
    channel: str | None = None
    source_title: str | None = None


class JoinDownloadRequest(BaseModel):
    segments: list[JoinSegment]
    title: str = ""
    quality: str | None = None


def _context_join_manifest(req: JoinDownloadRequest) -> dict[str, Any]:
    """Persist source identity and planned offsets for a joined edit.

    Output offsets are a plan based on requested source durations. They are not
    a claim about measured encoded-part durations, which can differ at keyframe
    boundaries.
    """
    segments: list[dict[str, Any]] = []
    planned_cursor = 0.0
    for seg in req.segments:
        duration = seg.end_sec - seg.start_sec
        segments.append(
            {
                "platform": seg.platform or detect_platform(seg.url),
                "video_id": seg.video_id,
                "channel": seg.channel,
                "source_title": seg.source_title or seg.title,
                "url": seg.url,
                "start_sec": seg.start_sec,
                "end_sec": seg.end_sec,
                "planned_output_start_sec": round(planned_cursor, 3),
                "planned_output_end_sec": round(planned_cursor + duration, 3),
            }
        )
        planned_cursor += duration
    return {
        "schema_version": 2,
        "kind": "vodrip.context_join",
        "title": req.title or "Context join",
        "timeline_kind": "planned_source_duration_sum",
        "planned_duration_sec": round(planned_cursor, 3),
        "segments": segments,
    }


@router.post("/api/download/join")
async def download_join(req: JoinDownloadRequest):
    """Queue ONE joined file built from several VOD windows.

    The context search's plan (``POST /api/archive/context-join``) is the
    caller; this route only validates and queues. Each segment is downloaded
    through the normal VOD path and the parts are concatenated by
    ``join_download_sync`` — the user gets one file, not a folder of cuts.
    """
    if not req.segments:
        raise HTTPException(status_code=400, detail="segments is required")
    if len(req.segments) > 64:
        raise HTTPException(status_code=400, detail="too many segments (max 64)")
    total = 0.0
    for seg in req.segments:
        if not is_sensible_vod_url(seg.url):
            raise HTTPException(status_code=400, detail=f"unsupported segment URL: {seg.url[:80]}")
        if not (seg.end_sec > seg.start_sec >= 0):
            raise HTTPException(status_code=400, detail="every segment needs end_sec > start_sec >= 0")
        total += seg.end_sec - seg.start_sec
    if total > 7200:
        raise HTTPException(status_code=400, detail="joined cut is longer than 2 hours")

    opts = settings_mgr.get()
    out_dir = download_kind_dir(opts, "clip")
    safe_makedirs(out_dir)
    base = re.sub(r"[^\w.-]", "_", (req.title or "contexto").strip())[:80] or "contexto"
    output = out_dir / f"{base}_join.mp4"
    counter = 1
    while output.exists():
        output = out_dir / f"{base}_join_{counter}.mp4"
        counter += 1

    first = req.segments[0]
    platform = detect_platform(first.url)
    plan_path = output.with_suffix(".segments.json")
    plan_path.write_text(
        json.dumps(
            _context_join_manifest(req),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    from services.ytdlp_download import join_download_sync

    download_id = download_mgr.start_download(
        url=str(plan_path),
        output_file=str(output),
        quality=req.quality or opts.quality,
        download_type="join",
        download_func=join_download_sync,
        settings_mgr=settings_mgr,
        title=req.title or "Context join",
        platform=platform,
        duration=total,
    )
    logger.info(
        "download API 200 join id=%s segments=%d total=%.1fs output=%s",
        download_id[:12], len(req.segments), total, output,
    )
    return {
        "download_id": download_id,
        "status": "started",
        "segments": len(req.segments),
        "total_sec": round(total, 2),
        "output_file": str(output),
    }


@router.delete("/api/download/{download_id}")
async def delete_download_history(download_id: str):
    """Remove a finished download from history."""
    from utils import remove_download_history as remove_dl_history
    return remove_dl_history(download_id, download_mgr)


@router.get("/api/download/{download_id}/stream")
async def download_stream(download_id: str, request: Request):
    queue: asyncio.Queue = asyncio.Queue()
    download_mgr.register_sse(download_id, queue)

    async def stream():
        while True:
            if await request.is_disconnected():
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("type") in ("complete", "error"):
                    break
            except asyncio.TimeoutError:
                yield f": keepalive\n\n"

    async def stream_wrapper():
        try:
            async for chunk in stream():
                yield chunk
        finally:
            download_mgr.unregister_sse(download_id, queue)

    return StreamingResponse(
        stream_wrapper(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
