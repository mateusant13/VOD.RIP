"""The remaining synchronous archive/settings reads must not run on the loop.

`23c600f9` took the cookie store off the event loop; the same defect was still
live one module over, named by that lane as out of its slice:

  * ``routers/archive.py`` -- ``_fold_tokens``, ``rank_moments``,
    ``resolve_moment_targets``, ``transcript_coverage`` called inline in the
    async ``archive_search``;
  * ``routers/ai.py`` -- ``archive_db.search`` inline in the async ``ai_ask``;
  * ``routers/cookie_bridge.py`` -- ``settings_mgr.save`` inline in the enable,
    disable and ingest (pairing) paths, and the blocking browser cookie
    extraction inline in ``import-browser``.

Two arms per module:
  * AST -- no async function calls one of those leaves, or a sync helper that
    reaches one, directly; both must be ``run_in_threadpool`` /
    ``asyncio.to_thread`` arguments.
  * behavioural -- the route answers while that leaf sleeps, and health stays
    fast. The RED control sleeps inside the leaf on the loop.

    node scripts/heavy-lock.mjs --timeout 900 -- \
        py -3 -m pytest backend/tests/test_off_loop_siblings.py -q
"""
from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient, TimeoutException

BACKEND = Path(__file__).resolve().parents[1]

# Leaves that touch SQLite, the settings file, or a browser profile.
BLOCKING_LEAVES = {
    "archive_db.search",
    "archive_db.rank_moments",
    "archive_db.resolve_moment_targets",
    "archive_db.transcript_coverage",
    "archive_db._fold_tokens",
    "settings_mgr.save",
}

_HEALTH_BUDGET_S = 0.5
_HEALTH_WAIT_S = 1.5
_SLEEP_S = 2.0


def _blocking_helpers(tree: ast.Module) -> set[str]:
    """Module-level sync helpers whose bodies reach a blocking leaf.

    Calling one inline from a coroutine is the same I/O one frame down.
    """
    helpers = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def leaves(node: ast.AST) -> set[str]:
        found: set[str] = set()
        for call in ast.walk(node):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                base = call.func.value.id if isinstance(call.func.value, ast.Name) else ""
                leaf = f"{base}.{call.func.attr}"
                if leaf in BLOCKING_LEAVES:
                    found.add(leaf)
        return found

    reached = {name: leaves(node) for name, node in helpers.items()}
    called = {
        name: {
            call.func.id for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        }
        for name, node in helpers.items()
    }
    for _ in range(len(helpers) + 1):
        changed = False
        for name in helpers:
            for callee in called[name]:
                if reached.get(callee) and not reached[callee] <= reached[name]:
                    reached[name] |= reached[callee]
                    changed = True
        if not changed:
            break
    return {name for name, found in reached.items() if found}


