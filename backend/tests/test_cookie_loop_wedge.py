"""A synchronous cookie write must not wedge the ASGI event loop.

Measured by the seat on 2026-11-27 with ``py-spy dump`` of the live app:
MainThread sat in ``cookie_store.upsert_cookies`` (cookie_store.py:458) called
from the async ``session_cookies_ingest`` (cookie_bridge.py:1256) while raw TCP
connects still returned in 0 ms and 54 clients sat in CLOSE_WAIT on :7897.

Three arms:
  * the POST keeps the loop free while a leaf sleeps, and still returns counts;
  * no cookie_store call is made directly from an async route in the file;
  * the loop-lag watchdog terminates a continuous stall past its ceiling, and
    does nothing when that ceiling is disabled.

Run from the worktree root:
    node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest backend/tests/test_cookie_loop_wedge.py -q
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import concurrent.futures
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient, TimeoutException

BACKEND = Path(__file__).resolve().parents[1]
ROUTER = BACKEND / "routers" / "cookie_bridge.py"

# Longer than the health budget below, shorter than a pytest timeout.
_WRITE_S = 2.0
_HEALTH_BUDGET_S = 0.5
_HEALTH_WAIT_S = 1.5


async def _probe_series(client):
    """20 health probes at 250 ms intervals; return (latencies, statuses)."""
    latencies: list[float] = []
    statuses: list[int] = []
    for _ in range(20):
        started = time.monotonic()
        try:
            response = await client.get("/api/health", timeout=_HEALTH_WAIT_S)
            statuses.append(response.status_code)
        except TimeoutException:
            statuses.append(0)
        latencies.append(time.monotonic() - started)
        await asyncio.sleep(max(0.0, 0.25 - (time.monotonic() - started)))
    return latencies, statuses


def _ingest_payload(value: str = "v", expires: int = 1900000000) -> dict:
    return {"token": "tok-1", "cookies": [{
        "name": "auth_token", "value": value, "domain": "kick.com",
        "path": "/", "secure": True, "httpOnly": True,
        "expirationDate": expires,
    }]}


@pytest.fixture
def isolated_cookie_state(monkeypatch, tmp_path):
    """A throwaway settings file and cookie DB: never the owner's state."""
    from deps import settings_mgr
    from models.schemas import AppSettings
    from services import cookie_store

    original_file = settings_mgr._settings_file
    original_settings = settings_mgr._settings
    settings_mgr._settings_file = tmp_path / "settings.json"
    settings_mgr._settings = AppSettings()
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(tmp_path / "cookies.db"))
    cookie_store._conn = None
    cookie_store._schema_ready = False
    cookie_store._payload_cache.clear()
    yield
    cookie_store.close_connections()
    cookie_store._payload_cache.clear()
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original_settings


