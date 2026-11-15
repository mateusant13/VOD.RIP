# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 19, the hover warm.
#
# One false claim per file (the kernel stops at the first failing law). The gate
# requires `bend --verdict` on this file to FAIL with `Location:` naming
# `a_twitch_row_is_warmed` below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law says a Twitch row IS warmed, because
# the head warmer is platform-generic. The mutant is the shipped behaviour before
# 2026-11-15: `POST /api/preview/warm` answered `{warmed: false, reason:
# "not_youtube"}` for every Twitch and Kick VOD, so the gesture that makes the
# owner's top-8 warm did nothing on two of three platforms -- and the census read
# 478/524. A gate that cannot see this mutant would let a platform whitelist pass
# as "the warm covers every warmable row".
import Base

# THE MUTANT: the capability is real, but the warm is only taken for YouTube —
# i.e. the capability is AND-ed with "this row is youtube", which is what the
# removed guard did.
def hover_warm_takes_mutant(can_head: Bool, is_row: Bool, is_youtube: Bool) -> Bool:
  Bool.and(Bool.and(can_head, is_row), is_youtube)

# The real claim against the mutant: a Twitch row (a real row on a platform whose
# head CAN be written) is warmed. FALSE, because the mutant answers False{} for
# every non-YouTube row.
law a_twitch_row_is_warmed:
  {hover_warm_takes_mutant(True{}, True{}, False{}) == True{} : Bool}

# Discharge: the row fails on the empty match.
def a_twitch_row_is_warmed():
  {==}
