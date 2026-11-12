"""The armed-gate policy: the law in bend_core/LAWS.bend, bound to production.

LAW FAMILY 8 states four claims over `gate_armed_policy(armed, playable)`, and
`bend bend_core/PROOF.bend --verdict` discharges all four. A proof over a model
is only worth what the model's tie to the code is worth, so this file checks the
SAME four claims against the function production actually calls.

Measured 2026-11-09, which is why the family exists: with the gate armed the
preview answered "YouTube preview unavailable" while a playable 360p rung was in
hand, and the client asked for master.m3u8 39 times over 19 069 ms without ever
painting a frame.
"""
from services.preview.session import (
    GATE_CONTINUE,
    GATE_REFUSE,
    GATE_SERVE_ANONYM,
    gate_armed_policy,
)


def test_gate_armed_never_refuses_a_playable_rung():
    """Law: an armed gate NEVER refuses a rung that plays."""
    assert gate_armed_policy(True, True) == GATE_SERVE_ANONYM
    assert gate_armed_policy(True, True) != GATE_REFUSE


def test_gate_serves_exactly_the_armed_rung():
    """Law: serving is exactly `armed and playable`."""
    served = {
        (armed, playable)
        for armed in (True, False)
        for playable in (True, False)
        if gate_armed_policy(armed, playable) == GATE_SERVE_ANONYM
    }
    assert served == {(True, True)}


def test_gate_open_always_continues():
    """Law: with the gate open the answer is always `continue`."""
    assert gate_armed_policy(False, True) == GATE_CONTINUE
    assert gate_armed_policy(False, False) == GATE_CONTINUE


def test_gate_refuses_exactly_the_armed_empty_hand():
    """Law: refusing is exactly `armed and nothing in hand`."""
    refused = {
        (armed, playable)
        for armed in (True, False)
        for playable in (True, False)
        if gate_armed_policy(armed, playable) == GATE_REFUSE
    }
    assert refused == {(True, False)}
