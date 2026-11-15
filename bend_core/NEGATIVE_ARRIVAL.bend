# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 19 (media order).
#
# One false claim per file.
#
# WHAT IS MUTATED. The rule is "a pending earlier chunk holds every later one".
# The mutant is the shipped defect of 2026-11-15 in its pure form: a chunk is
# emitted the moment it has rows, which is emission in ARRIVAL order.
import Base

# THE MUTANT: rows are enough; the earlier chunk is ignored.
def emit_now_mutant(has_rows: Bool, waiting: Bool) -> Bool:
  has_rows

# FALSE at (has_rows = True{}, waiting = True{}), where the mutant answers True{}.
law a_pending_earlier_chunk_holds_every_later_one:
  {emit_now_mutant(True{}, True{}) == False{} : Bool}

def a_pending_earlier_chunk_holds_every_later_one():
  {==}