async def test_cookie_write_keeps_health_answering(isolated_cookie_state, monkeypatch):
    """A slow cookie write runs off-loop; the POST still returns real counts."""
    from app import app
    from services import cookie_store

    # RED control: VODRIP_LOOP_WEDGE_INLINE=1 restores the old behaviour by
    # making the offload helper call the leaf inline, on the loop. Same arm,
    # same assertions — only the offload is removed.
    if os.environ.get("VODRIP_LOOP_WEDGE_INLINE") == "1":
        from routers import cookie_bridge as cb

        async def inline(fn, *args):
            return fn(*args)

        monkeypatch.setattr(cb, "run_in_threadpool", inline)

    # Materialize the DB before patching the leaf, so the patched call is the
    # only thing sleeping (no schema/migration work inside the timed window).
    conn = cookie_store.get_conn()
    loop = asyncio.get_running_loop()
    health_state: dict = {}
    health_scheduled = threading.Event()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        warmup = await client.get("/api/health", timeout=10.0)
        assert warmup.status_code == 200

        def slow_get_conn():
            # Queue health from OUTSIDE the loop at the instant the write
            # leaf is entered. On a wedged loop the blocked coroutine cannot
            # schedule its own competitor, so an in-loop timer would never
            # start until the wedge ended (and would falsely pass).
            def schedule_health():
                health_state["future"] = asyncio.run_coroutine_threadsafe(
                    client.get("/api/health", timeout=_HEALTH_WAIT_S), loop
                )
                health_state["at"] = time.monotonic()
                health_scheduled.set()

            threading.Thread(target=schedule_health, daemon=True).start()
            time.sleep(_WRITE_S)
            return conn

        monkeypatch.setattr(cookie_store, "get_conn", slow_get_conn)
        post_task = asyncio.create_task(client.post(
            "/api/session/cookies",
            json={"token": "tok-1", "cookies": [{
                "name": "auth_token", "value": "v", "domain": "kick.com",
                "path": "/", "secure": True, "httpOnly": True,
            }]},
            timeout=10.0,
        ))
        probe_task = asyncio.create_task(_probe_series(client))
        try:
            await asyncio.to_thread(health_scheduled.wait, 3.0)
            assert health_scheduled.is_set(), "POST never reached the cookie write leaf"
            scheduled_at = health_state["at"]
            remaining = _HEALTH_WAIT_S - (time.monotonic() - scheduled_at)
            try:
                health = await asyncio.to_thread(
                    health_state["future"].result, max(0.0, remaining)
                )
            except concurrent.futures.TimeoutError:
                pytest.fail(
                    "GET /api/health timed out while a cookie write was in flight "
                    "— the synchronous cookie_store call is still on the event loop"
                )
            elapsed = time.monotonic() - scheduled_at
            assert health.status_code == 200
            assert elapsed < _HEALTH_BUDGET_S, (
                f"health took {elapsed:.3f}s while the cookie write slept "
                f"{_WRITE_S:.1f}s (budget {_HEALTH_BUDGET_S:.3f}s)"
            )
            post = await asyncio.wait_for(post_task, timeout=10.0)
            latencies, statuses = await asyncio.wait_for(probe_task, timeout=8.0)
            assert len(latencies) == 20 and statuses == [200] * 20, (
                f"health probe series failed: n={len(latencies)} statuses={statuses}"
            )
            ordered = sorted(latencies)
            p95 = ordered[18]  # smallest n where a percentile is meaningful
            print(
                f"health probes: n={len(latencies)} timeouts=0 "
                f"p50={ordered[10]:.3f}s p95={p95:.3f}s max={ordered[-1]:.3f}s"
            )
            assert p95 < _HEALTH_BUDGET_S, (
                f"health probe p95 {p95:.3f}s >= {_HEALTH_BUDGET_S:.3f}s: {latencies}"
            )
            assert ordered[-1] < 2.0, f"a health probe was grossly wedged: {latencies}"
        finally:
            if not probe_task.done():
                probe_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await probe_task
            if not post_task.done():
                post_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await post_task

        assert post.status_code == 200, post.text
        assert post.json() == {"ok": True, "accepted": 1, "dropped": 0}


@pytest.fixture
def counted_writes(isolated_cookie_state, monkeypatch):
    """Count transactions by counting leaf connection acquisitions."""
    from services import cookie_store

    real_get_conn = cookie_store.get_conn
    calls: list[int] = []

    def counting_get_conn():
        calls.append(1)
        return real_get_conn()

    monkeypatch.setattr(cookie_store, "get_conn", counting_get_conn)
    return calls


async def test_identical_payload_writes_once(counted_writes):
    """A byte-identical heartbeat must not open a second transaction."""
    from app import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        payload = _ingest_payload()
        first = await client.post("/api/session/cookies", json=payload, timeout=10.0)
        assert first.status_code == 200
        assert first.json() == {"ok": True, "accepted": 1, "dropped": 0}
        assert len(counted_writes) == 1

        second = await client.post("/api/session/cookies", json=payload, timeout=10.0)
        assert second.json() == first.json()
        assert len(counted_writes) == 1, "identical payload opened a second transaction"


