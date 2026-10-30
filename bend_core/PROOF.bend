# Proofs of the laws declared in bend_core/LAWS.bend.
#
# THE GATE IS THIS FILE: `bend PROOF.bend --verdict` asks the proven (Lean
# 4.34 BendTT) kernel to check every law and prints ALL PROOFS CHECK with rc=0
# only when they all hold. `tools/bend_verify.sh` runs that, then the negative
# controls, then the proof-state guards.
#
# ONE `def Laws.<law name>` PER LAW, aliasing the import `Laws` -- the shape
# Bend 2 documents upstream and the shape consultgpt measured on 2.0.39. A law
# with no proof fails the gate (`N TODOs found`), so a claim cannot be shipped
# undischarged, and a PROOF.bend that does not import its LAWS.bend is refused
# outright: the pairing cannot silently come apart.
#
# WHO WRITES WHAT. The upstream convention is "a human writes LAWS.bend, an
# agent writes PROOF.bend". That is a convention, not a capability limit. The
# split buys REVIEW SEPARATION: a changed claim and a changed discharge are
# different diffs.
#
# THE SHAPE OF EVERY PROOF BELOW. Each claim is an equality between two Bool
# (or Nat) expressions built from the model in LAWS.bend. The model is written
# so that its `match` scrutinees are the ARGUMENTS the law quantified over, so
# a case split on those arguments reduces both sides to closed terms and
# `{==}` closes the branch. The laws whose equality holds for EVERY value of a
# free binder (laws 1, 2, 4, 7, 12-14) need no split at all: both sides already
# reduce to the same closed form.
#
# Run:  bend PROOF.bend --verdict    # the proof gate (ALL PROOFS CHECK)
#       bend PROOF.bend              # the statements, plus any witness lines

import Base
import LAWS.bend as Laws

# ---------------------------------------------------------------------------
# Refutation primitives (BEND_PROOFS_REFERENCE §3.5, verbatim).
#
# A branch whose hypothesis is FALSE cannot be discharged by `{==}` and cannot
# be closed by an empty match either: `match hab:` on `{False{} == True{} : Bool}`
# is rejected with "expected : a datatype". The recipe is to rewrite the clash
# through a motive that sends the wrong side to `Empty`, then eliminate that
# `Empty` through a def, because a match cannot scrutinize a computed value.
# The laws in this file have no impossible premise, so these are carried for the
# next claim that does -- the guide asks that a PROOF.bend keep them.
# ---------------------------------------------------------------------------

def Bool.disc(b: Bool) -> Type:
  match b:
    case True{}:
      Empty
    case False{}:
      Unit

def Bool.absurd_false_true(e: {False{} == True{} : Bool}) -> Empty:
  %e : {Bool.disc(_) : Type}
  Unit{}

def Empty.elim(-A: Type, e: Empty) -> A:
  match e:

# ---------------------------------------------------------------------------
# FAMILY 1 -- SOURCE SELECTION TAKES THE CANDIDATE THAT EXISTS, AND THE BETTER
# RANKED ONE WHEN BOTH DO.
# ---------------------------------------------------------------------------

# `choose(True{}, False{}, a_best)` evaluates to `True{}` for every `a_best`,
# so both sides are the same closed term.
# REJECTS: a selection that ignores existence.
def Laws.choose_the_candidate_that_exists(a_best):
  {==}

# `choose(False{}, True{}, a_best)` evaluates to `False{}` for every `a_best`.
# REJECTS: a selection that answers the first candidate it sees.
def Laws.choose_the_second_candidate_when_only_it_exists(a_best):
  {==}

# When both exist the answer IS `a_best`, so the goal can only close after the
# binder is split: one branch per possible rank order.
# REJECTS: a selection that ignores the rank (it would answer a constant).
def Laws.choose_the_better_rank_when_both_exist(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# `choose(False{}, False{}, a_best)` evaluates to `False{}` -- the cold path.
# REJECTS: a selection that returns a stale candidate.
def Laws.choose_nothing_when_no_candidate_exists(a_best):
  {==}

# ---------------------------------------------------------------------------
# FAMILY 2 -- A DEADLINE FIRES AT MOST ONE CEILING.
# ---------------------------------------------------------------------------

# `fires_both` asks the judgement twice, so all four premises are split and the
# resulting closed terms are compared: no combination yields `True{}`.
# REJECTS: a double-fire judge (a teardown that aborts twice).
def Laws.judge_deadline_never_fires_both(no_output, late, silent, total_hit):
  match no_output:
    case True{}:
      match late:
        case True{}:
          match silent:
            case True{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
            case False{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
        case False{}:
          match silent:
            case True{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
            case False{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
    case False{}:
      match late:
        case True{}:
          match silent:
            case True{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
            case False{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
        case False{}:
          match silent:
            case True{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}
            case False{}:
              match total_hit:
                case True{}: {==}
                case False{}: {==}

# ---------------------------------------------------------------------------
# FAMILY 3 -- THE DEADLINE IS JUDGED BY THE FIRST OUTPUT, NOT BY TOTAL ELAPSED
# TIME.
# ---------------------------------------------------------------------------

# `judge_deadline(False{}, late, .., ..)` reduces to `Fire{late, ..}`, and
# `Fire.is_first` of that is `late` itself: the split on `late` is the whole
# proof, whatever the other two binders are.
# REJECTS: a judge that answers `total` when the output was late.
def Laws.judge_deadline_judges_silence_by_the_first_output_time(late, silent, total_hit):
  match late:
    case True{}:
      {==}
    case False{}:
      {==}

# A fully silent stage reduces to `Fire{silent, False{}}`, whose `is_first` is
# `silent` -- the goal is that value against itself.
# REJECTS: reporting a silent stage as a wall-clock overrun.
def Laws.judge_deadline_reports_silence_when_nothing_arrived(silent, total_hit):
  {==}

# ---------------------------------------------------------------------------
# FAMILY 4 -- THE RETRY ESCALATION IS EXACTLY ONE RULE (session AND silence).
# ---------------------------------------------------------------------------

# The extensional pin (F-6b): both sides are split across all four inputs, so a
# constant `True{}` or `False{}` cannot satisfy the claim.
def Laws.retry_decides_is_the_session_silence(session, stalled):
  match session:
    case True{}:
      match stalled:
        case True{}: {==}
        case False{}: {==}
    case False{}:
      match stalled:
        case True{}: {==}
        case False{}: {==}

# REJECTS: an implementation that never escalates.
def Laws.retry_escalates_on_the_session_silence():
  {==}

# REJECTS: the "escalate on every session failure" implementation.
def Laws.retry_does_not_escalate_on_the_session_timeout():
  {==}

# REJECTS: the "escalate on any silence" implementation.
def Laws.retry_does_not_escalate_on_the_playback_silence():
  {==}

# ---------------------------------------------------------------------------
# FAMILY 5 -- A RETRY IS SCOPED TO THE MEDIA THAT FAILED.
# ---------------------------------------------------------------------------

# REJECTS: a counter that advances on every failure.
def Laws.retry_attempts_reset_on_a_different_media(was_retry, prev):
  {==}

# REJECTS: an implementation that counts a manual open as a failed retry.
def Laws.retry_attempts_reset_on_a_fresh_failure(prev):
  {==}

# REJECTS: an implementation that never advances the counter.
def Laws.retry_attempts_advance_on_the_same_media(prev):
  {==}
