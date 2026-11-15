# NEGATIVE CONTROL for bend_core/LAWS.bend -- the DEADLINE family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first).
# tools/bend_verify.sh requires that `bend --verdict` on this file FAILS with a
# `Location:` naming the law below -- a failure without a name is a parse error,
# not a counterexample.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law
# `judge_deadline_never_fires_both` is the reason the preview can be torn down
# twice: the first-output ceiling and the total ceiling are two independent
# aborts, and a stage that trips BOTH aborts the in-flight create POST of the
# retry that is already starting -- the second abort kills the survivor. The
# mutant claims both ceilings for a stage that produced NOTHING and has passed
# the total ceiling, which is exactly the row the real judge keeps single
# (`Fire{silent, False{}}`).
#
# The model here is a COPY, not an import: a control must be able to fail even
# when LAWS.bend is edited, and a control that imported the real file would stop
# falsifying anything the moment someone "fixed" the law to match the mutant.

import Base

type Fire is Data:
  Fire{first: Bool, total: Bool}

def Fire.is_first(f: Fire) -> Bool:
  match f:
    case Fire{first, total}:
      first

def Fire.is_total(f: Fire) -> Bool:
  match f:
    case Fire{first, total}:
      total

# THE MUTANT: a silent stage past the total ceiling reports BOTH ceilings.
#
# `total_hit` is consumed on two arms (silence, and on-time output that ran out
# of wall-clock), hence the `+` annotation Bend requires for a value used more
# than once.
def judge_deadline_mutant(no_output: Bool, late: Bool, silent: Bool, +total_hit: Bool) -> Fire:
  match no_output:
    case True{}:
      Fire{silent, total_hit}
    case False{}:
      match late:
        case True{}:
          Fire{True{}, False{}}
        case False{}:
          Fire{False{}, total_hit}

def fires_both_mutant(+no_output: Bool, +late: Bool, +silent: Bool, +total_hit: Bool) -> Bool:
  Bool.and(Fire.is_first(judge_deadline_mutant(no_output, late, silent, total_hit)),
           Fire.is_total(judge_deadline_mutant(no_output, late, silent, total_hit)))

# The real claim, stated against the mutant. It is FALSE at the silence row that
# also passed the total ceiling: the mutant answers True{} where the law says
# False{}.
law judge_deadline_never_fires_both:
  for no_output: Bool
  for late: Bool
  for silent: Bool
  for total_hit: Bool
  {fires_both_mutant(no_output, late, silent, total_hit) == False{} : Bool}

# The discharge walks the rows so the failure lands on a CONCRETE one: the
# `(silent, total_hit)` row is where the mutant fires both ceilings. A control
# that failed only because the two sides do not unify as terms would prove the
# kernel is strict; failing on a row proves it EVALUATES, which is what the
# laws depend on.
def judge_deadline_never_fires_both(no_output, late, silent, total_hit):
  match no_output silent total_hit:
    case True{} True{} True{}:
      {==}
    case True{} True{} False{}:
      {==}
    case True{} False{} _:
      {==}
    case False{} _ _:
      {==}
