# Proofs of the laws declared in bend_core/LAWS.bend.
#
# THE GATE IS THIS FILE: `bend PROOF.bend --verdict` asks the proven kernel
# (Lean 4.34 BendTT) to check every law, and prints ALL PROOFS CHECK with rc=0
# only when they all hold. tools/bend_verify.sh runs that, then the negative
# controls, then the proof-state guards.
#
# ONE `def Laws.<law name>` PER LAW, aliasing the import `Laws`. The alias form
# is what fills a law declared in another file; a law with no proof keeps the
# gate red, so a claim cannot be added here and silently left undischarged.
#
# WHAT IS PROVEN HERE, AND WHAT IS NOT. Every law in LAWS.bend is a decidable
# equality over a FINITE domain (Bool binders) plus `Nat` binders that the
# function under test does not inspect. Each proof therefore closes by
# case-splitting the binders and letting the kernel COMPUTE both sides: `{==}`
# is not a hand-wave, it is the kernel reducing `choose(True{}, False{}, False{})`
# to `True{}` and checking the two normal forms are identical. Nothing in this
# file asserts a millisecond - the 3000 ms budget is the falsifier's job
# (`scripts/verify-live-preview-3s.mjs`), never a theorem.
#
# The refutation primitives below are the documented recipe from
# docs/bend/BEND_PROOFS_REFERENCE.md (a branch whose hypothesis is false cannot
# be closed by `{==}`, and `match` cannot scrutinise a computed value). They are
# carried verbatim because a later law with an impossible premise needs them,
# and a proof file that has to be restructured the first time a premise is
# added is a proof file nobody extends.
#
# Run:  bend PROOF.bend --verdict    # the proof gate (ALL PROOFS CHECK)

import Base
import LAWS.bend as Laws

# ---------------------------------------------------------------------------
# Refutation primitives (verbatim from BEND_PROOFS_REFERENCE.md section 3.5)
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

# ===========================================================================
# LAW FAMILY 1 -- SOURCE SELECTION
# ===========================================================================

# The only candidate that exists is taken.
def Laws.choose_the_candidate_that_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# The second candidate is taken when the first does not exist.
def Laws.choose_the_second_candidate_when_only_it_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# When both exist, the better-ranked one is taken.
def Laws.choose_the_better_rank_when_both_exist(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# When neither exists, NOTHING is taken.
def Laws.choose_nothing_when_no_candidate_exists(a_best):
  match a_best:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 2 -- A DEADLINE FIRES AT MOST ONE CEILING
#
# The judgement is a total function over four Bool binders, so the law is
# discharged by computation on all sixteen rows: `fires_both` asks the judge
# twice and `Fire.is_first` / `Fire.is_total` are simple projections, so each
# row reduces to `False{} == False{}`.
# ===========================================================================

def Laws.judge_deadline_never_fires_both(no_output, late, silent, total_hit):
  # With nothing arrived the judgement is `Fire{silent, False{}}`, so `silent`
  # is what `Bool.and` has to reduce on: split it, or the kernel is left facing
  # `Bool.and(silent, False{})` and cannot answer. On the `False` branch the
  # first argument of the conjunction is already a literal, so it reduces.
  match no_output silent:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} _:
      match late:
        case True{}:
          {==}
        case False{}:
          {==}

# ===========================================================================
# LAW FAMILY 3 -- THE DEADLINE IS JUDGED BY THE FIRST OUTPUT
# ===========================================================================

# A late first output is reported as `first-output`, whatever the total says.
def Laws.judge_deadline_judges_silence_by_the_first_output_time(late, silent, total_hit):
  match late silent total_hit:
    case True{} _ _:
      {==}
    case False{} _ _:
      {==}

# Nothing arrived and the silence ceiling was reached: the fire is SILENCE.
def Laws.judge_deadline_reports_silence_when_nothing_arrived(silent, total_hit):
  match silent total_hit:
    case True{} _:
      {==}
    case False{} _:
      {==}

# ===========================================================================
# LAW FAMILY 4 -- THE RETRY ESCALATION IS EXACTLY ONE RULE
# ===========================================================================

# The extensional form: the function IS `session AND stalled`.
def Laws.retry_decides_is_the_session_silence(session, stalled):
  match session stalled:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} _:
      {==}

