# NEGATIVE CONTROL for bend_core/LAWS.bend -- the SOURCE SELECTION family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first). tools/bend_verify.sh
# requires that `bend --verdict` on this file FAILS with `Location:` naming the
# law below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law `choose_the_candidate_that_exists`
# is the existence rule: between two candidates the one that EXISTS is taken. The
# mutant below ignores existence and answers by RANK alone - the defect that
# makes the first click on a preview play a stale warm snapshot instead of
# starting cold (or, in the other direction, refuse a snapshot that is there).
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.

import Base

# THE MUTANT: rank only, existence ignored.
def choose_mutant(a_has: Bool, b_has: Bool, a_best: Bool) -> Bool:
  a_best

# The real claim against the mutant: with `a` existing and `b` not, the answer
# must be `a` (True{}) whatever the rank says. FALSE at a_best = False{},
# where the mutant answers False{} but a correct selection answers True{}.
law choose_the_candidate_that_exists:
  for a_best: Bool
  {choose_mutant(True{}, False{}, a_best) == True{} : Bool}

# Row-split discharge: the failure must land on the concrete rank row.
def choose_the_candidate_that_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}
