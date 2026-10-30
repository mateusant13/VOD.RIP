# Proofs of the laws declared in bend_core/LAWS.bend.
#
# THE GATE IS THIS FILE: `bend PROOF.bend --verdict` asks the proven kernel to
# check every law and prints ALL PROOFS CHECK (rc=0) only when they all hold.
# `tools/bend_verify.sh` runs that, then the negative controls, then the
# proof-state guards.
#
# ONE `def Laws.<law name>` PER LAW, aliasing the import `Laws` -- the shape
# Bend 2 documents upstream and that consultgpt measured on 2.0.39. A law with
# no proof fails the gate, so the claim and its discharge cannot drift apart.
#
# WHAT THESE PROOFS ARE. Every law in LAWS.bend quantifies over `Bool` (and, in
# family 5, `Nat`) flags and compares two DEFINITIONS of a decision. Each
# proof therefore case-splits the binders and closes every branch with `{==}`:
# after the split, both sides are the same constructor. That is not a shortcut
# -- it is the whole content of the claim: the decision table has finitely many
# rows and the kernel checks every one.
#
# Run:  bend PROOF.bend --verdict
#       bend PROOF.bend              # + one line per accepted law

import Base
import LAWS.bend as Laws

# ---------------------------------------------------------------------------
# FAMILY 1 -- source selection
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
# FAMILY 2 -- at most one ceiling fires
# ---------------------------------------------------------------------------

def Laws.judge_deadline_never_fires_both(no_output, late, silent, total_hit):
  match no_output:
    case True{}:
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
# FAMILY 3 -- silence is judged by the first output's arrival time
# ---------------------------------------------------------------------------

def Laws.judge_deadline_judges_silence_by_the_first_output_time(late, silent, total_hit):
  match late:
    case True{}:
      {==}
    case False{}:
      match total_hit:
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
# FAMILY 4 -- the escalation is exactly "session AND silence"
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
# FAMILY 5 -- a retry is scoped to the media that failed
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
