# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 20(a), the byterange.
#
# One false claim per file (the kernel stops at the first failing law). The gate
# requires `bend --verdict` on this file to FAIL with `Location:` naming
# `a_stated_range_is_fetched_as_a_range` below.
#
# WHAT IS MUTATED, AND WHY THIS ONE. The law says a segment that STATES a byte
# range is fetched as that range, never as the whole file. The mutant claims the
# opposite arm: a stated range still fetches the WHOLE body. That is exactly the
# defect measured 2026-11-15 -- a Kick clip's playlist named one `1706.ts` three
# times at three offsets, `parse_playlist` dropped the tag, and the head
# downloader fetched all 21 830 184 bytes three times where 4 396 004 is the
# same six seconds of media. A gate that cannot see this mutant cannot see the
# defect that cost 5x the bytes.
#
# The model is a COPY, not an import, for the reason NEGATIVE.bend gives: a
# control that imports the real def would prove the real def, not the claim.
import Base

# THE MUTANT: the whole body is fetched whatever the segment stated.
def fetch_mutant(stated: Bool, used_range: Bool, fetched_whole: Bool) -> Bool:
  fetched_whole

# The real claim against the mutant: a stated range is fetched AS A RANGE.
# FALSE at fetched_whole = True{}, where the mutant answers True{} for a whole
# fetch where the source stated a range.
law a_stated_range_is_fetched_as_a_range:
  for fetched_whole: Bool
  {fetch_mutant(True{}, True{}, fetched_whole) == Bool.and(True{}, Bool.not(fetched_whole)) : Bool}

# Discharge: the failure lands on this row, split by the binder.
def a_stated_range_is_fetched_as_a_range(fetched_whole):
  match fetched_whole:
    case True{}:
      {==}
    case False{}:
      {==}
