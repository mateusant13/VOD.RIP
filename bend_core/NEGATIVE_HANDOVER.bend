# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 20, the warm-to-cold
# handover.
#
# One false claim per file (the kernel stops at the first failing law). The gate
# requires `bend --verdict` on this file to FAIL with `Location:` naming
# `a_seek_past_the_prefix_falls_through_to_cold` below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law says a seek that starts PAST the
# buffered prefix always falls through to the cold/upstream path. The mutant is
# the tempting simplification a warm optimizer writes: "we have a head, so serve
# every range from it". That version answers the head leg for a seek it cannot
# cover, which in production is a TRUNCATED BODY -- the player is handed bytes
# from the start of the file for a request it made at minute 40, and the click
# shows the wrong picture instead of continuing playback.
#
# The defect is invisible in a warm-window measurement (a 6 s head covers the
# first 6 s perfectly), which is exactly why the handover needs a law: the
# falsifier can prove the window is fast, and only this can prove the window
# ENDS. The 20 s `vod:hold` arm is the measurement; this is the claim.
import Base

type SegSource is Data:
  SegSource{head: Bool, prefetch: Bool, upstream: Bool}

def SegSource.is_upstream(s: SegSource) -> Bool:
  match s:
    case SegSource{head, prefetch, upstream}:
      upstream

# THE MUTANT: the head answers EVERY request whenever it exists, ignoring
# whether the range starts inside it.
def segment_source_mutant(has_head: Bool, in_prefix: Bool) -> SegSource:
  Bool.pick(SegSource,
    has_head,
    SegSource{True{}, False{}, False{}},
    SegSource{False{}, False{}, True{}})

# The real claim against the mutant: a seek past the prefix goes upstream. FALSE,
# because the mutant serves it from the head -- `False{} == True{}`.
law a_seek_past_the_prefix_falls_through_to_cold:
  {SegSource.is_upstream(segment_source_mutant(True{}, False{})) == True{} : Bool}

# Discharge: the claim fails on the empty match, so the file is REFUTED.
def a_seek_past_the_prefix_falls_through_to_cold():
  {==}
