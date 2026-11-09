"""A background-armed Kick freeze must never swallow the click waiting on it.

MEASURED 2026-11-09: every one of the 412 `http_403` rows in
`archive_db.rate_limit_events` for that day carried `origin='auto'` — a
BACKGROUND sweep tripped the gate — and the freeze it armed then answered
`GET /api/live/kick?slug=lubu` with `is_live:false, reason_code:kick_blocked,
retry_after_sec:665` for the rest of the 30 minutes, while the same request
outside the app answered `200` in 0.4 s for five genuinely live channels.

So the gate is origin-aware:
  * `auto`  — refused for the whole cooldown/freeze (that is the point).
  * `user`  — refused only when a USER attempt armed this freeze, or when the
              freeze's small user-probe budget is spent.
A request that gets through lifts the freeze outright (the refusal is over);
a refused user probe re-arms it as user-origin so the click cannot hammer.

These arms drive `_get_json` against a fake transport, so they prove the
DECISION (who reaches the wire), not the network.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import kick_api_service, kick_gate  # noqa: E402


class _FakeResp:
    def __init__(self, status_code: int = 200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"id": 1, "livestream": {"id": 2}}

    def json(self):
        return self._payload

    def raise_for_status(self):
        raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    """Records every request that actually left the process."""

    def __init__(self, status_code: int = 200):
        self.status_code = status_code
        self.calls: list[str] = []

    def get(self, url, **_kwargs):
        self.calls.append(url)
        return _FakeResp(self.status_code)


@pytest.fixture()
def wire(monkeypatch):
    """Replace the Kick transport. Returns the fake session."""
    fake = _FakeSession()
    monkeypatch.setattr(kick_api_service, "_session", lambda: fake)
    # The governor is advisory and would sleep on a dry AUTO pool; the gate
    # decision is what these arms measure.
    monkeypatch.setattr(kick_api_service, "_governor_admit", lambda *_a, **_k: None)
    kick_gate.clear_kick_gate()
    yield fake
    kick_gate.clear_kick_gate()


def _arm_background_freeze():
    """Exactly what a background sweep does: one classified event, origin auto."""
    kick_gate.note_kick_gate_event("403 on /api/v2/channels/x", kind="http_403", surface="metadata")
    assert kick_gate.kick_gate_active(), "the freeze did not arm — the arm would pass vacuously"


def test_background_freeze_blocks_background_but_not_the_click(wire):
    _arm_background_freeze()
    assert kick_gate.kick_gate_active(origin="user") is False, (
        "a freeze armed by a BACKGROUND pass refuses the user's click"
    )
    with pytest.raises(kick_api_service.KickGateError):
        kick_api_service._get_json("/api/v2/channels/lubu", "https://kick.com/lubu", origin="auto")
    assert wire.calls == [], "a frozen background call still hit the network"

    # The click goes through, and its success is proof the block is over.
    data = kick_api_service._get_json(
        "/api/v2/channels/lubu", "https://kick.com/lubu", origin="user"
    )
    assert data["id"] == 1
    assert len(wire.calls) == 1, wire.calls
    assert kick_gate.kick_gate_active() is False, (
        "a successful request must lift the freeze — the refusal it encoded is over"
    )


def test_user_probe_budget_is_small(wire):
    """The click gets ONE probe per freeze; a burst of clicks cannot hammer."""
    _arm_background_freeze()
    assert kick_gate.admit_request("user") is True, "the click's probe was not admitted"
    assert kick_gate.admit_request("user") is False, "the user probe budget is unbounded"
    assert kick_gate.kick_gate_active(origin="user") is True


def test_refused_user_probe_rearms_the_freeze_as_user_origin(wire):
    """Only a REAL refusal re-arms it — and then it blocks every later click."""
    wire.status_code = 403
    _arm_background_freeze()
    with pytest.raises(kick_api_service.KickGateError):
        kick_api_service._get_json("/api/v2/channels/lubu", "https://kick.com/lubu", origin="user")
    assert len(wire.calls) == 1, wire.calls
    assert kick_gate.kick_gate_active(origin="user") is True, (
        "the user's own 403 must re-arm the freeze for user work"
    )
    # No second egress: the refusal is already known.
    with pytest.raises(kick_api_service.KickGateError):
        kick_api_service._get_json("/api/v2/channels/lubu", "https://kick.com/lubu", origin="user")
    assert len(wire.calls) == 1, f"the refused click retried the frozen platform: {wire.calls}"


def test_background_stays_frozen_while_user_origin_freeze_is_armed(wire):
    wire.status_code = 403
    kick_gate.note_kick_gate_event("403 on /api/v2/channels/x", kind="http_403", origin="user")
    assert kick_gate.kick_gate_active(origin="auto") is True
    with pytest.raises(kick_api_service.KickGateError):
        kick_api_service._get_json("/api/v2/channels/lubu", "https://kick.com/lubu", origin="auto")
    assert wire.calls == []


def test_live_status_surface_reports_the_freeze_as_blocked_not_offline(wire):
    """The strip must show unknown-with-reason, never "offline"."""
    from services.live_capture import kick_live_info

    wire.status_code = 403
    kick_gate.note_kick_gate_event("403 on /api/v2/channels/x", kind="http_403", origin="user")
    info = kick_live_info("lubu", origin="user")
    assert info is not None and info["url"] == ""
    assert info["reason_code"] == "kick_blocked"
    assert info["retry_after_sec"] > 0
    assert "gate" in info["reason"].lower()
