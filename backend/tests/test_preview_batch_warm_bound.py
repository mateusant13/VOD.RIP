"""A batch-warm request cannot buy unbounded asyncio tasks.

The route's semaphore bounds CONCURRENCY, not WIP: one request used to create
one task per URL string, holding every URL/coroutine frame until the last warm
finished. The schema now refuses an oversized body and the route slices to the
declared task bound, naming the overflow in `skipped` instead of dropping it.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest
from pydantic import ValidationError

BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from models.schemas import PreviewBatchWarmRequest  # noqa: E402
from routers import preview as preview_router  # noqa: E402

URLS = [f"https://www.youtube.com/watch?v=abcdefghij{k:02d}" for k in range(80)]


def test_oversized_batch_is_refused_by_the_schema() -> None:
    with pytest.raises(ValidationError):
        PreviewBatchWarmRequest(urls=URLS)


def test_task_count_is_bounded_and_overflow_is_named(monkeypatch) -> None:
    from services import preview_service, yt_gate

    monkeypatch.setattr(yt_gate, "youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        preview_service, "kickoff_youtube_batch_warm", lambda url, **kw: "ok"
    )
    created: list = []
    real_create = asyncio.create_task

    def counting(coro):
        created.append(coro)
        return real_create(coro)

    monkeypatch.setattr(preview_router.asyncio, "create_task", counting)
    try:
        # Deliberately below the schema ceiling: this arm owns the ROUTE bound,
        # not the body-size refusal tested above.
        req = PreviewBatchWarmRequest(urls=URLS[: preview_router._TWITCH_WARM_MAX_TASKS + 5])
        resp = asyncio.run(preview_router.preview_warm_batch(req))
    finally:
        asyncio.run(asyncio.sleep(0))
    assert len(created) == preview_router._TWITCH_WARM_MAX_TASKS, (
        f"created {len(created)} tasks; the semaphore is not a WIP bound"
    )
    assert resp["warmed"] == preview_router._TWITCH_WARM_MAX_TASKS, resp
    assert len(resp["skipped"]) == 5, resp
