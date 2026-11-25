"""REAL-NETWORK proof that a Twitch clip is playable as a preview.

Why this exists as a live test instead of a mocked one: the defect it guards
was a REFUSAL, and a refusal is invisible to a mock. Measured 2026-11-09 on
this box, before the fix: `POST /api/preview/session` with a real clip URL
answered 400 "Twitch clips are not supported for preview" in 5 ms. The clip
resolve itself had worked the whole time (`resolve_stream_info` -> signed GQL
-> a single progressive MP4), so the router was the only thing in the way.

What it asserts is the CONSUMER-VISIBLE shape, not a status code:

* `kind == "progressive"` and the playback URL ends in `/stream.mp4` - the
  clip is a short MP4, not a window-HLS manifest carved out of the parent VOD;
* `stream.mp4` answers **206** with a `Content-Range` whose total is the
  clip's real byte length, and the first bytes carry an `ftyp` box - i.e. the
  browser receives a playable MP4 and can seek it natively;
* the served bytes are the CLIP, not the 30-minute parent VOD (a total of
  ~13 MB versus ~600 MB), which is what the rejected VOD-crop design would
  have silently served from its first second.

Run it with:  VODRIP_E2E_REAL=1 pytest backend/tests/test_preview_twitch_clip_e2e_real.py
"""
from __future__ import annotations

import os
import time

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(
    not os.environ.get("VODRIP_E2E_REAL"),
    reason="real network: set VODRIP_E2E_REAL=1",
)

CLIP_URL = "https://clips.twitch.tv/ColorfulBlindingEmuPicoMause-2ZWixeGOPIGpLrTL"
RESOLVE_TIMEOUT_SEC = 20.0


def _live_clip_url() -> str:
    """A clip that exists RIGHT NOW, discovered through the product's own lister.

    MEASURED 2026-11-25: the pinned slug above went not-found upstream, so this
    test failed on a healthy resolver (`test_a_twitch_clip_previews_as_a_progressive_mp4`
    asserted `kind == "progressive"`, got `hls`, while two clips listed minutes
    earlier answered 4 progressive variants each). A pinned clip is a fixture
    that rots on Twitch's schedule, so pick a fresh one and keep the constant
    only as a last resort.
    """
    try:
        from services.twitch_gql_service import list_channel_clips_sync

        for clip in list_channel_clips_sync("xqc", limit=5) or []:
            url = clip.get("url")
            if url:
                return str(url)
    except Exception:  # noqa: BLE001 - discovery is best effort, the pin is the floor
        pass
    return CLIP_URL


@pytest.fixture(scope="module")
def client():
    from app import app

    with TestClient(app) as c:
        yield c


def _resolved(client: TestClient, session_id: str) -> dict:
    deadline = time.monotonic() + RESOLVE_TIMEOUT_SEC
    while time.monotonic() < deadline:
        body = client.get(f"/api/preview/session/{session_id}", timeout=60).json()
        if not body.get("resolving"):
            return body
        time.sleep(0.25)
    pytest.fail(f"session {session_id} never finished resolving")


def test_a_twitch_clip_previews_as_a_progressive_mp4(client):
    created = client.post("/api/preview/session", json={"url": _live_clip_url()}, timeout=90)
    assert created.status_code == 200, created.text[:300]

    session = _resolved(client, created.json()["session_id"])
    assert session["kind"] == "progressive", session
    assert session["playback_url"].endswith("/stream.mp4"), session

    sid = session["session_id"]
    head = client.get(
        f"/api/preview/hls/{sid}/stream.mp4",
        headers={"Range": "bytes=0-65535"},
        timeout=120,
    )
    assert head.status_code == 206, (head.status_code, head.text[:200])
    assert head.headers["content-type"].startswith("video/mp4"), head.headers
    content_range = head.headers["content-range"]  # bytes 0-65535/<total>
    total = int(content_range.rsplit("/", 1)[1])
    # A clip is a few MB; the parent VOD is hundreds. This is the assertion
    # that distinguishes "the clip" from "the start of the stream it came from".
    assert 1_000_000 < total < 60_000_000, content_range
    assert b"ftyp" in head.content[:64], head.content[:64]
