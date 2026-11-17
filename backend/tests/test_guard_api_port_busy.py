"""A busy API is not a corpse: `guard_api_port` must never kill a listener it could not probe.

MEASURED 2026-11-17, the incident this pins: `dev-all` logged
`api exited: code=1 signal=none` for a live API that had produced no traceback and
had never struck its own listener watchdog, while five preview players were open.
`release_api_port` (TerminateProcess) is the only code on this box that exits with
code 1, so a SECOND `run.py` killed the first: its `/api/info` probe (1.5 s per
attempt, 12 s of polls) timed out under the burst, the port read as "unhealthy", and
the guard's remedy was to murder the instance it was meant to protect. Every open
preview died with it - lives re-resolved together, VOD session ids vanished and
errored together.

Two arms, because a one-armed test passes on the bug:
  * listener present, health probe failed  -> yield (exit 0), release NOT called;
  * nothing listening                      -> do not yield, the first boot proceeds.
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def lifecycle(monkeypatch):
    from services import server_lifecycle as sl

    calls: list[str] = []
    monkeypatch.setattr(sl, "release_api_port", lambda *a, **k: calls.append("release"))
    return sl, calls


def test_unprobeable_listener_is_yielded_to_not_killed(lifecycle, monkeypatch, capsys):
    sl, calls = lifecycle
    monkeypatch.delenv("VODRIP_TAKE_PORT", raising=False)
    monkeypatch.setattr(sl, "_port_has_listener", lambda port: True)
    monkeypatch.setattr(sl, "vodrip_api_healthy", lambda port, **k: False)

    should_exit = sl.guard_api_port(7897, timeout=0.1)

    assert should_exit is True, "a listener that exists owns the port; the newcomer must exit"
    assert calls == [], "the newcomer must never kill a listener it could not probe"
    out = capsys.readouterr().out
    assert "yielding instead of killing" in out
    assert "VODRIP_TAKE_PORT=1" in out


def test_forced_takeover_still_releases(lifecycle, monkeypatch):
    sl, calls = lifecycle
    monkeypatch.setenv("VODRIP_TAKE_PORT", "1")
    monkeypatch.setattr(sl, "_port_has_listener", lambda port: True)
    monkeypatch.setattr(sl, "vodrip_api_healthy", lambda port, **k: False)

    should_exit = sl.guard_api_port(7897, timeout=0.1)

    assert should_exit is False, "TAKE_PORT=1 is the one path that boots anyway"
    assert calls == ["release"], "the explicit takeover must still release the port"


def test_free_port_boots(lifecycle, monkeypatch):
    sl, calls = lifecycle
    monkeypatch.delenv("VODRIP_TAKE_PORT", raising=False)
    monkeypatch.setattr(sl, "_port_has_listener", lambda port: False)
    monkeypatch.setattr(sl, "vodrip_api_healthy", lambda port, **k: False)

    assert sl.guard_api_port(7897, timeout=0.1) is False
    assert calls == []
