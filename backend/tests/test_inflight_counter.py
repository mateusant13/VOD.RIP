"""The API must be able to say how many requests are inside it right now.

MEASURED 2026-11-09 (receipt `runs/TC-20261109-stutter-worker-cap.md` §14a): the warm
gate's `held` cell reported 20-30 s entries for fetches that no server thread was
holding — py-spy found zero threads in `archive_db`/sqlite3 in 18 of 20 dumps, with the
other 2 in the asyncio proactor poll. From the page a browser-queued fetch and a
server-held one are the same picture, so the gate could not name the holder.

Two arms, because the counter can be right while the plumbing is missing:
  * the registry itself counts concurrent enters and never leaks on an exception;
  * a real request through the app carries `X-Vodrip-Inflight` and leaves the counter
    back at zero — a header that is never added, or a counter that only grows, both
    make the gate's diff meaningless.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from services import inflight


def test_two_concurrent_requests_count_twice_and_unwind_cleanly():
    first = inflight.enter("/api/preview/session")
    second = inflight.enter("/api/preview/session")
    try:
        state = inflight.snapshot()
        assert state["total"] >= 2, state
        # fail-fast-ok: dict lookup on a path-shaped key, not an HTTP call
        assert state["by_family"].get("/api/preview") == 2, state
    finally:
        inflight.exit(first)
        inflight.exit(second)
    state = inflight.snapshot()
    # fail-fast-ok: dict lookup on a path-shaped key, not an HTTP call
    assert state["by_family"].get("/api/preview") is None, state


def test_an_unknown_path_is_folded_into_one_family():
    family = inflight.enter("/something/else")
    try:
        assert family == "other", family
        assert inflight.snapshot()["by_family"].get("other") == 1
    finally:
        inflight.exit(family)


def test_a_real_request_carries_the_header_and_leaves_no_entries():
    from app import app

    before = inflight.snapshot()["total"]
    with TestClient(app) as client:
        resp = client.get("/api/health", timeout=10.0)
        assert resp.status_code == 200
        header = resp.headers.get("x-vodrip-inflight")
        assert header is not None, "every response must carry the in-flight count"
        assert int(header) >= 1, (
            f"the count read {header} while this very request was being served: the "
            "counter was not wired around the handler"
        )
    after = inflight.snapshot()
    assert after["total"] <= before, (
        f"the counter leaked: {before} before, {after} after — an unclosed request "
        "makes every later diff wrong"
    )
