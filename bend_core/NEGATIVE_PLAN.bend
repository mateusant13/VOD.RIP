# NEGATIVE CONTROL for LAW FAMILY 14 (the warm plan's outcome) in bend_core/LAWS.bend.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law `an_expired_row_is_never_warmed` is the
# door that was open on 2026-11-12: `GET /api/preview/warm/refresh` read
# `plan=289 plan_expired=120 captured=0` while the newest-8 contract sat at
# youtube 31/80 (39 %). The mutant below WARMS an expired row instead of deferring
# it -- one line of the decision table flipped -- which is exactly what an
# implementation does when the expiry stamp is read after the decision instead of
# before it. The mutant is a COPY, never an import: a control that imported the
# real file would stop falsifying anything the moment somebody "fixed" the law to
# match the mutant.
#
# Neither claim below is a bug to fix: both must FAIL for the same reason, and
# tools/bend_verify.sh requires `Location:` to name the law.

import Base

type PlanOutcome is Data:
  PlanOutcome{skip: Bool, warm: Bool, defer: Bool}

def PlanOutcome.is_warm(o: PlanOutcome) -> Bool:
  match o:
    case PlanOutcome{skip, warm, defer}:
      warm

# THE MUTANT: an expired row is WARMED (`expired -> warm`), ignoring that its
# plan stamp is past and that production must re-plan it.
def plan_outcome_mutant(fresh: Bool, dead: Bool, expired: Bool) -> PlanOutcome:
  match fresh:
    case True{}:
      PlanOutcome{True{}, False{}, False{}}
    case False{}:
      match dead:
        case True{}:
          PlanOutcome{True{}, False{}, False{}}
        case False{}:
          PlanOutcome{False{}, True{}, False{}}

# The real claim, stated against the mutant. It is FALSE at (not fresh, not dead,
# expired): the mutant answers warm=True while the conjunction answers False.
law an_expired_row_is_never_warmed:
  for fresh: Bool
  for dead: Bool
  for expired: Bool
  {Bool.and(PlanOutcome.is_warm(plan_outcome_mutant(fresh, dead, expired)), Bool.and(Bool.not(fresh), Bool.and(Bool.not(dead), expired))) == False{} : Bool}

# The discharge walks the rows so the failure lands on a CONCRETE one: the
# (not fresh, not dead, expired) row is where the mutant and the conjunction
# disagree. A control that failed only because the two sides do not unify would
# prove the kernel is strict; failing on a row proves it EVALUATES.
def an_expired_row_is_never_warmed(fresh, dead, expired):
  match fresh:
    case True{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
