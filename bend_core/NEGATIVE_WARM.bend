# NEGATIVE CONTROL for bend_core/LAWS.bend -- the WARM PLAN classification family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first). tools/bend_verify.sh
# requires that `bend --verdict` on this file FAILS with `Location:` naming the
# law below -- a control that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED, AND WHY THIS ONE. `warm_plan_never_keeps_a_duplicate` is the
# exclusivity half of the partition: a row classified DEDUPED must not ALSO be
# KEPT. The mutant below counts the row as kept AND as deduped -- the defect
# production's own assert (`deduped + unsupported + kept.length === planned`)
# exists to catch, and the one that costs the same media two warm downloads
# while reporting a clean plan.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.

import Base

type RowClass is Data:
  RowClass{deduped: Bool, unsupported: Bool, kept: Bool}

def RowClass.is_kept(c: RowClass) -> Bool:
  match c:
    case RowClass{deduped, unsupported, kept}:
      kept

# THE MUTANT: a duplicate is counted deduped AND pushed as a URL.
def classify_mutant(duplicate: Bool, is_url: Bool) -> RowClass:
  match duplicate:
    case True{}:
      RowClass{True{}, False{}, True{}}
    case False{}:
      match is_url:
        case True{}:
          RowClass{False{}, False{}, True{}}
        case False{}:
          RowClass{False{}, True{}, False{}}

# The real claim against the mutant: a duplicate is never kept. FALSE at
# duplicate = True{}, where the mutant answers True{} (kept) and the plan's
# accounting then double-counts the row.
law warm_plan_never_keeps_a_duplicate:
  for duplicate: Bool
  for is_url: Bool
  {Bool.and(RowClass.is_kept(classify_mutant(duplicate, is_url)), duplicate) == False{} : Bool}

# Row-split discharge: the failure must land on the concrete duplicate row.
def warm_plan_never_keeps_a_duplicate(duplicate, is_url):
  match duplicate is_url:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}
