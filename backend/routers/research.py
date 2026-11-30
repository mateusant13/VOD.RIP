"""HTTP surface for unified transcript+chat research and raw verification.

Thin wrappers only: ranking lives in services/research.py, indexing in
services/chat_embed.py. The API never re-implements either path, so a CLI
answer and an HTTP answer cannot drift apart.
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from services import chat_embed, research

router = APIRouter(prefix="/api/research", tags=["research"])
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_date(name: str, value: Optional[str]) -> None:
    if value and not _DATE.match(value):
        raise HTTPException(status_code=400, detail=f"{name} must be YYYY-MM-DD")


@router.get("/search")
async def search(
    q: str = Query(..., min_length=1),
    only_platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(20, ge=1, le=200),
    mode: str = Query("hybrid", pattern="^(hybrid|chat_only)$"),
):
    _check_date("date_from", date_from)
    _check_date("date_to", date_to)
    return await asyncio.to_thread(
        research.research, q, platform=only_platform, channel=channel,
        date_from=date_from, date_to=date_to, limit=limit, mode=mode,
    )


@router.get("/raw")
async def raw(
    q: str = Query(..., min_length=1),
    only_platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(200, ge=1, le=500),
):
    _check_date("date_from", date_from)
    _check_date("date_to", date_to)
    return await asyncio.to_thread(
        research.raw_hits, q, platform=only_platform, channel=channel,
        date_from=date_from, date_to=date_to, limit=limit,
    )


@router.get("/eval")
async def evaluate(
    q: str = Query(..., min_length=1),
    only_platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(20, ge=1, le=200),
):
    _check_date("date_from", date_from)
    _check_date("date_to", date_to)
    return await asyncio.to_thread(
        research.evaluate, q, platform=only_platform, channel=channel,
        date_from=date_from, date_to=date_to, limit=limit,
    )


@router.get("/thread")
async def thread(
    q: str = Query(..., min_length=1),
    only_platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    window_sec: float = Query(1800.0, ge=60.0, le=7200.0),
    max_hops: int = Query(12, ge=1, le=40),
    use_vector: bool = True,
    refresh: bool = False,
):
    _check_date("date_from", date_from)
    _check_date("date_to", date_to)
    return await asyncio.to_thread(
        research.thread, q, platform=only_platform, channel=channel,
        date_from=date_from, date_to=date_to, window_sec=window_sec,
        max_hops=max_hops, use_vector=use_vector, refresh=refresh,
    )


class IndexRequest(BaseModel):
    channel: Optional[str] = None
    platform: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    budget_s: float = 30.0
    max_buckets: int = 2000


@router.post("/index")
async def index(body: IndexRequest):
    _check_date("date_from", body.date_from)
    _check_date("date_to", body.date_to)
    return await asyncio.to_thread(
        chat_embed.backfill,
        research.archive_path(), chat_embed.default_index_path(),
        channel=body.channel, platform=body.platform,
        date_from=body.date_from, date_to=body.date_to,
        budget_s=max(1.0, min(body.budget_s, 120.0)),
        max_buckets=max(1, min(body.max_buckets, 10000)),
    )
