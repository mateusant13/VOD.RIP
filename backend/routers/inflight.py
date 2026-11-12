"""/api/preview/inflight - the server's own answer to "who is holding this fetch".

MEASURED 2026-11-09 (receipt `runs/TC-20261109-stutter-worker-cap.md` §14a): the warm
gate's `held` cell read 20-30 s for entries that no server thread held - py-spy found
zero threads in `archive_db`/sqlite3 in 18 of 20 dumps while the page still showed the
fetch pending. A browser-queued fetch and a server-held one are indistinguishable from
the page, so the gate needs the server's count to name the real holder.
"""

from fastapi import APIRouter

from services import inflight

router = APIRouter()


@router.get("/api/preview/inflight")
async def preview_inflight():
    """`{total, by_family}` for the requests inside the API right now.

    Pure in-memory counter: no DB, no clock, no network. Every other response also
    carries the same number as `X-Vodrip-Inflight`, so a single slow fetch can be
    attributed without a second call.
    """
    return inflight.snapshot()
