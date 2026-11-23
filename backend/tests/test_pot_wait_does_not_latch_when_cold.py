"""A warm that arrives before the POT server must not latch "already waited".

MEASURED 2026-11-22, five consecutive API reloads on this box. The startup
warm is the FIRST warm of a process and it fired while the node POT server was
still cold. `_await_pot_readiness_once` set its once-per-process flag BEFORE
waiting, so that one early arrival permanently turned POT off for the process:

    services.youtube_pot_service: POT warm complete ready=False
    services.yt_gate: YouTube bot-gate cooldown until +1800s (innertube LOGIN_REQUIRED)
    services.rate_budget: youtube limit event #1 - ceiling held at 6.9 rpm

and then `extract ok video=` was 0 for the whole window: every YouTube preview
answered "preview resolve skipped: YouTube gate armed". The latch is only
truthful when POT can never become ready (minting disabled) or when it IS
ready. A cold server must leave the flag clear so the next warm asks again.
"""
from services.preview import warm


def _reset(monkeypatch, *, minting: bool, ready_after: int):
    """Drive the wait with a POT server that starts answering after N pings."""
    monkeypatch.setattr(warm, "_pot_wait_attempted", False, raising=False)
    import services.youtube_auth as yta

    monkeypatch.setattr(yta, "pot_minting_enabled", lambda: minting)
    import services.youtube_pot_service as pot

    calls = {"n": 0}

    def ping():
        calls["n"] += 1
        return calls["n"] > ready_after

    monkeypatch.setattr(pot, "pot_service_ping", ping)
    monkeypatch.setattr(pot, "pot_service_is_ready", lambda: False)
    return calls


def test_a_cold_pot_does_not_latch_the_wait(monkeypatch):
    _reset(monkeypatch, minting=True, ready_after=10_000)
    warm._await_pot_readiness_once(timeout_sec=0.2)
    assert warm._pot_wait_attempted is False, (
        "a cold POT latched 'already waited', so every later warm ran without "
        "a PO token and armed the 30 min bot gate"
    )


def test_a_ready_pot_latches_the_wait(monkeypatch):
    _reset(monkeypatch, minting=True, ready_after=0)
    warm._await_pot_readiness_once(timeout_sec=0.2)
    assert warm._pot_wait_attempted is True


def test_minting_disabled_latches_so_it_is_never_asked_again(monkeypatch):
    _reset(monkeypatch, minting=False, ready_after=10_000)
    warm._await_pot_readiness_once(timeout_sec=0.2)
    assert warm._pot_wait_attempted is True, (
        "with minting off nothing can ever become ready; waiting again every "
        "warm would be pure cost"
    )
