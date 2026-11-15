# NEGATIVE CONTROL for bend_core/LAWS.bend -- the warm-leg's SKIP decision family.
#
# One false claim per file (the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first). tools/bend_verify.sh
# requires that `bend --verdict` on this file FAILS with `Location:` naming the
# law below -- a control that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law
# `a_dash_only_row_is_never_skipped` is the half of the leg's decision that the
# measured defect violated: a row carrying a DASH pair but NO progressive file
# (a YouTube video with zero HLS formats) was classified `no_progressive`, read
# as unwarmable, and SKIPPED on every pass -- so every click paid its window mux
# from zero. Measured 2026-11-15: 13 990 ms and 13 826 ms cold against create=15 ms
# and a 17 ms first media byte once the head existed. The mutant below skips such
# a row, which is exactly the defect.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend:
# a control must be able to fail even when LAWS.bend is edited, and one that
# imported the real file would stop falsifying anything the moment somebody
# "fixed" the law to match the mutant.

import Base

def warm_is_possible_mutant(has_progressive: Bool, has_dash_pair: Bool) -> Bool:
  # THE MUTANT: only a progressive FILE counts as warmable. A DASH pair is
  # ignored, which is what the real defect did by keying on `no_progressive`.
  has_progressive

def warm_is_skip_mutant(has_progressive: Bool, has_dash_pair: Bool, captured: Bool) -> Bool:
  Bool.or(captured, Bool.not(warm_is_possible_mutant(has_progressive, has_dash_pair)))

# The real claim against the mutant: a row WITH a DASH pair and no capture is
# never skipped. FALSE at has_progressive = False{}, where the mutant answers
# skip = True{}.
law a_dash_only_row_is_never_skipped:
  for has_progressive: Bool
  for captured: Bool
  {Bool.and(warm_is_skip_mutant(has_progressive, True{}, captured), Bool.not(captured)) == False{} : Bool}

# Row-split discharge: the failure must land on the concrete DASH-only row.
def a_dash_only_row_is_never_skipped(has_progressive, captured):
  match has_progressive:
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
