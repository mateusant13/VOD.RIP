"""Self-check: YouTube bot-gate 503 response shape — no mocks, real URL.

Run from anywhere: `python backend/tests/test_youtube_preview_botgate_e2e.py`
"""
from __future__ import annotations

# anchor to backend/ so `from app import app` resolves.
import os
import sys
_backend_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _backend_root not in sys.path:
    sys.path.insert(0, _backend_root)

import time

from fastapi.testclient import TestClient
import pytest
from app import app

# titiltei YouTube video from the startup warm list
YT_URL = "https://www.youtube.com/watch?v=1tap3CLaqr8"
EXPECTED_HINT = "YouTube preview is temporarily restricted. Try again in a few minutes."
# The owner's threshold: a preview that is not playable in 3 s is the defect.
READY_BUDGET_SEC = 3.0


@pytest.mark.network
def test_youtube_preview_botgate_message():
    """Post a real YouTube URL; if it 503s (bot-gate), verify the message is
    the new user-facing string, not a generic 503 or a 500 crash."""
    with TestClient(app) as c:
        # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
        resp = c.post("/api/preview/session", json={"url": YT_URL})
        # 200 = no bot-gate (test still passes), 503 = bot-gate that should
        # have the right message; anything else is a regression.
        if resp.status_code == 503:
            detail = resp.json().get("detail", "")
            assert (
                EXPECTED_HINT in detail
            ), f"Expected bot-gate hint in 503 detail, got: {detail}"
            return
        assert resp.status_code == 200, (
            f"Unexpected status {resp.status_code} for YT URL {YT_URL}: "
            f"{resp.text[:256]}"
        )
        # A 200 that carries no playable session is the silent green this
        # arm was hiding: the previous code asserted nothing at all on the
        # 200 branch, so a preview that resolved to a bodiless session (the
        # exact "carregando por muitos segundos" report) passed as
        # "no bot-gate".
        body = resp.json()
        assert body.get("session_id"), f"200 without a session_id: {body}"
        # playlist_ready is warmed ASYNC by the session manager (measured:
        # 97 ms to create, 1 125 ms to ready), so demanding it on the create
        # response would be a false red. The product claim is the 3 s one:
        # a non-bot-gated YouTube preview becomes playable within the window
        # the owner waits. Poll the real endpoint, do not assume.
        deadline = time.monotonic() + READY_BUDGET_SEC
        while not body.get("playlist_ready") and time.monotonic() < deadline:
            time.sleep(0.1)
            polled = c.get(f"/api/preview/session/{body['session_id']}")
            if polled.status_code == 200:
                body = polled.json()
        assert body.get("playlist_ready") is True, (
            "a non-bot-gated YouTube preview must become playable within "
            f"{READY_BUDGET_SEC:.0f}s; got playlist_ready="
            f"{body.get('playlist_ready')!r} after the budget"
        )
        master = body.get("master_url") or ""
        assert master.endswith("/master.m3u8"), f"unexpected master_url {master!r}"
        # The returned master must actually serve a playlist, not a JSON error.
        hls = c.get(master)
        assert hls.status_code in (200, 206), f"master {master} -> {hls.status_code}"
        assert b"#EXTM3U" in hls.content[:64], (
            f"master {master} is not an HLS playlist: {hls.content[:120]!r}"
        )