# The session silence escalates to a full re-run.
def Laws.retry_escalates_on_the_session_silence():
  {==}

# A session timeout does NOT escalate (the create answered).
def Laws.retry_does_not_escalate_on_the_session_timeout():
  {==}

# A playback silence does NOT escalate (the session exists).
def Laws.retry_does_not_escalate_on_the_playback_silence():
  {==}

# ===========================================================================
# LAW FAMILY 5 -- A RETRY IS SCOPED TO THE MEDIA THAT FAILED
#
# `next_attempts` matches on `same_media` first, so the `prev` binder is never
# inspected on the reset branches - those proofs close by computation, with no
# induction on `Nat`. The advance branch returns `1n + prev` unchanged, so it is
# reflexivity.
# ===========================================================================

# A failure on a DIFFERENT media resets the counter.
def Laws.retry_attempts_reset_on_a_different_media(was_retry, prev):
  match was_retry:
    case True{}:
      {==}
    case False{}:
      {==}

# A FRESH failure (not a retry) on the same media also starts at zero.
def Laws.retry_attempts_reset_on_a_fresh_failure(prev):
  {==}

# A retry of the SAME media advances the counter.
def Laws.retry_attempts_advance_on_the_same_media(prev):
  {==}

# ===========================================================================
# LAW FAMILY 6 -- THE WARM PLAN PARTITIONS EVERY ROW, AND THE JOIN
#                   ACCELERATES ONLY AT THE BOUNDARY
#
# `classify_row` and `judge_join` are total functions over two Bool binders
# each, so every law below closes on four rows by computation: both sides
# reduce to the same literal. The splits are written because a `Bool.and` /
# `Bool.not` whose argument is still symbolic does not reduce -- the kernel
# needs the binder to be a constructor before it can answer.
# ===========================================================================

# The DEDUPED class is taken exactly by a duplicate row.
def Laws.warm_plan_dedupes_exactly_the_duplicate(duplicate, is_url):
  match duplicate is_url:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}

# A duplicate row is never also kept.
def Laws.warm_plan_never_keeps_a_duplicate(duplicate, is_url):
  match duplicate is_url:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}

# A row is kept exactly when it is not a duplicate and names a platform.
def Laws.warm_plan_keeps_exactly_the_url_that_is_not_a_duplicate(duplicate, is_url):
  match duplicate is_url:
    case True{} _:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}


# ===========================================================================
# LAW FAMILY 8 -- THE ARMED-GATE POLICY
# ===========================================================================
# Four rows, both sides reduced by the kernel. `Bool.and`/`Bool.not` over a
# symbolic binder do not reduce, so the splits are written out.

# An armed gate never refuses a playable rung.
def Laws.gate_armed_never_refuses_a_playable_rung(armed):
  match armed:
    case True{}:
      {==}
    case False{}:
      {==}

# Serving is exactly "armed and playable".
def Laws.gate_serves_exactly_the_armed_rung(armed, playable):
  match armed playable:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}

# An open gate always continues.
def Laws.gate_open_always_continues(playable):
  match playable:
    case True{}:
      {==}
    case False{}:
      {==}

# Refusing is exactly "armed with nothing to serve".
def Laws.gate_refuses_exactly_the_armed_empty_hand(armed, playable):
  match armed playable:
    case True{} True{}:
      {==}
    case True{} False{}:
      {==}
    case False{} True{}:
      {==}
    case False{} False{}:
      {==}


# ===========================================================================
# LAW FAMILY 9 -- THE WARM-BATCH PLAN (see LAWS.bend family 9)
#
# `warm_batch_plan` is total over one Bool binder, so every law below closes
# on two rows by computation: both sides reduce to the same literal. The split
# is written because `Bool.and` / `Bool.not` whose argument is still symbolic
# does not reduce — the kernel needs the binder to be a constructor first.
# ===========================================================================

# A frozen platform claims nothing.
def Laws.a_frozen_platform_is_never_claimed_as_warmed(gated):
  match gated:
    case True{}:
      {==}
    case False{}:
      {==}

# An open platform claims everything.
def Laws.an_open_platform_is_always_claimed(gated):
  match gated:
    case True{}:
      {==}
    case False{}:
      {==}

