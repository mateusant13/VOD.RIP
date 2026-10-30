# Proofs of the laws declared in bend_core/LAWS.bend.
#
# THE GATE IS THIS FILE: `bend PROOF.bend --verdict` asks the proven
# (Lean 4.34 BendTT) kernel to check every law, and prints ALL PROOFS CHECK
# with rc=0 only when they all hold. `tools/bend_verify.sh` runs that, then the
# negative controls, then the proof-state guards.
#
# ONE `def Laws.<law name>` PER LAW, aliasing the import `Laws`. That is the
# shape Bend 2 documents upstream, measured on 2.0.39 in THIS repository
# (2026-10-29): a def named `<alias>.<law>` DOES fill a law declared in
# another file, and bend refuses a PROOF.bend that sits beside a LAWS.bend it
# does not import. So the pairing cannot silently come apart, and a law with
# no proof fails the gate -- it cannot be skipped.
#
# Measured consequence of the split worth knowing before editing: bend reports
# a failing proof at `Location: Laws.<law name>` (the DEF name, alias
# included), not at the bare law name. `tools/bend_verify.sh`'s tamper probes
# assert on that form.
#
# THE PROOF TECHNIQUE, and why it is not a tautology. A def that fills a law
# does not restate the law -- the GOAL is implicit, and the body is a case
# split that must DISCHARGE that goal. `{==}` is a definitional-equality
# check: it succeeds only when the goal's two sides reduce to the same value.
# So a body that case-splits over every Bool combination and discharges each
# arm by computation proves the law for ALL inputs -- which is exactly the
# difference between a law and a sampled test.
#
# Run:  bend PROOF.bend --verdict    # the proof gate (ALL PROOFS CHECK)
#       bend PROOF.bend              # + one line per witness below

import Base
import LAWS.bend as Laws

# ---------------------------------------------------------------------------
# FAMILY 1 -- the source selection prefers the warm candidate.
#
# Each arm below splits the one binder the law leaves free and lets the kernel
# reduce `select_pair` on the literal arguments.
# ---------------------------------------------------------------------------

def Laws.choose_the_candidate_that_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.choose_the_second_candidate_when_only_it_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.choose_the_better_rank_when_both_exist(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.choose_nothing_when_no_candidate_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# ---------------------------------------------------------------------------
# FAMILY 2 -- a deadline fires at most one ceiling.
#
# The judgement is asked about twice (first and total), which is why the model
# has a `fires_both` helper with `+`-annotated arguments: Bend's def bodies
# are affine and a value used twice must be marked `+`.
# ---------------------------------------------------------------------------

def Laws.judge_deadline_never_fires_both(no_output, late, silent, total_hit):
  match no_output:
    case True{}:
      # Nothing arrived: the judgement reports the SILENCE ceiling alone.
      match silent:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match late:
        case True{}:
          {==}
        case False{}:
          match total_hit:
            case True{}:
              {==}
            case False{}:
              {==}

# ---------------------------------------------------------------------------
# FAMILY 3 -- the deadline is judged by the FIRST OUTPUT, not by the total
# elapsed time.
# ---------------------------------------------------------------------------

def Laws.judge_deadline_judges_silence_by_the_first_output_time(late, silent, total_hit):
  match late:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.judge_deadline_reports_silence_when_nothing_arrived(silent, total_hit):
  match silent:
    case True{}:
      {==}
    case False{}:
      {==}

# ---------------------------------------------------------------------------
# FAMILY 4 -- the retry escalation is exactly one rule.
#
# The extensional law splits on BOTH binders; the three pointed laws have no
# free binder and are discharged by reduction alone -- which is why they are
# stated separately: they name the three production cases the owner cares
# about (session silence escalates, session timeout does not, playback
# silence does not).
# ---------------------------------------------------------------------------

def Laws.retry_decides_is_the_session_silence(session, stalled):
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

def Laws.retry_escalates_on_the_session_silence():
  {==}

def Laws.retry_does_not_escalate_on_the_session_timeout():
  {==}

def Laws.retry_does_not_escalate_on_the_playback_silence():
  {==}

# ---------------------------------------------------------------------------
# FAMILY 5 -- a retry is scoped to the media that failed.
#
# The counter law splits on the flag that decides the branch; the `prev`
# counter is a `Nat`, and the goal's arithmetic (`1n + prev`) reduces on the
# same binder, so no case split over `Nat` is needed -- the addition is
# definitionally the same expression on both sides.
# ---------------------------------------------------------------------------

def Laws.retry_attempts_reset_on_a_different_media(was_retry, prev):
  match was_retry:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.retry_attempts_reset_on_a_fresh_failure(prev):
  {==}

def Laws.retry_attempts_advance_on_the_same_media(prev):
  {==}
