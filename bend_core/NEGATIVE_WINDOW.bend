# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 13.
#
# One false claim per file (the kernel stops at the first failing law).
# tools/bend_verify.sh requires that `bend --verdict` on this file FAILS with
# `Location:` naming `a_relative_byterange_playlist_is_never_windowed` -- a
# control that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED. Production refuses to window a body whose `#EXT-X-BYTERANGE`
# has no offset: dropping the fragment the range points at serves bytes the
# manifest never meant. The mutant windows on LENGTH ALONE -- the shape a
# refactor produces when the range check looks redundant next to the length
# check.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend:
# a control must state the mutant, not inherit the corrected definition.

import Base

def window_is_built(long_enough: Bool, relative_range: Bool) -> Bool:
  long_enough

law a_relative_byterange_playlist_is_never_windowed:
  for long_enough: Bool
  for relative_range: Bool
  {Bool.and(window_is_built(long_enough, relative_range), relative_range) == False{} : Bool}

# Discharge splits the binders in declaration order; the kernel must report the
# FALSE at a relative range over a long body (relative_range = True{} with
# long_enough = True{}), where the mutant still windows.
def a_relative_byterange_playlist_is_never_windowed(long_enough, relative_range):
  match long_enough:
    case True{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}
