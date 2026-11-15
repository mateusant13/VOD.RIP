# NEGATIVE CONTROL for bend_core/LAWS.bend -- the STALL-OUTCOME family.
#
# One false claim per file. tools/bend_verify.sh requires that `bend --verdict`
# on this file FAILS with `Location:` naming `a_stall_never_ends_the_row`.
#
# WHAT IS MUTATED. The real outcome of a stall is park-or-backoff and NEVER a
# terminal failure: a stall is not a verdict about the video, so `max_attempts`
# must not be what ends it. The mutant charges a stall at the threshold as
# TERMINAL -- the defect that retires a perfectly good VOD because the CDN had a
# bad minute, and the reason the park exists at all.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.

import Base

type StallOutcome is Data:
  StallOutcome{park: Bool, backoff: Bool, terminal: Bool}

def StallOutcome.terminal(o: StallOutcome) -> Bool:
  match o:
    case StallOutcome{park, backoff, terminal}:
      terminal

def stall_outcome(at_limit: Bool) -> StallOutcome:
  match at_limit:
    case True{}:
      # THE MUTANT: parking a stalling row also ends it.
      StallOutcome{True{}, False{}, True{}}
    case False{}:
      StallOutcome{False{}, True{}, False{}}

law a_stall_never_ends_the_row:
  for at_limit: Bool
  {StallOutcome.terminal(stall_outcome(at_limit)) == False{} : Bool}

# Row-split discharge: the kernel must report the FALSE at at_limit = True{}.
def a_stall_never_ends_the_row(at_limit):
  match at_limit:
    case True{}:
      {==}
    case False{}:
      {==}
