# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 19 (partial verdict).
#
# One false claim per file.
#
# WHAT IS MUTATED. The rule is "resumable work is never terminal". The mutant
# marks EVERY failure terminal, which is what the generic handler did: fifteen
# rows with a manifest on disk and committed transcripts were written `failed`,
# spending their last attempt, and nothing could reach them afterwards.
import Base

# THE MUTANT: every failure is a verdict about the video.
def verdict_is_terminal_mutant(is_resumable: Bool) -> Bool:
  True{}

# FALSE at is_resumable = True{}, where the mutant answers True{}.
law resumable_work_is_never_terminal:
  {verdict_is_terminal_mutant(True{}) == False{} : Bool}

def resumable_work_is_never_terminal():
  {==}
