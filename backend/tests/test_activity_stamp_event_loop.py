"""The request path must survive a wedged executor.

Measured 2026-11-05 on this box: the API on :7897 accepted a TCP connect in 2 ms
and then answered NOTHING for 60 s - /api/health, /api/registry,
/static/index.html and / all hung - at 0.0 % CPU. `py-spy dump` put the event
loop inside `_ActivityRateLimitASGI.__call__` -> `ThreadPoolExecutor.submit` ->
`with self._shutdown_lock, _global_shutdown_lock`, and `_global_shutdown_lock`
is process-global in `concurrent.futures.thread`.

The gate below is the defect class, not the incident: with every executor's
`submit` wedged, one HTTP request through the real middleware must still finish.
The stamp is fire-and-forget, so nothing on the request path may wait on a
futures lock.

Run from `backend/`:
    python -m pytest tests/test_activity_stamp_event_loop.py -q
"""
import asyncio
import concurrent.futures
import threading
import time

import pytest


def _scope():
    return {
        "type": "http",
        "method": "GET",
        "path": "/api/health",
        "client": ("127.0.0.1", 50000),
        "headers": [],
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message):
    return None


def test_a_wedged_executor_cannot_silence_the_request_path(monkeypatch):
    app_module = pytest.importorskip("app")
    if not hasattr(app_module, "_ActivityRateLimitASGI"):
        pytest.skip("app module has no _ActivityRateLimitASGI (import needs the full app)")

    release = threading.Event()
    real_submit = concurrent.futures.ThreadPoolExecutor.submit
    wedged_calls = []

    def wedged_submit(self, fn, /, *args, **kwargs):
        # Exactly the shape the incident showed: the request path waiting on the
        # futures lock while the loop could be answering the user.
        wedged_calls.append(threading.current_thread().name)
        release.wait(30)
        return real_submit(self, fn, *args, **kwargs)

    # Claim the next stamp slot so the middleware takes the stamp branch.
    app_module._activity_last_stamp = 0.0
    monkeypatch.setattr(concurrent.futures.ThreadPoolExecutor, "submit", wedged_submit)

    reached_downstream = []

    async def downstream(scope, receive, send):
        reached_downstream.append(scope["path"])

    middleware = app_module._ActivityRateLimitASGI(downstream)

    done = threading.Event()
    failure = []

    def run_request():
        try:
            asyncio.run(middleware(_scope(), _receive, _send))
        except BaseException as exc:  # surfaced below, never swallowed
            failure.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=run_request, name="request-under-wedge", daemon=True)
    started = time.monotonic()
    worker.start()
    try:
        finished = done.wait(2.0)
    finally:
        release.set()
        worker.join(5)
    elapsed = time.monotonic() - started

    assert not failure, f"the request raised: {failure!r}"
    assert finished, (
        f"the request path blocked for {elapsed:.2f}s because an executor's submit "
        f"was wedged (threads waiting: {wedged_calls}) - a fire-and-forget stamp "
        "must not share a lock with concurrent.futures"
    )
    assert reached_downstream == ["/api/health"], "the middleware must still pass the request down"


def test_the_gate_turns_red_when_submit_comes_back_to_the_request_path(monkeypatch):
    """The control: re-inject the defect in its smallest form and watch the gate fail.

    This is the mutation the gate above must catch - `submit` called from the
    middleware while the futures lock is held. If this control ever passes, the
    first test has stopped measuring anything.
    """
    app_module = pytest.importorskip("app")

    release = threading.Event()
    real_submit = concurrent.futures.ThreadPoolExecutor.submit

    def wedged_submit(self, fn, /, *args, **kwargs):
        release.wait(30)
        return real_submit(self, fn, *args, **kwargs)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="red-control")
    app_module._activity_last_stamp = 0.0
    monkeypatch.setattr(app_module, "_request_activity_stamp", lambda: pool.submit(lambda: None))
    monkeypatch.setattr(concurrent.futures.ThreadPoolExecutor, "submit", wedged_submit)

    async def downstream(scope, receive, send):
        return None

    middleware = app_module._ActivityRateLimitASGI(downstream)
    done = threading.Event()

    def run_request():
        try:
            asyncio.run(middleware(_scope(), _receive, _send))
        finally:
            done.set()

    worker = threading.Thread(target=run_request, name="red-control-request", daemon=True)
    worker.start()
    try:
        finished = done.wait(1.5)
    finally:
        release.set()
        worker.join(5)
        pool.shutdown(wait=False, cancel_futures=True)

    assert not finished, (
        "the gate did not catch `submit` on the request path: the middleware "
        "returned while the executor was wedged"
    )
