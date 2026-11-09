# NEGATIVE CONTROL for bend_core/LAWS.bend -- the STALL family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first). tools/bend_verify.sh
# requires that `bend --verdict` on this file FAILS with `Location:` naming
# `an_under_floor_pull_is_dead` -- a control that PASSES proves the gate is not
# looking at it.
#
# WHAT IS MUTATED. The real decision is "dead iff the window delivered less than
# the floor". The mutant is the watchdog that was LIVE on this box for 30 hours:
# a pull that delivered NOTHING is treated as healthy, because the code only
# looked at the hard ceiling and never at the rate. It is one line away from the
# production function and it costs exactly what was measured -- 1285 rows queued
# behind one starving stream.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.

import Base

type Pull is Data:
  Pull{dead: Bool}

def Pull.dead(p: Pull) -> Bool:
  match p:
    case Pull{dead}:
      dead

def pull_state(under: Bool) -> Pull:
  match under:
    case True{}:
      Pull{True{}}
    case False{}:
      Pull{False{}}

# THE MUTANT: a pull under the floor is reported ALIVE.
law an_under_floor_pull_is_dead:
  for under: Bool
  {Pull.dead(pull_state(under)) == False{} : Bool}

# Row-split discharge: the kernel must report the FALSE at under = True{}.
def an_under_floor_pull_is_dead(under):
  match under:
    case True{}:
      {==}
    case False{}:
      {==}
