"""The preview MEDIA path must tell the app a person is watching.

``services/user_activity`` is the gate that makes background work yield, and it
expires after ``QUIET_SEC`` (8 s). Measured gap, 2026-10-21: only the session
create, the status, the snapshot and ``/master.m3u8`` stamped it. A progressive
session has NO master (that route answers 409 for it, by design), so a
progressive preview never stamped the gate at all - and for both kinds the stamp
was a single event at t=0, while the body keeps streaming for minutes. Eight
seconds into every preview the archive scheduler, the warm waves and the
transcript workers resumed behind the bytes the owner was waiting on.

These tests pin the two halves of the fix:

* the media routes stamp on entry (``/stream.mp4``, ``/resource``), and
* ``_watching_stream`` keeps stamping while the body actually moves.

They deliberately drive the real route coroutines and the real wrapper, not a
copy of their logic.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.responses import Response
from starlette.requests import Request

from services import user_activity
from routers import preview as preview_router


@pytest.fixture(autouse=True)
def _clean_gate():
    user_activity.reset_for_tests()
    yield
    user_activity.reset_for_tests()


def _request(headers=None, query: str = "") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": raw,
            "query_string": query.encode(),
        }
    )


# --------------------------------------------------------------------------
# entry stamps
# --------------------------------------------------------------------------


def test_stream_mp4_stamps_before_any_work(monkeypatch):
    """A progressive preview has no master request; this one must stamp."""

    async def _never_called(*args, **kwargs):  # pragma: no cover - guard
        raise AssertionError("the stamp must happen before the proxy is opened")

    monkeypatch.setattr(preview_router, "_preview_master_response", _never_called)

    with pytest.raises(AssertionError):
        asyncio.run(preview_router.preview_stream_mp4("sid", _request()))

    assert user_activity.user_is_active() is True


def test_stream_mp4_reaches_the_progressive_proxy_with_the_range(monkeypatch):
    seen = {}

    async def _master(session_id, range_header, prefer_height, *, force_streaming):
        seen.update(
            session_id=session_id,
            range_header=range_header,
            force_streaming=force_streaming,
        )
        return Response(content=b"", status_code=200)

    monkeypatch.setattr(preview_router, "_preview_master_response", _master)

    resp = asyncio.run(
        preview_router.preview_stream_mp4("sid", _request({"range": "bytes=0-1023"}))
    )

    assert resp.status_code == 200
    assert seen == {
        "session_id": "sid",
        "range_header": "bytes=0-1023",
        "force_streaming": True,
    }
    assert user_activity.user_is_active() is True


def test_hls_resource_stamps_before_resolving_upstream(monkeypatch):
    """Segments are the only requests an HLS preview makes repeatedly."""

    def _boom(session_id, resource_id):
        raise ValueError("no such session")

    monkeypatch.setattr(preview_router, "resolve_upstream", _boom)

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(preview_router.preview_hls_resource("sid", _request(), "seg-0"))

    assert excinfo.value.status_code == 404
    assert user_activity.user_is_active() is True


# --------------------------------------------------------------------------
# per-chunk stamping
# --------------------------------------------------------------------------


def test_a_moving_body_restamps_the_gate(monkeypatch):
    # Every chunk counts as "a second later" for the purposes of the throttle, so
    # the test measures the MECHANISM without sleeping through the real window.
    monkeypatch.setattr(preview_router, "_WATCH_STAMP_SEC", 0.0)

    closed = []

    def _body():
        try:
            yield b"first"
            yield b"second"
        finally:
            closed.append(True)

    body = preview_router._watching_stream(_body())

    assert user_activity.user_is_active() is False, (
        "the wrapper alone must not claim a person is watching - the entry "
        "stamp belongs to the route, and a body nobody has read is not a preview"
    )

    assert next(body) == b"first"
    assert user_activity.user_is_active() is True

    # The whole point: the gate expires after QUIET_SEC while the body is still
    # streaming. Simulate that expiry and prove the next chunk renews it.
    user_activity.reset_for_tests()
    assert user_activity.user_is_active() is False

    assert next(body) == b"second"
    assert user_activity.user_is_active() is True, (
        "bytes still moving IS the owner watching - each chunk must re-stamp "
        "the gate or every background chokepoint resumes mid-playback"
    )


def test_closing_the_wrapper_closes_the_upstream_body():
    closed = []

    def _body():
        try:
            yield b"chunk"
        finally:
            closed.append(True)

    body = preview_router._watching_stream(_body())
    next(body)
    body.close()

    assert closed == [True], (
        "a wrapped body that never reached its finally would leak the upstream "
        "connection for the life of the preview"
    )


def test_the_wrapper_handles_an_async_body(monkeypatch):
    monkeypatch.setattr(preview_router, "_WATCH_STAMP_SEC", 0.0)
    closed = []

    async def _body():
        try:
            yield b"first"
            yield b"second"
        finally:
            closed.append(True)

    async def _drain():
        body = preview_router._watching_stream(_body())
        idle_before_read = user_activity.user_is_active()
        first = await body.__anext__()
        active_after_first = user_activity.user_is_active()
        user_activity.reset_for_tests()
        second = await body.__anext__()
        active_after_second = user_activity.user_is_active()
        await body.aclose()
        return first, second, idle_before_read, active_after_first, active_after_second

    first, second, idle_before, active_first, active_second = asyncio.run(_drain())

    assert (first, second) == (b"first", b"second")
    assert idle_before is False
    assert active_first is True
    assert active_second is True, "an async body must re-stamp on every chunk too"
    assert closed == [True]