# The plan claims exactly what it did not skip.
def Laws.a_warm_plan_claims_exactly_the_rows_it_did_not_skip(gated):
  match gated:
    case True{}:
      {==}
    case False{}:
      {==}

# A frozen platform never starts a YouTube warm.
def Laws.a_frozen_platform_never_starts_a_youtube_warm(gated):
  match gated:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 7 -- A STALLED PULL CANNOT OWN THE ONLY WORKER
# ===========================================================================

# The pull is dead exactly when the window delivered less than the floor.
def Laws.an_under_floor_pull_is_dead(under):
  match under:
    case True{}:
      {==}
    case False{}:
      {==}

# A pull that delivered the floor is alive (the boundary is on the healthy side).
def Laws.a_pull_at_the_floor_is_alive(under):
  match under:
    case True{}:
      {==}
    case False{}:
      {==}

# At the threshold the row is parked.
def Laws.a_stall_at_the_threshold_parks_the_row(surplus):
  match surplus:
    case True{}:
      {==}
    case False{}:
      {==}

# Below the threshold the row backs off instead.
def Laws.a_stall_below_the_threshold_backs_off(surplus):
  match surplus:
    case True{}:
      {==}
    case False{}:
      {==}

# A stall never ends the row.
def Laws.a_stall_never_ends_the_row(at_limit):
  match at_limit:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 10 -- A DISCOVERED PLATFORM MUST BE REACHABLE
# ===========================================================================

# The declared branch keeps `keeps_declared` true, so the conjunction's second
# argument is a literal `False{}` and reduces; the undeclared branch has the
# conjunction's FIRST argument literal instead. Splitting the binder is what
# gives the kernel a literal on one side either way.
def Laws.a_declared_slug_is_never_replaced(declared, discovered):
  match declared:
    case True{}:
      {==}
    case False{}:
      {==}

# With a declared slug both sides are `True{}`; without one both are
# `discovered`, because `records` is that very binder and `Bool.or(False{}, _)`
# reduces to it.
def Laws.the_recorded_slug_is_the_declared_or_the_discovered(declared, discovered):
  match declared:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 11 -- A QUANTISED SNAPSHOT IS SCORED ONLY WITH BOTH ITS HALVES
# ===========================================================================

# Bare unfolding: both sides are `and(scales, and(ids, matrix))`, so with a
# missing scale each reduces to `False{}` and with a present one each reduces to
# the same term over `ids`/`matrix`. Binders are matched in DECLARATION order --
# `matrix` before `scales` -- because bend refuses a match on a binder that is
# earlier than one already matched ("'matrix' can't be matched in this position",
# measured on 2.0.39).
def Laws.no_part_of_a_quantised_snapshot_is_optional(ids, matrix, scales):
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

# ===========================================================================
# LAW FAMILY 11 -- THE PLAN'S INPUT IS THE PAGE THE GRID SERVES
# ===========================================================================
# Every law of this family is an EQUALITY of two `Bool` expressions, so the
# kernel discharges each by normalization: after the case split the two sides are
# the same term. Splits are only where a `match` sits on the LEFT (bend cannot
# see through an open `match`), never over a flag that only appears as an
# argument to an already-normalizing def.

# `window_keeps(dated, in_window)` normalizes to `in_window` under a date and to
# `True{}` without one; `or(not(dated), in_window)` normalizes to the same term,
# so the split on `dated` closes both sides.
def Laws.the_page_window_keeps_a_dated_row_exactly_inside_it(dated, in_window):
  match dated:
    case True{}:
      {==}
    case False{}:
      {==}

# The left side is `row_kept`, whose `match` is on `in_index` and then
# `in_saved`; when ANY source holds the row both sides reduce to
# `window_keeps(dated, in_window)` (the `or` collapses to `True{}` and the `and`
# to its second argument), and when neither holds it both sides reduce to
# `False{}` (the `and` matches its `False{}` first argument). `dated` and
# `in_window` need no split: they occur unmodified on both sides.
def Laws.the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it(in_index, in_saved, dated, in_window):
  match in_index:
    case True{}:
      {==}
    case False{}:
      match in_saved:
        case True{}:
          {==}
        case False{}:
          {==}

