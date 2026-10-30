# NEGATIVE CONTROL for bend_core/LAWS.bend.
#
# A proof gate that cannot fail is decoration. This file states a claim that
# must NOT check, and `tools/bend_verify.sh` requires that
# `bend --verdict NEGATIVE.bend` FAILS. If this file ever prints ALL PROOFS
# CHECK, the gate is broken and the laws in LAWS.bend mean nothing.
#
# THE CLAIM FALSIFIED HERE: `retry_decides` is NOT "session OR silence" --
# it is "session AND silence". The claim below is the exact defect the
# production code was written to avoid: an escalation that fires for a
# PLAYBACK silence, re-muxing a session that already existed and therefore
# making the retry WORSE instead of fixing it.
#
# THE MODEL BELOW IS THE PRE-FIX MODEL. The production model is in LAWS.bend:
#
#     def retry_decides(session: Bool, stalled: Bool) -> Bool:
#       match session:
#         case True{}:  stalled
#         case False{}: False{}
#
# and the control replaces it with the OR:
#
#     def retry_decides(session: Bool, stalled: Bool) -> Bool:
#       match session:
#         case True{}:  True{}
#         case False{}: stalled
#
# At (session=False, stalled=True) the pre-fix model answers True{} and the
# law's model answers False{} -- the exactly-discarded case. The proof below
# is the naive one that the false model would satisfy, so the kernel must
# REJECT it.
#
# THE KERNEL STOPS AT THE FIRST FAILING LAW, so a file with two false claims
# only ever exercises the first. Every control therefore lives in its OWN
# file (see NEGATIVE_SELECT.bend), one false claim each, so that every law
# family has a control that is actually EVALUATED rather than skipped behind
# an earlier failure.
#
# Run:  bend --verdict NEGATIVE.bend    # MUST print SOME PROOFS FAIL

import Base

def retry_decides(session: Bool, stalled: Bool) -> Bool:
  match session:
    case True{}:
      True{}
    case False{}:
      stalled

law retry_decides_is_the_session_silence:
  for session: Bool
  for stalled: Bool
  {retry_decides(session, stalled) == Bool.and(session, stalled) : Bool}

def retry_decides_is_the_session_silence(session, stalled):
  match session:
    case True{}:
      match stalled:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match stalled:
        case True{}:
          {==}
        case False{}:
          {==}
