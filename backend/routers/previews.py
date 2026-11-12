"""Instant preview endpoints — status list + local MP4 with HTTP Range.

Contract (shared with the frontend):
- GET /api/previews/status -> {"previews":[{clip_id, channel_id, platform,
  title, vod_url, vod_id, video_id, rank, generated_at, aliases, media_url}]}
  — empty list allowed, never 500. One row per cached clip: the first
  PREVIEW_VODS_PER_PLATFORM videos of every platform a channel is saved on,
  deduped across simulcasts (``aliases`` carries the other platform copies).
- GET /api/previews/<clip_id>/media -> the local MP4; single-range Range
  requests return 206 with the correct byte slice (mirrors the app's local-file
  proxy in preview/session.py — video-element seeking). ``clip_id`` is the file
  stem: ``<channel>__<platform>__<vod>`` for ranked clips, a bare channel id for
  the legacy one-clip-per-channel pair (still served).
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from services import instant_preview

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/previews", tags=["previews"])

_CHUNK_BYTES = 256 * 1024


@router.get("/status")
def previews_status() -> dict:
    return {"previews": instant_preview.list_previews()}


@router.post("/clip")
def preview_clip(req: dict) -> dict:
    """Build (or reuse) the instant clip for the VOD that was just clicked.

    Bounded and single-flighted: the pass covers ranks 0..7 on its own clock,
    so a click on a deeper row, on a channel whose rows changed after the last
    pass, or while the pass stood down for user activity, had no warm clip and
    paid the full remote session (measured 2026-11-09: the `vod` falsifier arm
    waited 3 201 ms on exactly that row). This answers with the same entry shape
    as /status once the clip is on disk, so the overlay plays the exact video.

    ``{"url": "<opened VOD url>"}`` -> ``{"preview": <entry>}``; `preview` is
    null when the URL is not a VOD shape or the slice failed (the caller keeps
    its normal loading state — this endpoint never blocks the session).
    """
    url = str((req or {}).get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url required")
    if not re.match(r"^https?://", url, re.I):
        raise HTTPException(status_code=400, detail="url must be absolute http(s)")
    entry = instant_preview.ensure_clip(url)
    return {"preview": entry}


@router.get("/heavy-cache")
def previews_heavy_cache() -> dict:
    """Orphaned channels whose heavy media is still inside its grace window.

    Policy: a removed channel keeps its preview media for 48h; if that already
    elapsed when the app opened, a 1h countdown runs before deletion, and
    re-adding the channel cancels it. This endpoint is the read-only view of
    that ledger — it never deletes anything.
    """
    from services import heavy_cache

    return {"orphans": heavy_cache.status()}


@router.get("/{clip_id}/media")
def preview_media(clip_id: str, request: Request):
    # path traversal guard — clip_id is URL-decoded by FastAPI;
    # reject any value that could escape the previews dir. Ranked stems carry
    # "__" separators, so letters/digits/_/- are the only legal characters.
    cid = (clip_id or "").strip()
    if not cid or ".." in cid or "/" in cid or "\\" in cid or not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
        raise HTTPException(status_code=400, detail="Invalid clip_id")
    mp4 = instant_preview.previews_dir() / f"{cid}.mp4"
    if not mp4.is_file():
        raise HTTPException(status_code=404, detail="Preview not found")
    size = mp4.stat().st_size
    start = 0
    end = size - 1
    status = 200
    range_header = request.headers.get("range")
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if m:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            else:
                end = size - 1
            # Out-of-bounds ranges clamp to the whole file (app convention).
            if start >= size:
                start = 0
                end = size - 1
            status = 206
    length = max(0, end - start + 1)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-cache",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _generate():
        with open(mp4, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        _generate(), media_type="video/mp4", status_code=status, headers=headers
    )