# `channel_pending` matches `forced`: under `True{}` both sides are `True{}`, and
# under `False{}` both sides are `Bool.not(fresh)`.
def Laws.a_channel_is_pending_until_its_attempt_is_fresh(forced, fresh):
  match forced:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 12 -- THE WARM FRESHNESS DECISION AND THE VOD PLAYLIST
# ===========================================================================
# Every law here is an equality of two `Bool` expressions over at most two Bool
# binders, so each closes by splitting the binders and letting the kernel
# normalize both sides: `done_decision` is a nested `match` on the binders
# themselves (bend cannot scrutinise a computed scrutinee, so it must be written
# that way in LAWS.bend too).

# `is_skip(done_decision(h, p))` is `True{}` only on the (True, True) branch,
# which is exactly `and(h, p)`.
def Laws.a_done_row_is_skipped_exactly_when_both_halves_are_on_disk(head_on_disk, playlist_on_disk):
  match head_on_disk:
    case True{}:
      match playlist_on_disk:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      {==}

# `is_warm` is the complement inside the decision, so its conjunction with
# `and(h, p)` is `False{}` on every branch.
def Laws.a_done_row_with_a_missing_half_is_never_skipped(head_on_disk, playlist_on_disk):
  match head_on_disk:
    case True{}:
      match playlist_on_disk:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      {==}

# The two accessors never agree on one outcome.
def Laws.the_done_decision_is_exactly_one_outcome(head_on_disk, playlist_on_disk):
  match head_on_disk:
    case True{}:
      match playlist_on_disk:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      {==}

# `or` normalizes to its first `True{}` and to its second argument otherwise;
# the right side is the same term.
def Laws.a_vod_playlist_is_stored_exactly_when_the_caller_knows_it_is_a_vod(allow_open, has_endlist):
  match allow_open:
    case True{}:
      {==}
    case False{}:
      {==}

# With `allow_open = False{}` the store reduces to `has_endlist`, whose
# conjunction with `not(has_endlist)` is `False{}`.
def Laws.the_default_path_never_stores_a_live_shaped_playlist(has_endlist):
  match has_endlist:
    case True{}:
      {==}
    case False{}:
      {==}

# A relative-range body is refused: the conjunction keeps the `not(relative_range)`
# half, so the left side is `False{}` for every value of both binders. Both
# binders are eliminated (the kernel does not reduce `and` under a free one).
def Laws.a_relative_byterange_playlist_is_never_windowed(long_enough, relative_range):
  match long_enough:
    case True{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}

