# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 17 (a clip is finished).
#
# One false claim per file: the kernel stops at the first failing law, so two
# false claims in one file would only ever exercise the first.
#
# WHAT IS MUTATED. The rule is "a clip is never held back as still recording".
# The mutant applies the VOD predicate to EVERY row, clips included -- which is
# exactly the shipped defect of 2026-11-15: `playlist_age_sec` answers None for
# a clip, the VOD-only branch read that None as "still recording", and the warm
# it had just performed was thrown away.
import Base
type Verdict is Data:
  Verdict{warm: Bool}

# THE MUTANT: no clip exemption.
def is_held_mutant(is_clip: Bool, has_playlist: Bool) -> Bool:
  Bool.not(has_playlist)

# The real claim against the mutant: a clip is never held back.
# FALSE at has_playlist = False{}, where the mutant answers True{}.
law a_clip_is_never_held_back:
  for has_playlist: Bool
  {is_held_mutant(True{}, has_playlist) == False{} : Bool}

def a_clip_is_never_held_back(has_playlist):
  match has_playlist:
    case True{}:
      {==}
    case False{}:
      {==}
