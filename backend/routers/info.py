"""
Video/clip info routes — identify URLs and fetch metadata.
"""

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException

from deps import INFO_EXECUTOR
from services.youtube_diag import youtube_user_message
from services.kick_api_service import (
    get_clip_info_sync as kick_get_clip_info_sync,
    get_video_info_sync as kick_get_video_info_sync,
)
from services.twitch_gql_service import (
    get_clip_info_sync as twitch_get_clip_info_sync,
    get_video_info_sync as twitch_get_video_info_sync,
)
from services.ytdlp_service import get_video_info, is_clip_url
from utils import explain_oserror

logger = logging.getLogger(__name__)
router = APIRouter(tags=["info"])


def _is_youtube_url(url: str) -> bool:
    low = url.lower()
    return "youtube.com" in low or "youtu.be" in low


def _info_error_detail(url: str, exc: Exception) -> str:
    if _is_youtube_url(url):
        return youtube_user_message(exc, preview=False)
    return str(exc)


def _raise_if_kick_gated(exc: Exception) -> None:
    """A Kick gate freeze is TRANSIENT and NAMED — never "gone" or "broken".

    Measured 2026-11-07: with the gate armed, a real jb_sniper Kick VOD answered
    `GET /api/info/video` 404 "Kick requests frozen for 55s", and the SAME lie
    was reachable through `/api/info/clip` because `info_clip` has its own
    404 handler. Both routes call this before their 404 raise, so the gate's
    remaining time is what the caller is told.
    """
    from services.kick_api_service import KickGateError, KickRateLimitError

    if not isinstance(exc, (KickGateError, KickRateLimitError)):
        return
    from services import kick_gate

    raise HTTPException(
        status_code=503,
        detail=str(exc),
        headers={"Retry-After": str(int(kick_gate.gate_remaining_sec()) or 60)},
    )


@router.get("/api/info/video")
async def info_video(id: str):
    # The owner just pasted a link: background work (channel warm waves, the
    # archive scheduler) must yield, not compete. Measured 2026-10-21: with a
    # warm storm running, this route queued 24 s and then answered 404 while the
    # identical extract took 1.2 s in a quiet process.
    from services.user_activity import mark_user_activity

    mark_user_activity()
    try:
        lowered = id.lower()
        if is_clip_url(id):
            return await info_clip(id)
        loop = asyncio.get_running_loop()
        if "kick.com" in lowered:
            return await loop.run_in_executor(INFO_EXECUTOR, kick_get_video_info_sync, id)
        if "youtube.com" in lowered or "youtu.be" in lowered:
            info = await get_video_info(id)
            return info
        if "twitch.tv" in lowered or re.search(r"^\d+$", id.strip()):
            return await loop.run_in_executor(INFO_EXECUTOR, twitch_get_video_info_sync, id)
        info = await get_video_info(id)
        return info
    except OSError as e:
        raise HTTPException(status_code=400, detail=explain_oserror(e))
    except Exception as e:
        _raise_if_kick_gated(e)
        raise HTTPException(status_code=404, detail=_info_error_detail(id, e))


@router.get("/api/info/clip")
async def info_clip(id: str):
    try:
        loop = asyncio.get_running_loop()
        lowered = id.lower()
        if "kick.com" in lowered and is_clip_url(id):
            return await loop.run_in_executor(INFO_EXECUTOR, kick_get_clip_info_sync, id)
        if is_clip_url(id) or "clips.twitch.tv" in lowered or "/clip/" in lowered:
            return await loop.run_in_executor(INFO_EXECUTOR, twitch_get_clip_info_sync, id)
        info = await get_video_info(id)
        return info
    except Exception as e:
        _raise_if_kick_gated(e)
        raise HTTPException(status_code=404, detail=_info_error_detail(id, e))
