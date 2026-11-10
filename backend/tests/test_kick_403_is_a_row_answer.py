"""A Kick 403 that carries a video object is the ROW's answer, not a block.

Measured 2026-11-09 on this box: `GET https://kick.com/api/v1/video/bc9d7a60-...`
answers **403 with a 2 348-byte JSON body** — the video object itself, with
`source: ""`, plus `deleted_at`, `is_pruned` and `is_private` fields — while
`3a4c4809-...` and `50c09a3b-...` answer 200 from the same session, in the same
seconds, with the same headers. (The `api.kick.com` host answers 404 for both,
so the site host is the one that knows the row.)

`_get_json` treated every 403 as a Cloudflare bot block: it armed a 60 s
platform cooldown that escalates to 30 min, and the warm refresher then CLOSED
the platform gate for the rest of the pass (`gate_closed_skipped: 73` in one
measured pass, 73 of 90 Kick rows skipped behind one dead video). A row that no
longer has a source must cost that row and nothing else.

The negative control is in the same file: a real challenge shape
(`cf-mitigated: challenge`, HTML body) MUST still raise `KickGateError` and arm
the gate, or the fix would be "never gate Kick", which is the opposite defect.
"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

VID = "bc9d7a60-f650-4b54-9c58-109da35ea730"
REFERER = f"https://kick.com/video/{VID}"

# The real body, trimmed to the fields that carry the reason.
ROW_403_BODY = json.dumps({
    "id": 131027457,
    "live_stream_id": 135329281,
    "uuid": VID,
    "slug": None,
    "views": 0,
    "deleted_at": "2026-11-01T10:00:00.000000Z",
    "is_pruned": 1,
    "is_private": 0,
    "status": "success",
    "source": "",
    "livestream": {"id": 135329281, "slug": "cellbit", "is_live": False},
})


class _FakeResponse:
    def __init__(self, status_code, body="", headers=None):
        self.status_code = status_code
        self.text = body
        self.content = body.encode("utf-8")
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


class _FakeSession:
    def __init__(self, response):
        self._response = response
        self.calls = 0

    def get(self, url, headers=None, timeout=None):
        self.calls += 1
        return self._response


def _wire(monkeypatch, response):
    from services import kick_api_service, kick_gate

    session = _FakeSession(response)
    monkeypatch.setattr(kick_api_service, "_session", lambda: session)
    monkeypatch.setattr(kick_api_service, "_governor_admit", lambda origin, path: None)
    # A fresh gate per arm: the freeze is module state and leaks between tests.
    kick_gate.clear_kick_gate()
    return session, kick_gate


def test_a_403_that_carries_the_video_object_costs_only_that_row(monkeypatch):
    from services import kick_api_service

    session, kick_gate = _wire(monkeypatch, _FakeResponse(
        403, ROW_403_BODY, {"content-type": "application/json; charset=utf-8"},
    ))

    with pytest.raises(kick_api_service.KickVideoUnavailable) as caught:
        kick_api_service._get_json(f"/api/v1/video/{VID}", REFERER)

    reason = str(caught.value).lower()
    assert "dead" in reason or "deleted" in reason, (
        f"the row's answer must name why it is gone, got: {caught.value}"
    )
    # ONE request: a per-row answer must not spend the retry ladder.
    assert session.calls == 1, session.calls
    # THE POINT: the platform is not frozen by a row that is merely gone.
    assert kick_gate.admit_request("auto") is True, (
        "a per-row 403 armed the platform gate: "
        f"{kick_gate.gate_remaining_sec():.0f}s left"
    )
    assert kick_gate.gate_remaining_sec() == 0.0


def test_a_cloudflare_challenge_still_arms_the_gate(monkeypatch):
    """Negative control: the fix must not turn into "never gate Kick"."""
    from services import kick_api_service

    _session, kick_gate = _wire(monkeypatch, _FakeResponse(
        403,
        "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>",
        {"content-type": "text/html", "cf-mitigated": "challenge"},
    ))

    with pytest.raises(kick_api_service.KickGateError):
        kick_api_service._get_json(f"/api/v1/video/{VID}", REFERER)

    assert kick_gate.admit_request("auto") is False, (
        "a real Cloudflare challenge must still close the gate"
    )
    assert kick_gate.gate_remaining_sec() > 0
