# NEGATIVE CONTROL for law
# `the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it`.
#
# The control is a MUTANT of the production decision that reads ONE source: the
# saved snapshot, exactly as `plan_youtube_rows` did before the fix. It is a
# claim that CAN be false, and it is false at `in_index = True{}, in_saved =
# False{}` with the window keeping the row: the mutant answers `False{}` where
# the union answers `True{}`. That row is the measured defect -- the whole
# `seeelbr` page (its YouTube tab answers HTTP 404, so the snapshot holds
# nothing the grid serves) and every other index-only row, never planned and
# therefore never warmed.

import Base
import LAWS.bend as Laws

def window_keeps(dated: Bool, in_window: Bool) -> Bool:
  match dated:
    case True{}:
      in_window
    case False{}:
      True{}

# The mutant: the saved snapshot is the only source.
def row_kept_mutant(in_index: Bool, in_saved: Bool, dated: Bool, in_window: Bool) -> Bool:
  match in_saved:
    case True{}:
      window_keeps(dated, in_window)
    case False{}:
      False{}

law the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it:
  for in_index: Bool
  for in_saved: Bool
  for dated: Bool
  for in_window: Bool
  {row_kept_mutant(in_index, in_saved, dated, in_window) == Bool.and(Bool.or(in_index, in_saved), window_keeps(dated, in_window)) : Bool}

# The discharge walks the rows so the failure lands on a CONCRETE one:
# `in_index = True{}, in_saved = False{}, dated = False{}` -- mutant False{}
# against the union's True{}.
def the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it(in_index, in_saved, dated, in_window):
  match in_index in_saved dated in_window:
    case True{} False{} _ _:
      {==}
    case _ _ _ _:
      {==}
