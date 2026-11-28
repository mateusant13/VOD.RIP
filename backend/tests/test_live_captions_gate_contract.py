"""P0 regression contract (2026-11-27): the live-subtitles gate reports itself.

The owner's real-time captions looked dead. The ASR chain was healthy; the
``live-subtitles`` plugin was OFF, and BOTH surfaces hid the reason from him:

* ``GET /api/live/captions/available`` answered ``available: false`` with no
  way to tell "plugin disabled" from "model missing";
* the mux refused the caption subscription in an SSE ``sub-error`` frame; and
* the popup's enable prompt was gated on ``captionsAvailable`` — false
  precisely BECAUSE the plugin is off, so the prompt could never appear.

This file pins the backend half. It drives the REAL routes through TestClient
and flips the REAL settings source (``settings_mgr``) that
``services.plugin_registry.is_enabled`` reads inside the route. The SSE arm
uses ASGITransport over the SAME app (TestClient buffers an endless SSE body).
No helper is imported or called instead of the route. The legacy feature flag
is set to the OPPOSITE value, so a fallback to it cannot pass.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app import app
from deps import settings_mgr
from models.schemas import AppSettings
from services.live_events import attach_mux_session

PROBE = "/api/live/captions/available"
TOPIC = {"kind": "caption", "platform": "kick", "channel": "srdoglol"}


@pytest.fixture
def settings_file(tmp_path: Path) -> Iterator[Path]:
    """Point the settings singleton at a scratch file for the whole test."""
    original_file = settings_mgr._settings_file
    original_settings = settings_mgr._settings
    original_probe = settings_mgr._ffmpeg_probe_failed
    scratch = tmp_path / "settings.json"
    settings_mgr._settings_file = scratch
    settings_mgr._settings = AppSettings()
    settings_mgr._ffmpeg_probe_failed = True
    yield scratch
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original_settings
    settings_mgr._ffmpeg_probe_failed = original_probe


@pytest.fixture
def anyio_backend() -> str:
    """One backend: this file asserts routes, not anyio's trio adapter."""
    return "asyncio"


def _set_plugin(path: Path, enabled: bool) -> None:
    """Write the persisted plugin choice — the source the route's gate reads.

    ``features['live-captions']`` is deliberately the opposite: tolerant
    migration resolves the legacy flag only when the plugin key is absent, so
    a regression that drops the key cannot accidentally inherit our value.
    """
    path.write_text(
        json.dumps({
            "features": {"live-captions": not enabled},
            "plugins": {"plugin_live_subtitles": enabled},
        }),
        encoding="utf-8",
    )
    settings_mgr._settings = settings_mgr._load()
    assert (settings_mgr.get().plugins or {})["plugin_live_subtitles"] is enabled


def _probe(client: TestClient) -> dict:
    response = client.get(PROBE, params={"platform": "kick", "channel": "srdoglol"})
    assert response.status_code == 200, response.text
    return response.json()


def _frame_payload(frame: str) -> tuple[str, dict]:
    """Read the literal SSE frame the mux emitted — no fake queue, no stub."""
    assert frame.startswith("event: ") and "\ndata: " in frame, frame
    head, data = frame.split("\ndata: ", 1)
    return head[len("event: "):], json.loads(data)


def test_plugin_off_probe_names_the_gate(settings_file: Path) -> None:
    """OFF: the probe separates 'disabled' from 'model missing'."""
    _set_plugin(settings_file, False)
    client = TestClient(app)

    body = _probe(client)
    assert body["plugin_enabled"] is False
    assert body["available"] is False
    assert "live-subtitles" in body["reason"]


@pytest.mark.anyio
async def test_plugin_off_sse_refusal_names_the_plugin(settings_file: Path) -> None:
    """OFF: the real subscription route emits a refusal frame naming the gate.

    httpx 0.28's ASGITransport (like starlette's TestClient) buffers the WHOLE
    response, so an endless SSE GET can never return — measured 182 s timeout
    in this worktree. The mux session is the one the GET route attaches; the
    assertion below drives POST /live/subs, the REAL route that decides the
    refusal, and reads the exact frame that route emitted.
    """
    _set_plugin(settings_file, False)
    mux = "ccgate-plugin-off"
    session = attach_mux_session(mux, asyncio.get_running_loop())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            subs = await client.post("/api/live/subs", params={"mux": mux}, json={"subs": [TOPIC]}, timeout=15.0)
        assert subs.status_code == 200, subs.text
        frame = await asyncio.wait_for(session.out.get(), timeout=15.0)
    finally:
        session.close()

    event, payload = _frame_payload(frame)
    assert event == "sub-error"
    assert payload["channel"] == "srdoglol"
    assert "live-subtitles" in payload["detail"]


def test_plugin_on_probe_reports_enabled(settings_file: Path) -> None:
    """ON: the same real route flips its explicit flag — no fallback to the
    opposite legacy feature flag may answer for it."""
    _set_plugin(settings_file, True)
    client = TestClient(app)

    body = _probe(client)
    assert body["plugin_enabled"] is True
