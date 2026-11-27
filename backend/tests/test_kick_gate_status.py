"""A Kick gate freeze must read as transient and named, never as "gone".

Measured 2026-11-07: a real jb_sniper Kick VOD
(https://kick.com/jb_sniper/videos/31a4b9df-0250-47e4-ba8c-c5e76d176c5a) pasted
into the URL card while the Kick gate was armed answered
`POST /api/preview/session` 500 "Preview failed — try again." and
`GET /api/info/video` 404 "Kick requests frozen for 55s". A 404 says the VOD
does not exist, a 500 says the server broke; both lie about a window the gate
knows the exact length of. The card then reported a bare `NO MEDIA`.

This binds the two routes to the gate's own remaining time, and fails if either
one regresses to a 4xx/5xx that is not 503+Retry-After.
"""
from __future__ import annotations

import os
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import kick_gate  # noqa: E402

KICK_VOD = "https://kick.com/jb_sniper/videos/31a4b9df-0250-47e4-ba8c-c5e76d176c5a"


@pytest.fixture()
def armed_gate():
    kick_gate.clear_kick_gate()
    # origin="user": these routes ARE the click, and the gate is origin-aware —
    # a freeze a background pass armed deliberately still lets the click
    # probe once (tests/test_kick_gate_origin.py). The state under test here is
    # "the click itself was refused", so the freeze must be user-armed.
    kick_gate.note_kick_gate_event("cloudflare 403", kind="403", surface="test", origin="user")
    assert kick_gate.kick_gate_active(origin="user"), "the gate did not arm — the test would pass vacuously"
    yield kick_gate.gate_remaining_sec()
    kick_gate.clear_kick_gate()


def _client() -> TestClient:
    from app import app

    return TestClient(app)


def test_info_route_answers_503_with_retry_after(armed_gate):
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    r = _client().get("/api/info/video", params={"id": KICK_VOD})
    assert r.status_code == 503, f"{r.status_code}: {r.text[:200]}"
    assert "Retry-After" in r.headers, "a transient refusal must say when to come back"
    assert 0 < int(r.headers["Retry-After"]) <= 120
    body = r.json()["detail"].lower()
    assert "kick" in body, body
    assert "exist" not in body and "not found" not in body, "must not claim the VOD is gone"


def test_preview_session_answers_503_with_retry_after(armed_gate):
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    r = _client().post("/api/preview/session", json={"url": KICK_VOD, "platform": "Kick"})
    assert r.status_code == 503, f"{r.status_code}: {r.text[:200]}"
    assert "Retry-After" in r.headers
    assert 0 < int(r.headers["Retry-After"]) <= 120
    detail = r.json()["detail"]
    assert "frozen" in detail.lower() or "cooldown" in detail.lower(), detail
    assert "preview failed" not in detail.lower(), "generic wording hides a named state"


def test_clip_route_answers_503_too(armed_gate):
    """`info_clip` has its own 404 handler — the gate must be mapped there as well.

    Without this, `/api/info/clip` still answered 404 "Kick requests frozen" for
    the exact reason this change exists.
    """
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    r = _client().get("/api/info/clip", params={"id": "https://kick.com/jb_sniper/clips/clip_ABC123"})
    assert r.status_code == 503, f"{r.status_code}: {r.text[:200]}"
    assert "Retry-After" in r.headers
    assert "not found" not in r.json()["detail"].lower()


def test_gate_lifted_does_not_leak_the_503():
    """Negative control: with the gate clear, a Kick refusal is not dressed as transient.

    The branch keys on the exception TYPE, so an ordinary Kick error must travel
    the ordinary path — otherwise every Kick failure would be called transient.
    """
    kick_gate.clear_kick_gate()
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    r = _client().post("/api/preview/session", json={"url": "https://kick.com/nope", "platform": "Kick"})
    assert r.status_code != 503, f"a plain Kick error leaked the gate wording: {r.text[:200]}"
    assert "frozen" not in r.text.lower() and "cooldown" not in r.text.lower(), r.text[:200]
    assert r.status_code in (400, 404, 500), r.status_code
