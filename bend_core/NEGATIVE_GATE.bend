# NEGATIVE CONTROL for LAW FAMILY 8 -- THE ARMED-GATE POLICY.
#
# This file must FAIL, and it must fail naming the law it refutes. A control that
# passes proves nothing: it says the gate cannot tell a false claim from a true
# one, and a green proof would then mean nothing at all.
#
# THE MUTANT is the resolver's behaviour BEFORE 2026-11-09: an armed gate refuses
# the click even while a playable rung is in hand (measured: 39 master.m3u8 404s
# over 19 069 ms, no frame). The model is a COPY, not an import, for the reason
# given in NEGATIVE.bend -- a mutant that shares the model under test can be
# repaired by the same edit that repairs production, and then it stops being an
# independent control.
#
# Expected: `bend NEGATIVE_GATE.bend` fails with
#   Location: gate_armed_never_refuses_a_playable_rung

import Base

type GatePolicy is Data:
  GatePolicy{serves: Bool, refuses: Bool, goes: Bool}

def GatePolicy.refuses(c: GatePolicy) -> Bool:
  match c:
    case GatePolicy{serves, refuses, goes}:
      refuses

# THE MUTANT: armed means "unavailable", whatever is in hand.
def gate_armed_policy_mutant(armed: Bool, playable: Bool) -> GatePolicy:
  match armed:
    case True{}:
      GatePolicy{False{}, True{}, False{}}
    case False{}:
      GatePolicy{False{}, False{}, True{}}

# The real claim against the mutant: an armed gate never refuses a rung that
# plays. FALSE at armed = True{}, where the mutant answers refuses = True{}.
law gate_armed_never_refuses_a_playable_rung:
  for armed: Bool
  {Bool.and(GatePolicy.refuses(gate_armed_policy_mutant(armed, True{})), armed) == False{} : Bool}

# Discharge: the failure must land on the armed row.
def gate_armed_never_refuses_a_playable_rung(armed):
  match armed:
    case True{}:
      {==}
    case False{}:
      {==}
