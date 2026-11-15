# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 21, the warm tier's
# window.
#
# One false claim per file (the kernel stops at the first failing law). The gate
# requires `bend --verdict` on this file to FAIL with `Location:` naming
# `no_row_is_both_warm_and_cold` below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law says no row is ever reported warm
# AND cold at the same time. The mutant is the shape a warm census actually
# grows: the tier answers "warm" from the CACHE INDEX (a row the sweeper queued)
# and "cold" from the DISK PROBE (no bytes yet), and both flags travel to the
# grid. In production that is a green census over a click that goes upstream --
# measured exactly this shape on 2026-11-15: `/api/preview/warm/status` said
# `ready=false mode=None` for rows the planner counted as warmed, and the
# top-8 census read 478/524 while the misses had never been warmed at all.
#
# A timing measurement cannot catch it: every individual arm is fast, and the
# contradiction lives in the PAIR of claims about one row. That is why it needs
# a law.
import Base

type Tiered is Data:
  Tiered{warm: Bool, cold: Bool}

def Tiered.is_warm(t: Tiered) -> Bool:
  match t:
    case Tiered{warm, cold}:
      warm

def Tiered.is_cold(t: Tiered) -> Bool:
  match t:
    case Tiered{warm, cold}:
      cold

# THE MUTANT: a row with local bytes is BOTH warm and cold -- the index says
# warm, the probe says cold, and the answer keeps both flags instead of letting
# the probe's verdict win.
def tier_row_mutant(has_bytes: Bool, in_prefix: Bool) -> Tiered:
  Bool.pick(Tiered,
    Bool.and(has_bytes, in_prefix),
    Tiered{True{}, True{}},
    Tiered{False{}, True{}})

law no_row_is_both_warm_and_cold:
  for has_bytes: Bool
  for in_prefix: Bool
  {Bool.and(Tiered.is_warm(tier_row_mutant(has_bytes, in_prefix)), Tiered.is_cold(tier_row_mutant(has_bytes, in_prefix))) == False{} : Bool}

def no_row_is_both_warm_and_cold(has_bytes, in_prefix):
  match has_bytes:
    case True{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}
