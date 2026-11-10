# NEGATIVE CONTROL for law `the_recorded_slug_is_the_declared_or_the_discovered`.
#
# The control is a MUTANT of the production decision that claims a slug for a
# platform NOBODY answered for — the mirror of the defect the law exists for
# (a discovered platform left unrecorded, so `xqc`'s 16 Kick rows could never
# render). A control must be a claim that CAN be false, and this one is false at
# `discovered = False{}`: the mutant answers `True{}` where the disjunction
# answers `False{}`.

import Base
import LAWS.bend as Laws

type SlugChoice is Data:
  SlugChoice{records: Bool, keeps_declared: Bool}

def SlugChoice.records(c: SlugChoice) -> Bool:
  match c:
    case SlugChoice{records, keeps_declared}:
      records

# The mutant: writes a slug whatever the platform answered.
def records_mutant(declared: Bool, discovered: Bool) -> Bool:
  match declared:
    case True{}:
      True{}
    case False{}:
      True{}

law the_recorded_slug_is_the_declared_or_the_discovered:
  for declared: Bool
  for discovered: Bool
  {records_mutant(declared, discovered) == Bool.or(declared, discovered) : Bool}

# The discharge walks the rows so the failure lands on a CONCRETE one
# (`declared = False{}, discovered = False{}`: mutant True{} against False{}).
def the_recorded_slug_is_the_declared_or_the_discovered(declared, discovered):
  match declared:
    case True{}:
      {==}
    case False{}:
      match discovered:
        case True{}:
          {==}
        case False{}:
          {==}
