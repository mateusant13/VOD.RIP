# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 20(b), the Kick clip.
#
# One false claim per file (the kernel stops at the first failing law). The gate
# requires `bend --verdict` on this file to FAIL with `Location:` naming
# `a_kick_clip_is_warmed` below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law says a Kick clip IS warmed. The
# mutant is the shipped behaviour before 2026-11-15: `vod_identity` answered
# None for every Kick clip URL, so 100 saved clip rows were planned by nothing,
# and once the identity landed `_capture_clip` answered `unsupported_platform`
# for every one of them -- eight slots per channel spent for nothing. A gate
# that cannot see this mutant would let the leg silently exclude a whole
# platform again.
import Base

# THE MUTANT: only Twitch counts as a served clip platform.
def clip_is_warmed_mutant(is_clip: Bool, served: Bool) -> Bool:
  Bool.and(is_clip, False{})

# The real claim against the mutant: a Kick clip (a clip on a SERVED platform)
# is warmed. FALSE because the mutant answers False{} for every platform.
law a_kick_clip_is_warmed:
  {Bool.and(clip_is_warmed_mutant(True{}, True{}), True{}) == True{} : Bool}

# Discharge: no binder to split, the row fails on the empty match.
def a_kick_clip_is_warmed():
  {==}
