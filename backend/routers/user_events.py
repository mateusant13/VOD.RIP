"""User-event trail routes — what the person did, not what the server received.

See `services/user_events.py` for why this exists (owner order, 2026-11-15:
"log what events happen that the USER did"). Two endpoints:

  POST /api/user-events      -- the client reports one user-caused event
  GET  /api/user-events/recent -- the last N events, with a counted summary

The POST is fire-and-forget on the client and answers immediately: an event
must never be on the click path, or observing the click changes what it costs.
"""

import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from services import user_events as trail

logger = logging.getLogger("VOD.RIP.user_events")

router = APIRouter()


class UserEventIn(BaseModel):
    event: str = Field(default="click", max_length=40)
    action: str = Field(default="", max_length=80)
    target: str = Field(default="", max_length=300)
    surface: str = Field(default="", max_length=80)
    ok: Optional[bool] = None
    ms: Optional[float] = None
    source: str = Field(default="", max_length=16)
    detail: Optional[Dict[str, Any]] = None


@router.post("/api/user-events")
async def post_user_event(request: Request):
    """Record one user-caused event. Always answers 200, even on a torn body.

    The client cannot act on a failure here (it is a trail, not a transaction),
    and an error status would make the app log noise of its own -- so a bad event
    is dropped and counted, never surfaced to the person clicking.
    """
    # THE BODY MAY BE `text/plain`, AND THAT IS THE CONTRACT. The client sends
    # this with `navigator.sendBeacon`, whose only cheap content types are
    # text/plain / form-encoded / Blob -- a `application/json` beacon triggers a
    # CORS preflight, which a page being torn down cannot wait for, so the event
    # recording the navigation would be the one lost by it. Parsed here instead of
    # by FastAPI's body model, so both shapes work and a torn body is dropped
    # rather than answered with a 422 the client cannot act on.
    try:
        raw = await request.body()
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("not an object")
        req = UserEventIn(**{k: v for k, v in payload.items() if k in UserEventIn.model_fields})
    except Exception:  # noqa: BLE001 - a trail never fails the caller
        return {"recorded": False, "reason": "unreadable body"}
    src = trail.source_from_request(
        user_agent=request.headers.get("user-agent", ""), explicit=req.source
    )
    trail.record(
        req.event,
        source=src,
        action=req.action,
        target=req.target,
        surface=req.surface,
        ok=req.ok,
        ms=req.ms,
        detail=req.detail,
    )
    return {"recorded": True, "source": src}


@router.get("/api/user-events/recent")
async def get_user_events(
    limit: int = Query(default=100, ge=1, le=2000),
    source: str = Query(default=""),
    day: str = Query(default=""),
):
    """The last `limit` events, newest first, plus the counted summary.

    `source=owner` is the query that matters: it is the owner's own session, with
    every probe of mine filtered out by the column the probes stamp.
    """
    events: List[dict] = trail.read_events(limit=limit, source=source, day=day)
    return {
        "events": events,
        "summary": trail.summarize(events),
        "dropped": trail.dropped_count(),
    }
