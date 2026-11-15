# NEGATIVE CONTROL for bend_core/LAWS.bend -- the CLIP warm leg family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first). tools/bend_verify.sh
# requires that `bend --verdict` on this file FAILS with `Location:` naming the
# law below -- a control that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED, AND WHY THIS ONE. `the_clip_decision_is_the_uncaptured_clip_on_a_served_platform`
# is the extensional pin of the leg: it says a row is warmed exactly when it is an
# uncaptured clip on a platform the leg serves. The mutant below claims every row
# is a clip -- the defect measured 2026-11-15, when the clip leg did not exist at
# all and a clip row was planned and then warmed by nothing (the only FAIL arm of
# an eleven-arm run, 3 435 ms against a 3 000 ms limit).
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.
import Base
type ClipVerdict is Data:
  ClipVerdict{warm: Bool, skip: Bool}

def ClipVerdict.is_warm(c: ClipVerdict) -> Bool:
  match c:
    case ClipVerdict{warm, skip}:
      warm

# THE MUTANT: every row is treated as a clip on a served platform.
def clip_verdict_mutant(is_clip: Bool, is_served_platform: Bool, captured: Bool) -> ClipVerdict:
  match captured:
    case True{}:
      ClipVerdict{False{}, True{}}
    case False{}:
      ClipVerdict{True{}, False{}}

# The real claim against the mutant: a NON-clip row is never warmed by this leg.
# FALSE at is_clip = False{}, where the mutant answers True{}.
law a_non_clip_row_never_enters_the_clip_leg:
  for is_served_platform: Bool
  for captured: Bool
  {Bool.and(ClipVerdict.is_warm(clip_verdict_mutant(False{}, is_served_platform, captured)), True{}) == False{} : Bool}

# Row-split discharge: the failure must land on the non-clip row.
def a_non_clip_row_never_enters_the_clip_leg(is_served_platform, captured):
  match is_served_platform:
    case True{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}
