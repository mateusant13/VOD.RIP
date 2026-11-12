# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 12.
#
# One false claim per file (the kernel stops at the first failing law).
# tools/bend_verify.sh requires that `bend --verdict` on this file FAILS with
# `Location:` naming `a_done_row_is_skipped_exactly_when_both_halves_are_on_disk`
# -- a control that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED. The real walk skips a remembered row only when BOTH halves
# are on disk (head AND media playlist, each inside the freshness bound). The
# mutant is the walk that skips on the persisted `done` claim alone -- exactly
# the code that was in production: MEASURED 2026-11-12, one pass read
# `done_skipped: 295, captured: 0, bytes: 0, pass_complete: true` while a disk
# probe answered the Kick newest-8 as 1/8 ready, so the summary claimed coverage
# the disk did not have and the rows were never warmed again.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend:
# a control must state the mutant, not inherit the corrected definition.

import Base

type DoneOutcome is Data:
  DoneOutcome{skip: Bool, warm: Bool}

def DoneOutcome.is_skip(o: DoneOutcome) -> Bool:
  match o:
    case DoneOutcome{skip, warm}:
      skip

def DoneOutcome.is_warm(o: DoneOutcome) -> Bool:
  match o:
    case DoneOutcome{skip, warm}:
      warm

# THE MUTANT: the claim is the answer -- head or playlist, present or not.
def done_decision(head_on_disk: Bool, playlist_on_disk: Bool) -> DoneOutcome:
  DoneOutcome{True{}, False{}}

law a_done_row_is_skipped_exactly_when_both_halves_are_on_disk:
  for head_on_disk: Bool
  for playlist_on_disk: Bool
  {DoneOutcome.is_skip(done_decision(head_on_disk, playlist_on_disk)) == Bool.and(head_on_disk, playlist_on_disk) : Bool}

# Discharge splits the binders in declaration order; the kernel must report the
# FALSE at a missing half (playlist_on_disk = False{} with head_on_disk =
# True{}), where the mutant still skips.
def a_done_row_is_skipped_exactly_when_both_halves_are_on_disk(head_on_disk, playlist_on_disk):
  match head_on_disk:
    case True{}:
      match playlist_on_disk:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      {==}