async def test_changed_payload_and_expiry_refresh_write_again(counted_writes):
    """A changed value or expirationDate is a genuine change and is stored."""
    from app import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        first = await client.post(
            "/api/session/cookies", json=_ingest_payload(), timeout=10.0
        )
        assert len(counted_writes) == 1

        changed_value = await client.post(
            "/api/session/cookies", json=_ingest_payload(value="v2"), timeout=10.0
        )
        assert changed_value.json() == {"ok": True, "accepted": 1, "dropped": 0}
        assert len(counted_writes) == 2, "changed value did not write"

        expiry_refresh = await client.post(
            "/api/session/cookies", json=_ingest_payload(value="v2", expires=1900000001),
            timeout=10.0,
        )
        assert expiry_refresh.json()["accepted"] == 1
        assert len(counted_writes) == 3, "expiry refresh did not write"
        assert first.status_code == 200


def test_no_async_route_calls_cookie_store_inline():
    """Every cookie_store call in an async route must be offloaded."""
    tree = ast.parse(ROUTER.read_text(encoding="utf-8"))
    bad: list[tuple[int, str]] = []
    stack: list[str] = []
    sync_depth = 0

    class Visit(ast.NodeVisitor):
        def visit_AsyncFunctionDef(self, node):
            nonlocal sync_depth
            stack.append(node.name)
            saved = sync_depth
            sync_depth = 0
            self.generic_visit(node)
            sync_depth = saved
            stack.pop()

        def visit_FunctionDef(self, node):
            nonlocal sync_depth
            if not stack:
                return self.generic_visit(node)
            sync_depth += 1
            self.generic_visit(node)
            sync_depth -= 1

        def visit_Lambda(self, node):
            nonlocal sync_depth
            if stack:
                sync_depth += 1
                self.generic_visit(node)
                sync_depth -= 1
            else:
                self.generic_visit(node)

        def visit_Call(self, node):
            if stack and sync_depth == 0 and isinstance(node.func, ast.Attribute):
                base = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                if f"{base}.{node.func.attr}".startswith("cookie_store."):
                    bad.append((node.lineno, stack[-1]))
            self.generic_visit(node)

    Visit().visit(tree)
    assert not bad, f"async routes call cookie_store directly on the loop: {bad}"


_CHILD = r"""
import logging
import os
import sys
import time

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(message)s")
from services import loop_beat

loop_beat.beat()
loop_beat.install_lag_watchdog()
print("child-ready", flush=True)
time.sleep(float(os.environ.get("VODRIP_CHILD_SLEEP_S", "2")))
print("child-survived", flush=True)
"""


def _watchdog_child(env_overrides: dict[str, str]) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(BACKEND),
        "VODRIP_NO_DAEMONS": "1",
        "VODRIP_COOKIE_SELFCHECK": "0",
        "VODRIP_ARCHIVE_SELFCHECK": "0",
    })
    env.update(env_overrides)
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        cwd=str(BACKEND), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_stall_past_ceiling_exits_with_the_loop_stack():
    """A continuous 2 s stall with a 1 s ceiling ends as code 3, once."""
    proc = _watchdog_child({
        "VODRIP_LOOP_STALL_EXIT_S": "1",
        "VODRIP_CHILD_SLEEP_S": "2",
    })
    try:
        out, _ = proc.communicate(timeout=8)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
    assert proc.returncode == 3, f"watchdog did not kill the wedged loop: rc={proc.returncode}\n{out}"
    assert "EVENT LOOP STALL EXIT" in out, out
    assert "1.0s ceiling" in out, out
    sleep_line = next(
        i for i, line in enumerate(_CHILD.splitlines(), 1)
        if "time.sleep(float(" in line
    )
    assert "loop thread stack" in out, out
    assert f'File "<string>", line {sleep_line}, in <module>' in out, out
    assert out.count("EVENT LOOP STALL EXIT") == 1, out


def test_stall_does_not_kill_when_ceiling_disabled():
    """Control: with the exit arm off, the same child must not be killed."""
    proc = _watchdog_child({
        "VODRIP_LOOP_STALL_EXIT_S": "0",
        "VODRIP_CHILD_SLEEP_S": "6",
    })
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        assert proc.poll() is None, (
            "exit-disabled child was killed before 5 s — the exit is not "
            "gated by the ceiling"
        )
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)
