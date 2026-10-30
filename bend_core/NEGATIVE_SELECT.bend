# NEGATIVE CONTROL for the SOURCE SELECTION law in bend_core/LAWS.bend.
#
# A proof gate that cannot fail is decoration. This file states a claim that
# must NOT check, and `tools/bend_verify.sh` requires that
# `bend --verdict NEGATIVE_SELECT.bend` FAILS. If this file ever prints ALL
# PROOFS CHECK, the gate is broken and the laws in LAWS.bend mean nothing.
#
# THE CLAIM FALSIFIED HERE: the selection does NOT take the candidate that
# exists. The model below is the PRE-FIX model -- it answers the FIRST
# candidate it sees and ignores existence, which is the defect the owner
# reported as "the preview started cold even though a warm source was already
# there" (and which looks, from the outside, like a network problem rather
# than a selection bug):
#
#     def choose(a_has, b_has, a_best) -> Bool:
#       match a_has:
#         case True{}:  a_best        # <-- the defect: existence ignored
#         case False{}: False{}
#
# At (a_has=True, b_has=False) the pre-fix model answers False{} when the
# rank says the second is better, while the law's model answers True{} -- the
# exactly-discarded case. The proof below is the naive one the false model
# would satisfy, so the kernel must REJECT it and name this law in
# `Location:`.
#
# Run:  bend --verdict NEGATIVE_SELECT.bend    # MUST print SOME PROOFS FAIL

import Base

def choose(a_has: Bool, b_has: Bool, a_best: Bool) -> Bool:
  match a_has:
    case True{}:
      a_best
    case False{}:
      False{}

law choose_the_candidate_that_exists:
  for a_best: Bool
  {choose(True{}, False{}, a_best) == True{} : Bool}

def choose_the_candidate_that_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}
