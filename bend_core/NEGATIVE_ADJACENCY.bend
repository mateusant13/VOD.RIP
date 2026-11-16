# NEGATIVE CONTROL for bend_core/LAWS.bend -- LAW FAMILY 21 (media adjacency).
#
# One false claim per file.
#
# WHAT IS MUTATED. The rule is "the admission is the MEDIA adjacency". The
# mutant is the shipped defect of 2026-11-16 in its pure form: a pair is admitted
# only when the stored counters differ by one, which is false for 558 of 7 933
# videos because the writer used that number as a chunk-ARRIVAL counter.
import Base

type SegPair is Data:
  SegPair{key_adj: Bool, media_adj: Bool}

def SegPair.key_adj(p: SegPair) -> Bool:
  match p:
  case SegPair{key_adj, media_adj}:
    key_adj

# THE MUTANT: the stored counter decides, the media is never consulted.
def admits_mutant(p: SegPair) -> Bool:
  SegPair.key_adj(p)

# FALSE at (key_adj = False{}, media_adj = True{}): the pair IS adjacent in the
# media, and the mutant answers False{} because the counters disagree.
law a_broken_counter_hides_a_real_neighbour:
  {admits_mutant(SegPair{False{}, True{}}) == True{} : Bool}

def a_broken_counter_hides_a_real_neighbour():
  {==}