def _blocking_calls_in_async_routes(path: Path) -> list[tuple[int, str, str]]:
    """(lineno, route, leaf) for every blocking leaf called on the loop.

    A leaf passed to ``run_in_threadpool`` / ``asyncio.to_thread`` is an
    *argument*, never a direct call, so it cannot be flagged; only a real call
    from a coroutine body (not from a nested ``def`` helper) counts. A
    module-level sync helper that reaches a leaf counts as well.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    helpers = _blocking_helpers(tree)
    bad: list[tuple[int, str, str]] = []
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
            if stack and sync_depth == 0:
                if isinstance(node.func, ast.Attribute):
                    base = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                    leaf = f"{base}.{node.func.attr}"
                    if leaf in BLOCKING_LEAVES:
                        bad.append((node.lineno, stack[-1], leaf))
                elif isinstance(node.func, ast.Name) and node.func.id in helpers:
                    bad.append((node.lineno, stack[-1], f"helper:{node.func.id}"))
            self.generic_visit(node)

    Visit().visit(tree)
    return bad


@pytest.mark.parametrize(
    "module",
    ["routers/archive.py", "routers/ai.py", "routers/cookie_bridge.py"],
)
def test_no_async_route_calls_a_blocking_leaf_inline(module: str):
    bad = _blocking_calls_in_async_routes(BACKEND / module)
    assert not bad, (
        f"{module}: async routes call {sorted({b[2] for b in bad})} directly on the "
        f"event loop: {bad}"
    )


def test_ast_predicate_flags_on_loop_call(tmp_path):
    """Negative control: the predicate flags the direct call, not the to_thread one."""
    snippet = tmp_path / "on_loop.py"
    snippet.write_text(
        "import asyncio\n"
        "import archive_db\n"
        "\n"
        "async def off_loop():\n"
        "    return await asyncio.to_thread(archive_db.search, 'q')\n"
        "\n"
        "async def on_loop():\n"
        "    return archive_db.search('q')\n",
        encoding="utf-8",
    )
    bad = _blocking_calls_in_async_routes(snippet)
    assert bad == [(8, "on_loop", "archive_db.search")], bad


async def _health_while(client, started: asyncio.Event, budget: float):
    """One health probe issued the instant `started` is set."""
    await started.wait()
    t0 = time.monotonic()
    try:
        response = await client.get("/api/health", timeout=_HEALTH_WAIT_S)
    except TimeoutException:
        pytest.fail(
            "GET /api/health timed out while a blocking leaf was in flight -- "
            "the synchronous call is still on the event loop"
        )
    elapsed = time.monotonic() - t0
    assert response.status_code == 200
    assert elapsed < budget, f"health took {elapsed:.3f}s (budget {budget:.3f}s)"
    return elapsed


@pytest.fixture
def scratch_settings(monkeypatch, tmp_path):
    from deps import settings_mgr
    from models.schemas import AppSettings

    original_file = settings_mgr._settings_file
    original = settings_mgr._settings
    settings_mgr._settings_file = tmp_path / "settings.json"
    settings_mgr._settings = AppSettings()
    yield settings_mgr
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original


async def test_cookie_bridge_toggle_save_keeps_health_fast(scratch_settings, monkeypatch):
    """`settings_mgr.save` is file IO: the enable route must not park the loop."""
    from app import app

    real_save = scratch_settings.save
    started = asyncio.Event()

    def slow_save(settings):
        if not started.is_set():
            started.set()
        time.sleep(_SLEEP_S)
        return real_save(settings)

    monkeypatch.setattr(scratch_settings, "save", slow_save)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        assert (await client.get("/api/health", timeout=10.0)).status_code == 200
        post = asyncio.create_task(
            client.post("/api/session/cookies/enable", timeout=15.0)
        )
        probe = asyncio.create_task(_health_while(client, started, _HEALTH_BUDGET_S))
        assert (await asyncio.wait_for(post, timeout=15.0)).json() == {"enabled": True}
        await asyncio.wait_for(probe, timeout=5.0)


async def test_browser_cookie_import_keeps_health_fast(scratch_settings, monkeypatch):
    """Reading a Chromium profile is blocking twice over; off-loop."""
    from app import app
    from routers import cookie_bridge

    started = asyncio.Event()

    def slow_extract(profile_dir):
        started.set()
        time.sleep(_SLEEP_S)
        return {}, "slow", "fake"

    monkeypatch.setattr(cookie_bridge, "_extract_browser_cookies", slow_extract)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        assert (await client.get("/api/health", timeout=10.0)).status_code == 200
        post = asyncio.create_task(
            client.post("/api/session/cookies/import-browser", json={}, timeout=15.0)
        )
        probe = asyncio.create_task(_health_while(client, started, _HEALTH_BUDGET_S))
        response = await asyncio.wait_for(post, timeout=15.0)
        # No cookies found is a legitimate 200 answer, not an error.
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is False
        await asyncio.wait_for(probe, timeout=5.0)