# `and(long_enough, not(relative_range))` IS the right side; the case split makes
# both sides the same term for every pair.
def Laws.the_window_decision_is_the_length_without_a_relative_range(long_enough, relative_range):
  match long_enough:
    case True{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match relative_range:
        case True{}:
          {==}
        case False{}:
          {==}

# With `starts_after = True{}` the serving value is `False{}`, and the left side
# is `False{}` whatever `covers` is.
def Laws.a_window_never_serves_a_position_it_starts_after(starts_after, covers):
  match starts_after:
    case True{}:
      match covers:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match covers:
        case True{}:
          {==}
        case False{}:
          {==}

# `serves` IS `and(not(starts_after), covers)`; both binders eliminated, both
# sides reduce to the same term.
def Laws.the_serving_decision_is_the_start_at_or_before_and_the_cover(starts_after, covers):
  match starts_after:
    case True{}:
      match covers:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match covers:
        case True{}:
          {==}
        case False{}:
          {==}

# ---- LAW FAMILY 14: THE WARM PLAN'S OUTCOME --------------------------------
#
# Three binders, so each proof eliminates all eight rows. `Bool.and`/`Bool.or`
# do not reduce under a free binder, so every row is discharged by `{==}`: both
# sides normalise to the same constructor tree at that row.

def Laws.an_expired_row_is_never_warmed(fresh, dead, expired):
  match fresh:
    case True{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}

def Laws.a_fresh_row_is_never_warmed_again(fresh, dead, expired):
  match fresh:
    case True{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}

def Laws.a_plan_row_is_never_warmed_and_skipped_or_deferred(fresh, dead, expired):
  match fresh:
    case True{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}

def Laws.the_plan_outcome_is_the_warm_row(fresh, dead, expired):
  match fresh:
    case True{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match dead:
        case True{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match expired:
            case True{}:
              {==}
            case False{}:
              {==}

# ---------------------------------------------------------------------------
# LAW FAMILY 15 -- which rows the warm leg may skip (see LAWS.bend)
#
# Each of these is an equality over Bool binders, so the kernel closes it by
# case-splitting and computing both sides. The DASH-only law is the one that
# carries the measured defect: `has_dash_pair` is the literal `True{}`, because
# that law only speaks about rows which HAVE a pair.
# ---------------------------------------------------------------------------

def Laws.a_dash_only_row_is_never_skipped(has_progressive, captured):
  match has_progressive:
    case True{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.a_captured_row_is_never_warmed(has_progressive, has_dash_pair):
  match has_progressive:
    case True{}:
      match has_dash_pair:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match has_dash_pair:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.a_row_with_no_source_is_always_skipped(captured):
  match captured:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.the_skip_decision_is_the_captured_or_unwarmable_row(has_progressive, has_dash_pair, captured):
  match has_progressive:
    case True{}:
      match has_dash_pair:
        case True{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match has_dash_pair:
        case True{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}

# ---------------------------------------------------------------------------
# LAW FAMILY 16 -- the clip warm leg (see LAWS.bend)
#
# Each is a decidable equality over three Bool binders, so the kernel closes it
# by case-splitting and reducing both sides to the same normal form.
# ---------------------------------------------------------------------------
def Laws.a_served_clip_row_is_never_skipped_uncaptured(captured):
  match captured:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.a_captured_clip_is_never_warmed(is_clip, is_served_platform):
  match is_clip:
    case True{}:
      match is_served_platform:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match is_served_platform:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.a_non_clip_row_never_enters_the_clip_leg(is_served_platform, captured):
  match is_served_platform:
    case True{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match captured:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.the_clip_decision_is_the_uncaptured_clip_on_a_served_platform(is_clip, is_served_platform, captured):
  match is_clip:
    case True{}:
      match is_served_platform:
        case True{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
    case False{}:
      match is_served_platform:
        case True{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match captured:
            case True{}:
              {==}
            case False{}:
              {==}

# ---------------------------------------------------------------------------
# LAW FAMILY 17 -- a clip is never "still recording" (see LAWS.bend)
#
# Each is a decidable equality over one or two Bool binders, so the proof is the
# row split: every case reduces to `{==}` on a literal.

def Laws.a_clip_is_never_still_recording(has_playlist):
  match has_playlist:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.a_playlistless_long_row_is_still_recording():
  {==}

def Laws.the_still_recording_decision_is_the_long_row_without_a_playlist(is_clip, has_playlist):
  match is_clip:
    case True{}:
      match has_playlist:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match has_playlist:
        case True{}:
          {==}
        case False{}:
          {==}

# ---------------------------------------------------------------------------
# LAW FAMILY 18 -- an interactive resolve never sleeps on a background budget
#
# See LAWS.bend. Each law is a decidable equality over one or two Bool binders.

def Laws.an_interactive_resolve_is_never_parked(budget_dry):
  match budget_dry:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.a_dry_budget_parks_background_work():
  {==}

def Laws.the_parking_decision_is_an_auto_request_with_a_dry_budget(is_user, budget_dry):
  match is_user:
    case True{}:
      match budget_dry:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match budget_dry:
        case True{}:
          {==}
        case False{}:
          {==}

# ---------------------------------------------------------------------------
# LAW FAMILY 19 -- emit order, and the partial-work verdict (see LAWS.bend)

def Laws.a_pending_earlier_chunk_holds_every_later_one():
  {==}

def Laws.a_chunk_whose_turn_has_come_is_emitted():
  {==}

def Laws.the_emit_decision_is_rows_and_no_waiting_chunk(has_rows, waiting):
  match has_rows:
    case True{}:
      match waiting:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match waiting:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.resumable_work_is_never_terminal():
  {==}

def Laws.work_with_nothing_to_resume_is_terminal():
  {==}

def Laws.the_terminal_verdict_is_the_absence_of_a_resume(is_resumable):
  match is_resumable:
    case True{}:
      {==}
    case False{}:
      {==}

# --- LAW FAMILY 20 -- a stated range is fetched as a range -------------------
#
# `fetch_honours_the_range` is a `Bool.pick` on the STATEMENT, so each proof
# case-splits the statement and then the free binder the other branch leaves
# untouched. The kernel computes both sides: no arithmetic is asserted here.

def Laws.a_stated_range_is_fetched_as_a_range(fetched_whole):
  match fetched_whole:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.a_segment_without_a_range_is_the_whole_body(used_range):
  match used_range:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.the_fetch_honours_exactly_what_was_stated(stated):
  match stated:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.a_kick_clip_is_warmed():
  {==}

def Laws.a_non_clip_row_never_enters_the_clip_leg_on_a_served_platform(served):
  match served:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.the_clip_warm_is_the_served_clip(is_clip, served):
  match is_clip:
    case True{}:
      match served:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match served:
        case True{}:
          {==}
        case False{}:
          {==}

# ---------------------------------------------------------------------------
# FAMILY 19 -- the hover warm covers every warmable row.
#
# `hover_warm_takes(can_head, is_row) = and(can_head, is_row)`, so each law is a
# finite Bool evaluation the kernel reduces outright. The three platform laws
# (youtube/twitch/kick) are deliberately the SAME proof shape: the defect was a
# platform WHITELIST, and what the laws pin is that the answer is the capability
# and the row, never the platform's name.
# ---------------------------------------------------------------------------

def Laws.a_youtube_row_is_warmed():
  {==}

def Laws.a_twitch_row_is_warmed():
  {==}

def Laws.a_kick_row_is_warmed():
  {==}

def Laws.the_hover_warm_never_fires_without_a_row(can_head):
  match can_head:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.the_hover_warm_is_the_capability_and_the_row(can_head, is_row):
  match can_head:
    case True{}:
      match is_row:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match is_row:
        case True{}:
          {==}
        case False{}:
          {==}

# --- the warm-to-cold handover (2026-11-15) -------------------------------

# Both measurements are bound, so each branch is a distinct case of the
# decision table and no branch can hide behind another.
def Laws.a_seek_inside_the_prefix_is_served_from_the_head():
  {==}

def Laws.a_seek_past_the_prefix_falls_through_to_cold(has_head):
  match has_head:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.the_head_leg_never_answers_without_bytes(in_prefix):
  match in_prefix:
    case True{}:
      {==}
    case False{}:
      {==}

# ===========================================================================
# LAW FAMILY 21 -- the warm tier's window. Every law is closed by `{==}`: each
# side of the equation reduces to the same normal form, so the proof is a
# reduction, not an appeal. The two `for`-quantified laws destructure the
# binder so each branch is a distinct row of the decision table.
# ===========================================================================

def Laws.every_row_is_warm_or_cold(has_bytes, in_prefix):
  match has_bytes:
    case True{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.no_row_is_both_warm_and_cold(has_bytes, in_prefix):
  match has_bytes:
    case True{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}
    case False{}:
      match in_prefix:
        case True{}:
          {==}
        case False{}:
          {==}

def Laws.a_row_without_bytes_is_never_warm(in_prefix):
  match in_prefix:
    case True{}:
      {==}
    case False{}:
      {==}

def Laws.inside_the_prefix_the_tier_answers_warm():
  {==}

def Laws.past_the_prefix_the_tier_answers_cold(has_bytes):
  match has_bytes:
    case True{}:
      {==}
    case False{}:
      {==}

# --- LAW FAMILY 21 -- adjacency is the media's, not a stored counter's ---------
# `admits` reduces to `SegPair.media_adj`, so each claim closes by reduction over
# the pair's own two fields. The nested match is on BOTH fields because a proof
# over a Data binder has to reach every constructor shape, and the negative
# control (NEGATIVE_ADJACENCY.bend) restates the same law with the mutant that
# admits on the counter -- it fails, which is what makes these non-vacuous.

def Laws.a_broken_counter_hides_a_real_neighbour():
  {==}

def Laws.a_consecutive_counter_is_not_an_admission():
  {==}

def Laws.the_admission_is_the_media_adjacency(p):
  match p:
    case Laws.SegPair{key_adj, media_adj}:
      match key_adj:
        case True{}:
          match media_adj:
            case True{}:
              {==}
            case False{}:
              {==}
        case False{}:
          match media_adj:
            case True{}:
              {==}
            case False{}:
              {==}
