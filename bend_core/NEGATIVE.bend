# NEGATIVE CONTROL for bend_core/LAWS.bend.
#
# A proof gate that cannot fail is decoration. This file states a claim that
# must NOT check, and tools/bend_verify.sh requires that `bend --verdict` on it
# FAILS with `Location:` naming the law below. If this file ever prints
# ALL PROOFS CHECK, the gate is broken and every law in LAWS.bend means nothing.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law `retry_decides_is_the_session_silence`
# is the extensional pin of the retry escalation: the production rule
# (`src/previewRetry.ts::previewDeadlineRetry`) escalates ONLY on a session-stage
# silence. The mutant below escalates on EVERY session failure, which is the
# real defect this family exists to reject - an implementation that re-runs the
# whole pipeline when the create merely timed out (the create DID answer, so a
# stage retry is the right answer, and the escalation throws away work that was
# already fine).
#
# The model here is a COPY, not an import: a control must be able to fail even
# when LAWS.bend is edited, and a control that imports the real file would stop
# falsifying anything the moment someone "fixed" the law to match the mutant.
#
# Neither claim below is a bug to fix. Both must fail, for the SAME reason: the
# kernel reaches a row where the two sides are distinct normal forms.

import Base

# THE MUTANT: `session -> True`, ignoring the silence entirely.
def retry_decides_mutant(session: Bool, stalled: Bool) -> Bool:
  match session:
    case True{}:
      match stalled:
        case True{}:
          True{}
        case False{}:
          True{}
    case False{}:
      False{}

# The real claim, stated against the mutant. It is FALSE at (session, not
# stalled): the mutant answers True, the conjunction answers False.
law retry_decides_is_the_session_silence:
  for session: Bool
  for stalled: Bool
  {retry_decides_mutant(session, stalled) == Bool.and(session, stalled) : Bool}

# The discharge walks the rows so the failure lands on a CONCRETE one: the
# `(session, not stalled)` row is where the mutant and the conjunction disagree
# (True against False). A control that fails only because the two sides do not
# unify as terms would prove the kernel is strict; failing on a row proves it
# EVALUATES, which is what the laws depend on.
def retry_decides_is_the_session_silence(session, stalled):
  match session stalled:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} _:
      {==}
