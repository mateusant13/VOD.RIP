# NEGATIVE CONTROL for LAW FAMILY 9 -- THE WARM-BATCH PLAN.
#
# This file must FAIL, and it must fail naming the law it refutes. A control that
# passes proves nothing: it says the kernel cannot tell a false claim from a true
# one, and then a green proof would mean nothing at all.
#
# THE MUTANT is the route's behaviour BEFORE 2026-11-09: the batch answers
# `warmed: N` while the bot-gate is armed and every job is skipped inside the
# executor (measured: `{"warmed": 3}` and 24 s later three rows still reading
# `ready: false`). The model is a COPY, not an import, for the reason given in
# NEGATIVE.bend — a mutant that shares the model under test can be repaired by
# the same edit that repairs production, and then it is no longer independent.
#
# Expected: `bend NEGATIVE_BATCH.bend` fails with
#   Location: a_frozen_platform_is_never_claimed_as_warmed

import Base

type WarmPlan is Data:
  WarmPlan{claims: Bool, skips: Bool}

def WarmPlan.is_claimed(p: WarmPlan) -> Bool:
  match p:
    case WarmPlan{claims, skips}:
      claims

# THE MUTANT: the gate is ignored, so every row is claimed as warmed.
def warm_batch_plan_mutant(gated: Bool) -> WarmPlan:
  match gated:
    case True{}:
      WarmPlan{True{}, False{}}
    case False{}:
      WarmPlan{True{}, False{}}

# The real claim against the mutant: a frozen platform claims nothing. FALSE at
# gated = True{}, where the mutant still answers claims = True{}.
law a_frozen_platform_is_never_claimed_as_warmed:
  for gated: Bool
  {Bool.and(gated, WarmPlan.is_claimed(warm_batch_plan_mutant(gated))) == False{} : Bool}

# Discharge: the failure must land on the gated row.
def a_frozen_platform_is_never_claimed_as_warmed(gated):
  match gated:
    case True{}:
      {==}
    case False{}:
      {==}
