# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 18 (interactive never parked).
#
# One false claim per file: the kernel stops at the first failing law.
#
# WHAT IS MUTATED. The rule is "a user request is never parked". The mutant is
# the shipped defect of 2026-11-15 in its pure form: the predicate ignores WHO
# is waiting and parks on the budget alone -- which is exactly what the
# unprefixed `source="auto"` default did to the preview's clip resolve.
import Base

# THE MUTANT: parks on the budget, whoever is waiting.
def may_park_mutant(is_user: Bool, budget_dry: Bool) -> Bool:
  budget_dry

# FALSE at (is_user = True{}, budget_dry = True{}), where the mutant answers True{}.
law an_interactive_resolve_is_never_parked:
  for budget_dry: Bool
  {may_park_mutant(True{}, budget_dry) == False{} : Bool}

def an_interactive_resolve_is_never_parked(budget_dry):
  match budget_dry:
    case True{}:
      {==}
    case False{}:
      {==}
