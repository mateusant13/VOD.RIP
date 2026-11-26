"""The batched warm-status probe: one request for a whole channel's rows.

MEASURED 2026-11-26: one client issued 2 628 `GET /api/preview/warm/status`
requests in 32 s (~82 req/s) immediately before the API's event loop produced
zero output for 160.9 s. Every one of those was a connection, a route call and
a disk read on the loop. This route is the shape that removes the per-row poll;
the tests pin (1) it answers the same body the GET does, (2) it never mints a
session, and (3) a repeated/blank URL costs exactly one read.
"""

import asyncio

import pytest

from models.schemas import PreviewBatchWarmStatusRequest


def _status(ready: bool) -> dict:
    return {
        "ready": ready,
        "bytes": 10 if ready else 0,
        "seconds": 6.0 if ready else 0.0,
        "platform": "YouTube",
        "playlist_cached": False,
        "session_available": ready,
    }


def test_the_batch_answers_every_distinct_row_from_the_same_payload_code(monkeypatch):
    import routers.preview as router_mod

    reads: list[tuple[str, int, int]] = []

    async def fake_payload(raw, session, prefer_height):
        # Production's payload is async: its disk reads are offloaded with
        # `run_in_threadpool`, which is the point of this route (the storm ran
        # them on the event loop).
        reads.append((raw, session, prefer_height))
        return _status(raw.endswith("warm"))

    monkeypatch.setattr(router_mod, "_warm_status_payload", fake_payload)
    req = PreviewBatchWarmStatusRequest(
        urls=[
            "https://www.youtube.com/watch?v=warm",
            "https://www.youtube.com/watch?v=warm",
            "",
            "https://www.youtube.com/watch?v=cold",
        ],
        prefer_height=480,
    )
    out = asyncio.run(router_mod.preview_warm_status_batch(req))

    # Deduped and blank-dropped: two reads for four slots, in request order.
    assert [r[0] for r in reads] == [
        "https://www.youtube.com/watch?v=warm",
        "https://www.youtube.com/watch?v=cold",
    ]
    assert [r["url"] for r in out["rows"]] == [r[0] for r in reads]
    assert out["rows"][0]["status"]["ready"] is True
    assert out["rows"][1]["status"]["ready"] is False
    # The probe MINTS NOTHING, exactly like the plain GET: session is 0 on
    # every row, or a batched poll would leak one live session per round.
    assert all(r[1] == 0 for r in reads)
    assert all(r[2] == 480 for r in reads)


def test_the_batch_caps_the_rows_one_request_may_carry(monkeypatch):
    import routers.preview as router_mod

    seen: list[str] = []

    async def fake_payload(raw, session, prefer_height):
        del session, prefer_height
        seen.append(raw)
        return _status(False)

    monkeypatch.setattr(router_mod, "_warm_status_payload", fake_payload)
    req = PreviewBatchWarmStatusRequest(
        urls=[f"https://www.youtube.com/watch?v=v{i}" for i in range(200)],
        prefer_height=0,
    )
    out = asyncio.run(router_mod.preview_warm_status_batch(req))
    assert len(seen) == router_mod._WARM_STATUS_BATCH_MAX
    assert len(out["rows"]) == len(seen)


def test_the_batch_refuses_an_empty_url_list():
    import routers.preview as router_mod
    from fastapi import HTTPException

    req = PreviewBatchWarmStatusRequest(urls=["  ", ""], prefer_height=0)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(router_mod.preview_warm_status_batch(req))
    assert exc.value.status_code == 400
