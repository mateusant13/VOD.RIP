# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 11.
#
# One false claim per file (the kernel stops at the first failing law).
# tools/bend_verify.sh requires that `bend --verdict` on this file FAILS with
# `Location:` naming `no_part_of_a_quantised_snapshot_is_optional` -- a control
# that PASSES proves the gate is not looking at it.
#
# WHAT IS MUTATED. The real reader needs the int8 bytes AND the per-row scales.
# The mutant is the reader that maps `.mat.npy` and scores it whatever else is
# on disk -- the state a crash between two `os.replace()`s, or an aborted
# migration, actually leaves behind. MEASURED (§7): such a scan still answers
# 200 with hits, ranked on the raw integer dots instead of the reconstructed
# scores, so the failure is a wrong ORDER, not an error a caller would notice.
#
# The model here is a COPY, not an import, for the reason given in NEGATIVE.bend.

import Base

type QuantStore is Data:
  QuantStore{ids: Bool, matrix: Bool, scales: Bool}

# THE MUTANT: a snapshot with rows and bytes is scannable, scale or no scale.
def QuantStore.scannable(s: QuantStore) -> Bool:
  match s:
    case QuantStore{ids, matrix, scales}:
      Bool.and(ids, matrix)

def quant_store(ids: Bool, matrix: Bool, scales: Bool) -> QuantStore:
  QuantStore{ids, matrix, scales}

law no_part_of_a_quantised_snapshot_is_optional:
  for ids: Bool
  for matrix: Bool
  for scales: Bool
  {QuantStore.scannable(quant_store(ids, matrix, scales)) == Bool.and(scales, Bool.and(ids, matrix)) : Bool}

# Discharge splits the binders in declaration order; the kernel must report the
# FALSE at scales = False{} with rows and bytes present.
def no_part_of_a_quantised_snapshot_is_optional(ids, matrix, scales):
  match matrix:
    case True{}:
      match scales:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match scales:
        case True{}:
          {==}
        case False{}:
          {==}
