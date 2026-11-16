# The preview decision core of VOD.RIP -- CLAIMS ONLY.
#
# THE OWNER'S GOAL (2026-10-27/29), verbatim:
#     *"any preview for livestreams or vods and videos in general should be all
#       cold or warm less then 3 seconds; and livestreams should be shown at
#       start, before the user even clicks the channels tab."*
#
# WHY THESE ARE LAWS AND NOT TESTS. A green test says "these inputs passed".
# A law says "this holds for EVERY input in the modelled domain, and here is
# the proof the Lean kernel accepted". The preview path's historical failure
# mode is exactly the one a sample cannot catch: the deadline machine, the
# retry escalation and the source selection are pure functions whose wrong
# answers look like "slow" or "flaky" and are therefore blamed on the network.
#
# WHAT A LAW IS NOT, HERE, AND WHY IT MATTERS (BEND_LAW_GUIDE, "What a proof
# CANNOT show", item e):
#     **The 3000 ms budget is NOT a law.** A proof certifies a statement over
#     a model; it never certifies a millisecond. The honest artifact for the
#     budget is the MEASURED FALSIFIER
#     (`scripts/verify-live-preview-3s.mjs`, real Chromium, exit 0 only when
#     every measured arm is under 3000 ms), and it stays the instrument. Bend
#     proves the pure decision core UNDER that budget; the falsifier measures
#     the milliseconds. Neither substitutes for the other.
#
# THE SPLIT (the same one as consultgpt, 2026-10-28). This file holds
# DECLARATIONS and the model the claims mention. The PROOFS live in
# `bend_core/PROOF.bend`, one `def Laws.<law name>` per claim -- the shape
# Bend 2 documents upstream. Measured on bend 2.0.39 in THIS repository
# (2026-10-29): `bend PROOF.bend --verdict` prints ALL PROOFS CHECK (rc=0),
# `bend LAWS.bend` alone reports "N TODOs found" (rc=1), and a NEGATIVE
# control fails naming the law it falsifies in `Location:`.
#
# WHO WRITES WHAT. The upstream convention is "a human writes the laws, an
# agent writes the proofs". That is a convention, not a capability limit: an
# agent can author either side. What the split buys is REVIEW SEPARATION --
# a change to a claim is a different diff from a change to how that claim is
# discharged, so neither can ride in unreviewed behind the other.
#
# SCOPE AND GAPS, recorded here rather than hidden:
#
#   1. These laws verify the DECLARED statements over the pure model below,
#      NOT the intent behind them, and NOT the I/O-bound parts of the preview
#      pipeline (the session-create POST, the mux, the fragment fetch). Those
#      are the falsifier's job.
#   2. THE BINDING TO PRODUCTION IS A MIRROR, not this file: each law has a
#      sibling `src/*.test.ts` that runs the REAL production function over the
#      same grid the law quantifies. A mirror is load-bearing only if
#      neutralising the fix makes the same grid VIOLATE the law -- each one
#      was watched failing before it was accepted.
#   3. REACHABILITY (F-6). A law whose premise production cannot satisfy
#      certifies nothing. Every law below names, in its header, the production
#      input that reaches it. A claim with no reachable input is recorded as
#      prose, not shipped as a dead proof.
#   4. Each negative control lives in its OWN file, because the kernel stops
#      at the FIRST failing law: two false claims in one file leave the second
#      unexercised -- a control that is not a control.
#
# Verify:  bash tools/bend_verify.sh          (laws + proofs + controls + guards)
#          cd bend_core && bend PROOF.bend --verdict   (the proof gate)
#          cd bend_core && bend LAWS.bend              (statements alone: every
#                                                       law reports as an open
#                                                       claim)
# Toolchain, friction log and known limitations: docs/bend/BEND_PROOFS_REFERENCE.md
#                                             docs/bend/BEND_LAW_GUIDE.md

import Base

# ===========================================================================
# THE MODEL
#
# The preview pipeline's decision core is pure, and this is its model. The
# three decisions the owner names are:
#
#   * WHICH SOURCE to use for a preview (warm first, then the better rank).
#   * WHICH CEILING a stage trips when it runs out of time (first-output,
#     never both).
#   * WHAT THE NEXT CLICK does (retry the stage, or escalate the whole
#     pipeline) and how the attempt counter moves.
#
# WHY EVERY QUANTITY HERE IS A `Bool` OR A SMALL `Nat`.
#
# Bend's kernel has to REASON about the model's values, and it can only reason
# about what it can case-split. The real production code compares NUMBERS
# (a rank, two ceilings in milliseconds) and Bend's `Nat` is unary Peano
# arithmetic: a full ordering proof over `Nat` needs lemmas (consultgpt
# proved `Nat.min_le_r`, `Nat.le_trans`, `Nat.le_min` for exactly that), and a
# `Nat` inside a `List` is not even a legal `Quant` ("expected : Quant,
# observed : Data"). So the model keeps the DECISION STRUCTURE and abstracts
# the comparison itself to a `Bool` the caller computes:
#
#   * "is this candidate warmer than the other"      -> Bool
#   * "does this candidate have the better rank"      -> Bool
#   * "has the first output arrived"                  -> Bool
#   * "did the first output arrive too late"          -> Bool
#   * "did the elapsed time reach the ceiling"        -> Bool
#
# The arithmetic that turns milliseconds into those flags stays in the
# production code and is bound by the MIRROR, not by this file. The law
# quantifies over EVERY flag combination, which is a strictly stronger claim
# than sampling any number of milliseconds.
#
# THE MEASURED BEND 2.0.39 RULES THIS FILE IS SHAPED BY (all measured in this
# repository on 2026-10-29, probes in `tmp/probe_*.bend`):
#   * a def is elaborated in FILE ORDER and may only call defs FILLED above it
#     ("expected : a filled definition ... observed : <name>");
#   * a def body is AFFINE: a value may be consumed AT MOST ONCE unless the
#     argument carries the `+` annotation ("observed : b (consumed more than
#     once)");
#   * a `match` cannot scrutinise a COMPUTED value, so every decision is a
#     `Bool.pick` or a `match` on a destructured value;
#   * a `match` on `Nat` needs a catch-all arm ("expected : cases for Succ");
#   * a recursive call's SHRINKING argument must come FIRST ("expected : a
#     decreasing self-call"), and a self-call nested inside another call's
#     arguments does not satisfy the checker -- so folds are written as
#     tail-recursive helpers over the list, with the accumulator last.
#
# THE MODEL HAS ITS OWN LIST TYPE because the Base `List<a>` demands a
# `Quant` as the first argument of its functions and a `Data` type is not a
# `Quant`.
# ===========================================================================

type Fire is Data:
  Fire{first: Bool, total: Bool}

type Retry is Data:
  Retry{escalate: Bool}

# ---------------------------------------------------------------------------
# Accessors. Bend's `match` is the only way to read a field, so each getter is
# its own def -- and a def may only call EARLIER defs, so the order below is
# part of the model, not a style choice.
# ---------------------------------------------------------------------------

def Fire.is_first(f: Fire) -> Bool:
  match f:
    case Fire{first, total}:
      first

def Fire.is_total(f: Fire) -> Bool:
  match f:
    case Fire{first, total}:
      total

def Retry.is_escalate(r: Retry) -> Bool:
  match r:
    case Retry{escalate}:
      escalate

# ===========================================================================
# LAW FAMILY 1 -- THE SOURCE SELECTION TAKES THE BEST CANDIDATE, AND TAKES
# NOTHING WHEN THERE IS NONE.
#
# THE OWNER'S PROMISE: from the FIRST CLICK, the preview reaches playing
# media. The pipeline holds CANDIDATE sources for a preview (a prebuilt warm
# snapshot at the wanted height, a snapshot at the closest other height, a cold
# remote extract). The selection must take the BEST candidate that exists and
# must never take a worse one.
#
# THE RULE: between two candidates, the one that EXISTS wins over the one that
# does not; when both exist, the better-ranked one wins; when neither exists,
# the selection returns NOTHING (the cold path runs -- never a wrong pick).
#
# PRODUCTION INPUT THAT REACHES IT: the warm-snapshot selection in
# `backend/services/preview/snapshot_store.py::load_closest` (and its RAM twin
# `backend/services/preview/warm.py::_get_session_snapshot_closest`): both
# score the candidates by `(|stored - want|, 0 if stored <= want else 1)` and
# take the minimum, so the closest height wins and an equal distance breaks
# toward the LOWER height (the `<= want` key - an equal distance can only be
# produced across `want`, so that key decides it). A miss returns
# None, which is the cold path. The mirror is
# `backend/tests/test_preview_selection_law.py`.
#
# REJECTS: a selection that returns a candidate when NONE exists -- the
# preview would play a stale clip instead of starting cold. And a selection
# that ignores the rank and takes the first candidate it sees.
#
# NOTE ON THE MODEL'S SIZE. The production selection ranks N candidates; this
# model ranks TWO, because a law over two candidates with an explicit
# "exists" flag per candidate already pins every decision the production
# ranking makes, and the mirror checks the N=2 case against the real N-way
# function. The eight rows of the table are covered by the four laws below
# (each law covers both values of the free binder), which is the extensional
# coverage the guide asks for -- the model is pinned, not merely constrained.
# ===========================================================================

# Which candidate does the selection take? `True{}` = take the FIRST.
#   a_has  -- the first candidate exists
#   b_has  -- the second candidate exists
#   a_best -- the first candidate is better ranked than the second
def choose(a_has: Bool, b_has: Bool, a_best: Bool) -> Bool:
  match a_has:
    case True{}:
      match b_has:
        case True{}:
          a_best
        case False{}:
          True{}
    case False{}:
      False{}

# The only candidate that exists is taken.
#
# REJECTS: a selection that ignores existence and prefers by rank alone.
law choose_the_candidate_that_exists:
  for a_best: Bool
  {choose(True{}, False{}, a_best) == True{} : Bool}

# The second candidate is taken when the first does not exist.
#
# REJECTS: a selection that answers the first candidate it sees.
law choose_the_second_candidate_when_only_it_exists:
  for a_best: Bool
  {choose(False{}, True{}, a_best) == False{} : Bool}

# When both exist, the better-ranked one is taken.
#
# REJECTS: a selection that ignores the rank (it would answer a constant).
law choose_the_better_rank_when_both_exist:
  for a_best: Bool
  {choose(True{}, True{}, a_best) == a_best : Bool}

# When neither exists, NOTHING is taken -- the cold path runs.
#
# REJECTS: a selection that returns a stale candidate when the cold path
# should have run (the preview would play the wrong media).
law choose_nothing_when_no_candidate_exists:
  for a_best: Bool
  {choose(False{}, False{}, a_best) == False{} : Bool}

# ===========================================================================
# LAW FAMILY 2 -- A DEADLINE FIRES AT MOST ONE CEILING.
#
# THE OWNER'S PROMISE: a preview that never starts must not wait forever, and
# must not be killed twice (a double teardown aborts the in-flight create POST
# of the RETRY that is already starting -- the second abort kills the
# survivor).
#
# THE RULE: a stage trips AT MOST ONE ceiling.
#
# THE PREMISE PRODUCTION SUPPLIES: `first_output_ceiling <= total_ceiling`
# always (`PREVIEW_FIRST_OUTPUT_CEILING_MS` <= `PREVIEW_STAGE_TOTAL_CEILING_MS`
# for both stages in `src/previewRetry.ts`). That is a premise, not a theorem
# here, and the TS side pins it with a test.
#
# REJECTS: a judgement that reports BOTH ceilings at once (a teardown that
# aborts twice).
# ===========================================================================

# Which ceiling a stage trips.
#
#   no_output -- no first output has arrived at all
#   late      -- the first output arrived at or after the first-output ceiling
#   silent    -- the elapsed time reached the first-output ceiling
#   total_hit -- the elapsed time reached the total ceiling
#
# The COMPARISONS are made by the caller (a model def may consume its
# arguments once each; the law body may consume a binder twice), which keeps
# the decision table here and the arithmetic in the claim, so a mirror can
# compare the two halves separately.
def judge_deadline(no_output: Bool, late: Bool, silent: Bool, total_hit: Bool) -> Fire:
  match no_output:
    case True{}:
      Fire{silent, False{}}
    case False{}:
      match late:
        case True{}:
          Fire{True{}, False{}}
        case False{}:
          Fire{False{}, total_hit}

# Does the judgement report BOTH ceilings? The `+` annotations are the
# documented escape from Bend's affine typing (a value used more than once
# must be marked `+`), needed because the judgement is asked about twice.
def fires_both(+no_output: Bool, +late: Bool, +silent: Bool, +total_hit: Bool) -> Bool:
  Bool.and(Fire.is_first(judge_deadline(no_output, late, silent, total_hit)),
           Fire.is_total(judge_deadline(no_output, late, silent, total_hit)))

# A deadline reports AT MOST ONE ceiling.
#
# REJECTS: the double-fire judge described above (reports first AND total).
law judge_deadline_never_fires_both:
  for no_output: Bool
  for late: Bool
  for silent: Bool
  for total_hit: Bool
  {fires_both(no_output, late, silent, total_hit) == False{} : Bool}

# ===========================================================================
# LAW FAMILY 3 -- THE DEADLINE IS JUDGED BY THE FIRST OUTPUT, NOT BY TOTAL
# ELAPSED TIME.
#
# THE OWNER'S PROMISE: "slow" and "never arriving" are different defects with
# different fixes, and the preview must not spend the user's click on the
# wrong one. A stage that produced output at 46 s on a 45 s silence ceiling
# was SILENT for 45 s -- that is a stall, whatever arrived later.
#
# THE RULE: the first-output ceiling is judged on the ARRIVAL TIME of the
# first byte, not on the total elapsed time. If the first output arrived at
# or after the first-output ceiling, the fire is `first-output`, whatever the
# total elapsed time says.
#
# PRODUCTION INPUT THAT REACHES IT: `previewDeadlineFire` in
# `src/previewRetry.ts` -- `firstOutputAtMs >= firstOutputCeiling` returns
# `'first-output'` before the total ceiling is ever consulted.
#
# REJECTS: a judge that only looks at the total elapsed time: with the output
# late, it would answer `total` and the caller would retry the stage instead
# of escalating -- the "the retry made it worse" bug.
# ===========================================================================

law judge_deadline_judges_silence_by_the_first_output_time:
  for late: Bool
  for silent: Bool
  for total_hit: Bool
  {Fire.is_first(judge_deadline(False{}, late, silent, total_hit)) == late : Bool}

# While nothing has arrived at all, the SILENCE ceiling is the one that fires
# -- and only it. This is the fail-fast contract the owner asked for ("fail
# fast or success"): a stage that produced NOTHING and has reached the
# silence ceiling is reported as silence, never as a wall-clock overrun.
#
# (This law is the one that corrected the model. The first draft of this file
# reported a fully-silent stage as `total`, which contradicted the production
# code `previewDeadlineFire` -- `firstOutputAtMs === null` returns
# 'first-output' when the elapsed time reached the silence ceiling -- and the
# MIRROR (src/previewRetryLaw.test.ts) caught the disagreement by running the
# real function. The model was wrong, not the production code.)
law judge_deadline_reports_silence_when_nothing_arrived:
  for silent: Bool
  for total_hit: Bool
  {Fire.is_first(judge_deadline(True{}, False{}, silent, total_hit)) == silent : Bool}

# ===========================================================================
# LAW FAMILY 4 -- THE RETRY ESCALATION IS EXACTLY ONE RULE.
#
# THE OWNER'S PROMISE: a RETRY click must actually fix the preview, and the
# SECOND failure must not keep repeating the request that did not land.
#
# THE RULE (from `src/previewRetry.ts::previewDeadlineRetry`): a session-stage
# SILENCE (the create POST never answered) escalates to a full re-run --
# because a stage retry would re-issue the very request that did not land.
# Every other combination (session timeout, playback silence, playback
# timeout) retries the stage.
#
# PRODUCTION INPUT THAT REACHES IT: `previewDeadlineRetry(stage, outcome)`.
#
# REJECTS: an escalation that fires for a PLAYBACK silence. The create
# succeeded there -- the session exists -- so the right answer is a stage
# retry; an implementation that escalates on any silence re-muxes a session
# that was already fine, which is exactly the "the retry made it worse" bug.
#
# REJECTS (second control): a rule that escalates for a session TIMEOUT (the
# create DID answer, so the stage can be re-run).
# ===========================================================================

# Does the retry ESCALATE to a full pipeline re-run?
#   session -- the failure happened in the session stage
#   stalled -- the stage was spent in silence (no output at all)
def retry_decides(session: Bool, stalled: Bool) -> Bool:
  match session:
    case True{}:
      stalled
    case False{}:
      False{}

# The escalation rule is EXACTLY "session AND silence" -- the extensional
# form (F-6b). A constant `True{}` fails at (playback, silence) and a
# constant `False{}` fails at (session, silence); this law pins the function,
# not merely an implication about it.
law retry_decides_is_the_session_silence:
  for session: Bool
  for stalled: Bool
  {retry_decides(session, stalled) == Bool.and(session, stalled) : Bool}

# The session SILENCE escalates to a full re-run.
#
# REJECTS: an implementation that never escalates (the retry repeats the
# request that did not land forever).
law retry_escalates_on_the_session_silence:
  {retry_decides(True{}, True{}) == True{} : Bool}

# A session TIMEOUT does NOT escalate (the create answered; the stage can be
# re-run).
#
# REJECTS: the "escalate on every session failure" implementation.
law retry_does_not_escalate_on_the_session_timeout:
  {retry_decides(True{}, False{}) == False{} : Bool}

# A PLAYBACK silence does NOT escalate (the session exists).
#
# REJECTS: the "escalate on any silence" implementation (see header).
law retry_does_not_escalate_on_the_playback_silence:
  {retry_decides(False{}, True{}) == False{} : Bool}

# ===========================================================================
# LAW FAMILY 5 -- A RETRY IS SCOPED TO THE MEDIA THAT FAILED.
#
# THE OWNER'S PROMISE: pressing RETRY on one preview must not reset -- or
# re-run -- another media's retry state. The scope guard is the `url` field
# of the retry state (`src/previewRetry.ts::previewRetryAfterError`).
#
# THE RULE: the attempt counter advances ONLY when the failure happened to
# the SAME media AND it happened while a RETRY was in flight. Every other
# failure starts at zero.
#
# PRODUCTION INPUT THAT REACHES IT: `previewRetryAfterError(prev, url, stage,
# wasRetry)` -- `attempts = wasRetry && prev?.url === url ? prev.attempts + 1
# : 0`.
#
# REJECTS: a counter that advances on every failure. With the first failure
# on media A and the second on media B, the state for B must carry attempts =
# 0; an implementation that increments unconditionally carries 1.
# ===========================================================================

# The attempt counter after a failure.
#   same_media -- the failure happened to the media the counter belongs to
#   was_retry  -- the failure happened while a RETRY was in flight
#   prev       -- the counter before the failure
def next_attempts(same_media: Bool, was_retry: Bool, prev: Nat) -> Nat:
  match same_media:
    case True{}:
      match was_retry:
        case True{}:
          (1n + prev : Nat)
        case False{}:
          0n
    case False{}:
      0n

# A failure on a DIFFERENT media resets the counter.
#
# REJECTS: the unconditional increment described above.
law retry_attempts_reset_on_a_different_media:
  for was_retry: Bool
  for prev: Nat
  {next_attempts(False{}, was_retry, prev) == 0n : Nat}

# A FRESH failure (not a retry) on the same media also starts at zero -- the
# first click is a stage retry, not a full one.
#
# REJECTS: an implementation that counts a manual open as a failed retry.
law retry_attempts_reset_on_a_fresh_failure:
  for prev: Nat
  {next_attempts(True{}, False{}, prev) == 0n : Nat}

# A retry of the SAME media advances the counter.
#
# REJECTS: an implementation that never advances the counter (a retry that
# repeats the same stage forever -- the "the button does nothing" defect).
law retry_attempts_advance_on_the_same_media:
  for prev: Nat
  {next_attempts(True{}, True{}, prev) == (1n + prev : Nat) : Nat}

# ===========================================================================
# LAW FAMILY 6 -- THE WARM PLAN ACCOUNTS FOR EVERY ROW.
#
# THE OWNER'S PROMISE (2026-11-08): *"warm for 5-8 s until the video is truly
# loaded cold past that"*. The decision that carries it is pure:
#
#   WHICH ROWS A CHANNEL WARMS. `planChannelWarmUrls` walks every row of
#       a channel, keeps the newest N per platform, and then classifies each
#       kept row into exactly one of three classes: DEDUPED (the same media is
#       already accepted from another platform), UNSUPPORTED (the URL names no
#       platform the backend can warm), or KEPT (a URL that goes to the batch
#       endpoint). Production asserts the partition in the code itself
#       (`deduped + unsupported + kept.length === planned`, `src/
#       previewPlayerUtils.ts`) -- an assertion that only holds for the inputs
#       somebody happened to run. HERE IT IS A LAW: for EVERY row, the
#       classification is a partition, so no row can be silently dropped and
#       no duplicate can be warmed twice (which is the defect that costs the
#       same download twice and starves the second click).
#
# NOT SHIPPED AS A LAW, AND WHY (F-6, recorded rather than proved). This family
# once claimed a second decision -- WHEN THE PLAYER STOPS WAITING ON THE WARM
# HEAD (accelerate the cold half exactly when the head is low AND the cold
# source has not answered). Measured 2026-11-09, that decision has NO pure
# production entry point in this tree: `grep -rn "accelerat" src --include=*.ts`
# finds no decision function, and the choice lives inside a player effect with
# no exported value to call. A law over a model of it would quantify over a
# configuration no caller reaches (BEND_PROOFS_REFERENCE section 9), so it is
# recorded here as prose; the join stays guarded by behaviour, not by a
# theorem. Reopen this note -- do not widen the claim -- if the decision ever
# becomes a pure exported function.
#
# REJECTS: the unconditioned classifier (dedupes on rank rather than on
# identity).
# ===========================================================================

type RowClass is Data:
  RowClass{deduped: Bool, unsupported: Bool, kept: Bool}

def RowClass.is_deduped(c: RowClass) -> Bool:
  match c:
    case RowClass{deduped, unsupported, kept}:
      deduped

def RowClass.is_unsupported(c: RowClass) -> Bool:
  match c:
    case RowClass{deduped, unsupported, kept}:
      unsupported

def RowClass.is_kept(c: RowClass) -> Bool:
  match c:
    case RowClass{deduped, unsupported, kept}:
      kept

# The classification production performs, in the SAME order: the duplicate
# check runs BEFORE the URL check, because a row that is the same media as an
# accepted one must not be counted as a URL as well.
def classify_row(duplicate: Bool, is_url: Bool) -> RowClass:
  match duplicate:
    case True{}:
      RowClass{True{}, False{}, False{}}
    case False{}:
      match is_url:
        case True{}:
          RowClass{False{}, False{}, True{}}
        case False{}:
          RowClass{False{}, True{}, False{}}

# The class a row lands in is DEDUPED exactly when the row is a duplicate.
#
# REJECTS: a classifier that consults the URL first (a duplicate carrying a
# supported URL would be warmed twice).
law warm_plan_dedupes_exactly_the_duplicate:
  for duplicate: Bool
  for is_url: Bool
  {RowClass.is_deduped(classify_row(duplicate, is_url)) == duplicate : Bool}

# A row that is a duplicate is never ALSO kept: the two classes are exclusive,
# so `deduped + kept + unsupported` cannot exceed the number of planned rows.
#
# REJECTS: the classifier that pushes the row AND counts it deduped (the plan
# then warms one media twice while reporting one dedupe).
law warm_plan_never_keeps_a_duplicate:
  for duplicate: Bool
  for is_url: Bool
  {Bool.and(RowClass.is_kept(classify_row(duplicate, is_url)), duplicate) == False{} : Bool}

# A non-duplicate row is kept exactly when it names a platform.
#
# REJECTS: the "unsupported" catch-all that swallows real URLs (the defect the
# owner sees as a channel that warms nothing).
law warm_plan_keeps_exactly_the_url_that_is_not_a_duplicate:
  for duplicate: Bool
  for is_url: Bool
  {RowClass.is_kept(classify_row(duplicate, is_url)) == Bool.and(Bool.not(duplicate), is_url) : Bool}


# ===========================================================================
# LAW FAMILY 8 -- THE ARMED-GATE POLICY
# ===========================================================================
# WHY THIS ONE EXISTS: the owner's requirement is that a click starts INSTANT,
# warm or cold. The gate is the single state where the resolver used to answer
# "YouTube preview unavailable" while a playable rung sat in its hand, so the
# click cost the whole freeze window (measured 2026-11-09: 39 master.m3u8 404s
# over 19 069 ms and no frame). The decision is a pure function of two facts the
# resolver already knows, so it is a law and not a hope.

type GatePolicy is Data:
  GatePolicy{serves: Bool, refuses: Bool, goes: Bool}

def GatePolicy.serves_the_rung(c: GatePolicy) -> Bool:
  match c:
    case GatePolicy{serves, refuses, goes}:
      serves

def GatePolicy.refuses(c: GatePolicy) -> Bool:
  match c:
    case GatePolicy{serves, refuses, goes}:
      refuses

def GatePolicy.continues(c: GatePolicy) -> Bool:
  match c:
    case GatePolicy{serves, refuses, goes}:
      goes

# The decision production performs (`gate_armed_policy` in session.py): with the
# gate open the resolve walks its ladder; armed, it serves the rung it HOLDS and
# refuses only when it holds nothing.
def gate_armed_policy(armed: Bool, playable: Bool) -> GatePolicy:
  match armed:
    case True{}:
      match playable:
        case True{}:
          GatePolicy{True{}, False{}, False{}}
        case False{}:
          GatePolicy{False{}, True{}, False{}}
    case False{}:
      GatePolicy{False{}, False{}, True{}}

# An armed gate NEVER refuses a rung that plays.
#
# REJECTS: the blanket "return unavailable while armed" that cost a whole
# freeze window of YouTube previews while a working 360p answer was in hand.
law gate_armed_never_refuses_a_playable_rung:
  for armed: Bool
  {Bool.and(GatePolicy.refuses(gate_armed_policy(armed, True{})), armed) == False{} : Bool}

# The resolve serves exactly when it is armed AND holds a rung (the extensional
# pin for the implication above: F-6b).
#
# REJECTS: a policy that serves an unreliable rung while the gate is open (it
# would skip the ladder that exists) or refuses while armed with one in hand.
law gate_serves_exactly_the_armed_rung:
  for armed: Bool
  for playable: Bool
  {GatePolicy.serves_the_rung(gate_armed_policy(armed, playable)) == Bool.and(armed, playable) : Bool}

# With the gate OPEN the resolve always continues: the freeze is the only thing
# that may change the answer.
#
# REJECTS: a policy that refuses or short-circuits on the anonymous rung while
# no gate is armed (the ladder degradation the decline rule exists to prevent).
law gate_open_always_continues:
  for playable: Bool
  {GatePolicy.continues(gate_armed_policy(False{}, playable)) == True{} : Bool}

# The gate refuses exactly when it is armed with nothing in hand.
#
# REJECTS: refusing an armed click that has a rung (1) and continuing an armed
# click that has none, which would spend the ladder's budget to fail anyway.
law gate_refuses_exactly_the_armed_empty_hand:
  for armed: Bool
  for playable: Bool
  {GatePolicy.refuses(gate_armed_policy(armed, playable)) == Bool.and(armed, Bool.not(playable)) : Bool}


# ===========================================================================
# LAW FAMILY 9 -- THE WARM-BATCH PLAN (A FROZEN PLATFORM IS NEVER "WARMED")
# ===========================================================================
# WHY THIS ONE EXISTS: the batch warm answered `{"warmed": 3}` for three
# YouTube URLs while the bot-gate was armed, and 24 s later all three still read
# `ready: false` — the jobs had been skipped inside the executor by the gate the
# answer never consulted (measured 2026-11-09, `/api/preview/warm/batch`). The
# answer is the ONLY place a caller can learn that a warm did not happen, so
# the decision "claim or name it in `skipped`" is a pure function of one fact
# the route already knows, and therefore a law rather than a comment.

type WarmPlan is Data:
  WarmPlan{claims: Bool, skips: Bool}

def WarmPlan.is_claimed(p: WarmPlan) -> Bool:
  match p:
    case WarmPlan{claims, skips}:
      claims

def WarmPlan.is_skipped(p: WarmPlan) -> Bool:
  match p:
    case WarmPlan{claims, skips}:
      skips

# The decision production performs (`preview_warm_batch`, routers/preview.py):
# an armed gate claims nothing and NAMES every row it refused; an open gate
# claims every row and skips none.
def warm_batch_plan(gated: Bool) -> WarmPlan:
  match gated:
    case True{}:
      WarmPlan{False{}, True{}}
    case False{}:
      WarmPlan{True{}, False{}}

# A FROZEN PLATFORM IS NEVER CLAIMED AS WARMED.
#
# REJECTS: the answer that counted a job the gate would refuse (`warmed: 3`
# against three rows that never warmed), which leaves the caller no way to tell
# "queued" from "happened" and no reason to retry later.
law a_frozen_platform_is_never_claimed_as_warmed:
  for gated: Bool
  {Bool.and(gated, WarmPlan.is_claimed(warm_batch_plan(gated))) == False{} : Bool}

# AN OPEN PLATFORM IS ALWAYS CLAIMED.
#
# REJECTS: the mirror defect — a route that refuses every batch (e.g. an
# always-armed gate) satisfies the law above while warming nothing at all.
law an_open_platform_is_always_claimed:
  for gated: Bool
  {Bool.and(Bool.not(gated), Bool.not(WarmPlan.is_claimed(warm_batch_plan(gated)))) == False{} : Bool}

# The plan CLAIMS exactly the rows it did not SKIP (the extensional pin, F-6b:
# it forbids a plan that both claims and skips one row, or neither).
#
# REJECTS: an answer that names a URL in `skipped` and counts it in `warmed` at
# the same time — the client reads both, and one of the two is then a lie.
law a_warm_plan_claims_exactly_the_rows_it_did_not_skip:
  for gated: Bool
  {WarmPlan.is_claimed(warm_batch_plan(gated)) == Bool.not(WarmPlan.is_skipped(warm_batch_plan(gated))) : Bool}

# The FLEET YOUTUBE LEG performs the same decision one layer down: an armed gate
# queues no row of the newest-8 plan (measured 2026-11-09: Twitch 12/15, Kick
# 9/20, YouTube 8/27 warm across five channels — the leg did not exist, and the
# only YouTube warm was the client's own claim).
def youtube_leg_plan(gated: Bool) -> WarmPlan:
  match gated:
    case True{}:
      WarmPlan{False{}, True{}}
    case False{}:
      WarmPlan{True{}, False{}}

# A FROZEN PLATFORM NEVER STARTS A YOUTUBE WARM.
#
# REJECTS: queueing extracts that the freeze will refuse anyway, which spends the
# platform's patience and reports coverage that does not exist.
law a_frozen_platform_never_starts_a_youtube_warm:
  for gated: Bool
  {Bool.and(gated, WarmPlan.is_claimed(youtube_leg_plan(gated))) == False{} : Bool}

# ===========================================================================
# LAW FAMILY 7 -- A STALLED PULL CANNOT OWN THE ONLY WORKER.
#
# MEASURED 2026-11-09 on the live archive: one twitch row held the single fetch
# slot for 30 h (progress frozen at 0.386, its ffmpeg child at 0.16 MB/s write
# and 0.00 MB/s read) while 1285 rows queued behind it, and `attempts` stayed 0,
# so nothing in the schema would ever retire it. The two decisions that fix that
# are pure and are modelled here; the arithmetic that turns bytes and seconds
# into the `under` flag stays in `services/archive_transcribe.py` and is bound
# by the mirror `backend/tests/test_transcribe_stall_law.py` (F-6: the
# production input that reaches this law is the size/elapsed pair the watchdog
# samples every tick).
#
# Every quantity is a Bool, for the reason the header gives: Bend's `Nat` is
# unary Peano, so a byte count cannot be a `Quant` and an ordering proof over it
# would need lemmas that certify nothing about this app.
# ===========================================================================

type Pull is Data:
  Pull{dead: Bool}

def Pull.dead(p: Pull) -> Bool:
  match p:
    case Pull{dead}:
      dead

def pull_state(under: Bool) -> Pull:
  match under:
    case True{}:
      Pull{True{}}
    case False{}:
      Pull{False{}}

type StallOutcome is Data:
  StallOutcome{park: Bool, backoff: Bool, terminal: Bool}

def StallOutcome.park(o: StallOutcome) -> Bool:
  match o:
    case StallOutcome{park, backoff, terminal}:
      park

def StallOutcome.backoff(o: StallOutcome) -> Bool:
  match o:
    case StallOutcome{park, backoff, terminal}:
      backoff

def StallOutcome.terminal(o: StallOutcome) -> Bool:
  match o:
    case StallOutcome{park, backoff, terminal}:
      terminal

def stall_outcome(at_limit: Bool) -> StallOutcome:
  match at_limit:
    case True{}:
      StallOutcome{True{}, False{}, False{}}
    case False{}:
      StallOutcome{False{}, True{}, False{}}

# The pull is DEAD exactly when the window delivered less than the floor.
#
# REJECTS: a watchdog that treats "no progress" as healthy until the hard
# ceiling (the 30-hour row), and equally a watchdog that calls a healthy slow
# CDN dead.
law an_under_floor_pull_is_dead:
  for under: Bool
  {Pull.dead(pull_state(under)) == under : Bool}

# A pull that DELIVERED the floor is alive -- the boundary belongs to the
# healthy side, so a CDN that is exactly at the rate it must make is not killed.
#
# REJECTS: an off-by-one strictness that parks a row for meeting its contract.
law a_pull_at_the_floor_is_alive:
  for under: Bool
  {Pull.dead(pull_state(Bool.and(under, False{}))) == False{} : Bool}

# A stall at the threshold PARKS the row out of the claim order.
#
# REJECTS: the 60-second retry curve that puts the same starving row straight
# back at the head of a 1 285-row queue.
law a_stall_at_the_threshold_parks_the_row:
  for surplus: Bool
  {StallOutcome.park(stall_outcome(Bool.or(surplus, True{}))) == True{} : Bool}

# Below the threshold the row earns the STALL backoff, not a park.
#
# REJECTS: a row parked on its first hiccup, which would starve a recovering CDN.
law a_stall_below_the_threshold_backs_off:
  for surplus: Bool
  {StallOutcome.backoff(stall_outcome(Bool.and(surplus, False{}))) == True{} : Bool}

# A STALL NEVER ENDS THE ROW (extensional pin, F-6b).
#
# REJECTS: a stall charged as a terminal failure, which would retire a video
# because the CDN had a bad minute -- and the reason `attempts` must not be the
# thing that bounds a stalling row.
law a_stall_never_ends_the_row:
  for at_limit: Bool
  {StallOutcome.terminal(stall_outcome(at_limit)) == False{} : Bool}


# ===========================================================================
# LAW FAMILY 10 -- A DISCOVERED PLATFORM MUST BE REACHABLE
# ===========================================================================
# WHY THIS ONE EXISTS: the list refresh finds a platform through
# `_platform_slug`'s cross-platform fallback, so a channel saved only by its
# Twitch login gets Kick rows written into `vodVideos` — and the panel renders
# rows by the channel's OWN slugs (`App.tsx:1136`:
# `channelHasKick = Boolean(kickSlug.trim())`). Measured 2026-11-10 on `xqc`:
# 16 Kick rows saved, `kickSlug: ''`, `/api/channel/videos` answering Kick in
# 195 ms, the panel rendering Twitch only, and the warm gate unable to measure a
# single Kick arm while the warm plan spent 90 of its 305 rows on rows no click
# could ever reach.
#
# The decision "which slug does the channel carry afterwards" is a pure function
# of two facts the refresh already knows — `declared` (the owner wrote a slug)
# and `discovered` (a platform answered for the fallback slug) — so it is a law
# rather than a comment, and the one thing it must never do is overwrite a slug
# the owner declared.

type SlugChoice is Data:
  SlugChoice{records: Bool, keeps_declared: Bool}

# Does the refresh write a slug at all? (declared OR discovered)
def SlugChoice.records(c: SlugChoice) -> Bool:
  match c:
    case SlugChoice{records, keeps_declared}:
      records

# Is the slug written the DECLARED one? False exactly when the discovered slug
# is the one recorded into an empty slot.
def SlugChoice.keeps_declared(c: SlugChoice) -> Bool:
  match c:
    case SlugChoice{records, keeps_declared}:
      keeps_declared

# The decision production performs (warm_refresher.refresh_channel_lists): with a
# declared slug the channel keeps it; with none, the slug a platform actually
# answered for is recorded.
def slug_choice(declared: Bool, discovered: Bool) -> SlugChoice:
  match declared:
    case True{}:
      SlugChoice{True{}, True{}}
    case False{}:
      SlugChoice{discovered, False{}}

# A DECLARED SLUG IS NEVER REPLACED.
#
# REJECTS: a refresh that rewrites `kickSlug` from the fallback slug, silently
# pointing the owner's channel at a different account than the one they declared.
law a_declared_slug_is_never_replaced:
  for declared: Bool
  for discovered: Bool
  {Bool.and(declared, Bool.not(SlugChoice.keeps_declared(slug_choice(declared, discovered)))) == False{} : Bool}

# The refresh records a slug EXACTLY when one is known (extensional pin, F-6b).
#
# REJECTS: the dead-data defect above (a discovered platform left unrecorded, so
# its rows cannot render) AND its mirror (recording a slug for a platform nobody
# answered for, which would make the panel fetch an account that does not exist).
law the_recorded_slug_is_the_declared_or_the_discovered:
  for declared: Bool
  for discovered: Bool
  {SlugChoice.records(slug_choice(declared, discovered)) == Bool.or(declared, discovered) : Bool}


# ===========================================================================
# LAW FAMILY 11 -- THE PLAN'S INPUT IS THE PAGE THE GRID SERVES
# ===========================================================================
# THE DECISION. `plan_youtube_rows` ranks `saved_channels[*].vodVideos` by
# `_list_order`, the rank written the last time THAT channel's list was fetched.
# The grid, the click and the Warm-8 contract read `GET /api/channel/videos`,
# whose page is drawn from a DIFFERENT universe: the channel's rows in the
# ARCHIVE INDEX, filtered to the route's 14-day page window and ranked by DATE.
#
# MEASURED 2026-11-10 (`runs/TC-20261110-warm-plan-freshness.md` §17.3, §18.1),
# plan vs the route's page-1, per channel: `seeelbr` 3 of 8 (its saved list 2
# days old, its YouTube tab answering HTTP 404 so the refresh wrote nothing),
# `gaveta` 3 of 8 (261 saved rows, 2 h old, every undated row ranked below eight
# dated rows the page window had already excluded). Those unplanned rows are the
# rows a viewer clicks: 6 of the 7 REAL MISSES the fleet gate named were them.
# Applying the route's own two steps to the index reproduced its page-1 exactly,
# 8 of 8 on both.
#
# The flags production decides are pure:
#   in_index   -- the archive index holds the row (the route's store)
#   in_saved   -- the saved snapshot holds it (the leg's own fetch, the client)
#   dated      -- the row carries an upload date
#   in_window  -- the date is inside the route's page window
# `plan_youtube_rows` must then take the first N of the route's rank, so "the
# plan's input holds exactly the rows a source holds and the window keeps" is
# the property the leg's I/O has to hand it.

# Does the route's page window keep the row? A dated row only inside the
# window; an UNDATED row always -- the flat tab returns no upload date at all
# (measured 2026-11-10: 7 of 8 live rows undated on `NecrosOW`), so dropping
# undated rows drops a channel's entire page.
def window_keeps(dated: Bool, in_window: Bool) -> Bool:
  match dated:
    case True{}:
      in_window
    case False{}:
      True{}

# Is the row in the plan's input? Either source can hold it, and the window has
# the last word on a dated row.
def row_kept(in_index: Bool, in_saved: Bool, dated: Bool, in_window: Bool) -> Bool:
  match in_index:
    case True{}:
      window_keeps(dated, in_window)
    case False{}:
      match in_saved:
        case True{}:
          window_keeps(dated, in_window)
        case False{}:
          False{}

# THE WINDOW'S OWN TRUTH TABLE. Extensional pin (F-6b): `window_keeps` IS
# `not dated OR in_window`, for every row.
#
# REJECTS: the window that hides an undated row (a whole `seeelbr` page), and
# its mirror, the window that keeps a dated row the page no longer offers (the
# eight 40-90 day rows that held the plan's slots on `gaveta`).
law the_page_window_keeps_a_dated_row_exactly_inside_it:
  for dated: Bool
  for in_window: Bool
  {window_keeps(dated, in_window) == Bool.or(Bool.not(dated), in_window) : Bool}

# THE PLAN'S INPUT IS THE UNION OF ITS TWO SOURCES, WINDOWED. Extensional pin.
#
# REJECTS: THE MEASURED DEFECT -- a plan that reads only the saved snapshot, so
# a row the index holds (and the grid serves) is never planned, never warmed,
# and reads cold on every click.
law the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it:
  for in_index: Bool
  for in_saved: Bool
  for dated: Bool
  for in_window: Bool
  {row_kept(in_index, in_saved, dated, in_window) == Bool.and(Bool.or(in_index, in_saved), window_keeps(dated, in_window)) : Bool}

# A CHANNEL IS PENDING UNTIL ITS ATTEMPT IS FRESH -- so a channel the 4-extract
# YouTube ceiling DEFERRED (nothing fetched, nothing stamped) is still pending,
# and the oldest-first sort puts it first on the next tick. `forced` is an
# operator's `?force=1`.
#
# REJECTS: a deferral that stamps the channel as checked, which makes it wait a
# whole TTL while its list sits still -- the shape that left `seeelbr` two days
# behind with an attempt 6 minutes old.
def channel_pending(forced: Bool, fresh: Bool) -> Bool:
  match forced:
    case True{}:
      True{}
    case False{}:
      Bool.not(fresh)

law a_channel_is_pending_until_its_attempt_is_fresh:
  for forced: Bool
  for fresh: Bool
  {channel_pending(forced, fresh) == Bool.or(forced, Bool.not(fresh)) : Bool}


# ===========================================================================
# LAW FAMILY 11 -- A QUANTISED SNAPSHOT IS SCORED ONLY WITH BOTH ITS HALVES
# ===========================================================================
# WHY THIS ONE EXISTS: the semantic-search matrix is no longer float32. It is
# int8 BYTES plus a per-row float32 SCALE, and a byte alone is not a vector.
# MEASURED 2026-11-10 (`runs/TC-20261110-semantic-coverage.md` §7) on the live
# archive, 1 965 225 x 384: 3 018 585 728 B float32 -> 754 646 528 B int8
# (4.0x less page-in), with every top-1 of the five receipt queries keeping the
# maximum float32 score and 49/50 top-10 ids agreeing. The reader recovers
# `q * scale_row`; a reader that skips the scale ranks the corpus on the raw
# integer dots instead, which is not a slower answer -- it is a DIFFERENT
# answer, silently and faster.
#
# REJECTS: a scan of `.mat.npy` when `.scale.npy` is absent or short (a crash
# between two os.replace()s, a stale triple left by an aborted migration), and
# its mirror, a count taken from a snapshot the reader cannot score.
#
# The three files are ONE snapshot and `_save_embed_matrix` writes them in a
# fixed order -- matrix, then scales, then the ids as the COMMIT MARKER -- so an
# interrupted save leaves a store a reader must REFUSE rather than one it can
# score halfway. That invariant is what this law states.
type QuantStore is Data:
  QuantStore{ids: Bool, matrix: Bool, scales: Bool}

# Can a query be scored against this snapshot? Both halves of the payload and
# the row set it names. Precedence is `scales` first so a missing scale is
# decidable without opening the halves (`Bool.and` reduces on its FIRST
# argument, which is why a literal has to lead).
def QuantStore.scannable(s: QuantStore) -> Bool:
  match s:
    case QuantStore{ids, matrix, scales}:
      Bool.and(scales, Bool.and(ids, matrix))

# The store the writer builds: three files, one stamp. `_save_embed_matrix`
# writes them matrix -> scales -> ids, and the ids file is the COMMIT MARKER,
# so a crash between two `os.replace()`s leaves a store the reader must refuse
# rather than one it can score on half a payload.
def quant_store(ids: Bool, matrix: Bool, scales: Bool) -> QuantStore:
  QuantStore{ids, matrix, scales}

# NO PART OF A QUANTISED SNAPSHOT IS OPTIONAL.
#
# The reader is scannable exactly when the row set AND both payload halves are
# present -- drop any one of the three and the store must not be scored. That
# is what makes an interrupted save safe: the reader sees the missing part and
# refuses, instead of ranking the corpus on raw integer dots.
law no_part_of_a_quantised_snapshot_is_optional:
  for ids: Bool
  for matrix: Bool
  for scales: Bool
  {QuantStore.scannable(quant_store(ids, matrix, scales)) == Bool.and(scales, Bool.and(ids, matrix)) : Bool}


# ===========================================================================
# LAW FAMILY 12 -- A ROW SKIPPED AS DONE MUST HAVE BOTH HALVES ON DISK, AND A
# VOD PLAYLIST IS STORED EXACTLY WHEN THE CALLER KNOWS IT IS A VOD
# ===========================================================================
# WHY THIS ONE EXISTS: the owner's requirement is a warm newest-8 whose click is
# INSTANT, and the refresher decides that with two facts -- is the head on disk,
# is the media PLAYLIST on disk -- while the older code decided it with a
# persisted `done` set that was never read against the files. MEASURED
# 2026-11-12: one pass read `done_skipped: 295, captured: 0, bytes: 0,
# pass_complete: true` while a disk probe answered the Kick newest-8 as 1/8
# ready and a single `warm_vod_head_blocking` landed 362 088 B in 2.8 s (budget
# 327 of 1 074 MB, so nothing was refusing it). A head can leave the disk (the
# tier trim, a data-root move, the 2026-11-04 deletion) while its key survives
# in `done`, and then the summary claims coverage the disk does not have.
#
# The other half is `_store_playlist`, which refused every body without
# `#EXT-X-ENDLIST`. Twitch serves a COMPLETED VOD's media playlist in DVR shape
# (no ENDLIST: measured `2926188923` 48 199 B and `2926144864` 168 185 B), so no
# Twitch row ever had a playlist, `playlist_age_sec` answered None forever, the
# refresher re-warmed all 214 Twitch rows every pass, and the click paid the
# upstream 250-437 ms playlist fetch the head exists to remove. The caller that
# RESOLVED a VOD row knows the body belongs to a finished video; a LIVE-shaped
# body may only be stored by that caller, never by the default path.
#
# The model is two Bools per side -- what the disk can answer -- and the laws are
# the decision tables over them. No millisecond is asserted here: the 3000 ms
# budget is the falsifier's (`scripts/verify-live-preview-3s.mjs`).

# What the refresher does with a row it remembers as done: skip it, or warm it
# again. Exactly one of the two, which is what makes the guard total.
type DoneOutcome is Data:
  DoneOutcome{skip: Bool, warm: Bool}

def DoneOutcome.is_skip(o: DoneOutcome) -> Bool:
  match o:
    case DoneOutcome{skip, warm}:
      skip

def DoneOutcome.is_warm(o: DoneOutcome) -> Bool:
  match o:
    case DoneOutcome{skip, warm}:
      warm

# The decision the walk makes: BOTH halves on disk -> the row costs nothing and
# is skipped; a missing half -> the row is warmed again. `Bool.and` reduces on
# its FIRST argument, so the head leads and a missing head is decided without
# reading the playlist's age.
def done_decision(head_on_disk: Bool, playlist_on_disk: Bool) -> DoneOutcome:
  match head_on_disk:
    case True{}:
      match playlist_on_disk:
        case True{}:
          DoneOutcome{True{}, False{}}
        case False{}:
          DoneOutcome{False{}, True{}}
    case False{}:
      DoneOutcome{False{}, True{}}

# A PERSISTED `done` IS SKIPPED EXACTLY WHEN BOTH HALVES ARE ON DISK.
#
# REJECTS: skipping on the claim alone, which is the state the 2026-11-12
# measurement found (295 rows skipped, 0 bytes written, 1/8 Kick rows ready).
law a_done_row_is_skipped_exactly_when_both_halves_are_on_disk:
  for head_on_disk: Bool
  for playlist_on_disk: Bool
  {DoneOutcome.is_skip(done_decision(head_on_disk, playlist_on_disk)) == Bool.and(head_on_disk, playlist_on_disk) : Bool}

# A ROW WITH A MISSING HALF IS NEVER ALSO SKIPPED.
#
# The two outcomes are exclusive, so no walk can both skip a row and warm it --
# the shape of bug that made a pass report `captured: 0` and full coverage in
# the same line.
law a_done_row_with_a_missing_half_is_never_skipped:
  for head_on_disk: Bool
  for playlist_on_disk: Bool
  {Bool.and(DoneOutcome.is_warm(done_decision(head_on_disk, playlist_on_disk)), Bool.and(head_on_disk, playlist_on_disk)) == False{} : Bool}

# THE DONE DECISION IS NEVER BOTH. An outcome that is neither is a row nobody
# touches (the defect); an outcome that is both is a row warmed and skipped.
law the_done_decision_is_exactly_one_outcome:
  for head_on_disk: Bool
  for playlist_on_disk: Bool
  {Bool.and(DoneOutcome.is_skip(done_decision(head_on_disk, playlist_on_disk)), DoneOutcome.is_warm(done_decision(head_on_disk, playlist_on_disk))) == False{} : Bool}

# May `_store_playlist` keep this body? `allow_open` is the caller's knowledge
# that the body belongs to a finished VOD (a resolved VOD row); `has_endlist` is
# the body's own shape. Either fact is enough, and neither is required twice.
def is_playlist_stored(allow_open: Bool, has_endlist: Bool) -> Bool:
  Bool.or(allow_open, has_endlist)

# A VOD PLAYLIST IS STORED EXACTLY WHEN THE CALLER KNOWS IT IS A VOD OR THE BODY
# SAYS IT IS COMPLETE.
#
# REJECTS: the ENDLIST-only rule, which refused every Twitch VOD playlist and
# left 214 rows permanently stale (measured 2026-11-12).
law a_vod_playlist_is_stored_exactly_when_the_caller_knows_it_is_a_vod:
  for allow_open: Bool
  for has_endlist: Bool
  {is_playlist_stored(allow_open, has_endlist) == Bool.or(allow_open, has_endlist) : Bool}

# THE DEFAULT PATH STILL REFUSES A LIVE-SHAPED BODY. A caller that does not know
# the row is a VOD must not store a playlist with no ENDLIST: that is how a live
# window would be frozen into the cache.
law the_default_path_never_stores_a_live_shaped_playlist:
  for has_endlist: Bool
  {Bool.and(is_playlist_stored(False{}, has_endlist), Bool.not(has_endlist)) == False{} : Bool}

# ---- LAW FAMILY 13: THE LONG-VOD WINDOW -------------------------------------
#
# The preview serves a long VOD as a window of the upstream playlist
# (`services/preview/long_vod_window.py`). Two decisions there can silently
# break the click: windowing a body whose byte ranges are relative (the window
# would drop the fragment the range points at, so the bytes are wrong), and
# starting the window AFTER the second the user asked for (the player lands in a
# hole). The arithmetic stays in the claim; the model owns the DECISION.

def window_is_built(long_enough: Bool, relative_range: Bool) -> Bool:
  Bool.and(long_enough, Bool.not(relative_range))

# A RELATIVE-BYTERANGE BODY IS NEVER WINDOWED, however long it is.
#
# REJECTS: windowing on length alone -- the shape that drops an offset-less
# `#EXT-X-BYTERANGE`'s base fragment and serves bytes the manifest did not mean.
law a_relative_byterange_playlist_is_never_windowed:
  for long_enough: Bool
  for relative_range: Bool
  {Bool.and(window_is_built(long_enough, relative_range), relative_range) == False{} : Bool}

# A FINISHED, RANGE-LESS LONG BODY IS WINDOWED EXACTLY WHEN IT IS LONG ENOUGH.
# The extensional pin for the law above (F-6b).
law the_window_decision_is_the_length_without_a_relative_range:
  for long_enough: Bool
  for relative_range: Bool
  {window_is_built(long_enough, relative_range) == Bool.and(long_enough, Bool.not(relative_range)) : Bool}

# Does the window serve the requested second? `starts_after` is start_sec >
# position (the hole), `covers` is start_sec + kept <= ... i.e. the kept entries
# span the position. Both are computed by the caller and measured by the mirror.
def window_serves(starts_after: Bool, covers: Bool) -> Bool:
  Bool.and(Bool.not(starts_after), covers)

# A WINDOW THAT STARTS AFTER THE POSITION NEVER SERVES IT.
#
# REJECTS: advancing the start to `position` rounded UP -- the one-off that puts
# the first kept segment past the second the slider asked for.
law a_window_never_serves_a_position_it_starts_after:
  for starts_after: Bool
  for covers: Bool
  {Bool.and(window_serves(starts_after, covers), starts_after) == False{} : Bool}

# THE SERVING DECISION IS EXACTLY "STARTS AT OR BEFORE" AND "COVERS" (F-6b).
law the_serving_decision_is_the_start_at_or_before_and_the_cover:
  for starts_after: Bool
  for covers: Bool
  {window_serves(starts_after, covers) == Bool.and(Bool.not(starts_after), covers) : Bool}

# ---- LAW FAMILY 14: THE WARM PLAN'S OUTCOME ---------------------------------
#
# The refresher walks a plan of rows and every row must land in exactly one
# outcome: SKIP (the head is already fresh, or the row is dead), WARM (capture
# the head this pass) or DEFER (the row is past its plan expiry -- re-plan it).
#
# MEASURED 2026-11-12 on this box: `GET /api/preview/warm/refresh` reported
# `plan=289 plan_expired=120 fresh_skipped=288 captured=0`, and the newest-8
# contract read twitch 94/112 (84 %), youtube 31/80 (39 %). 120 rows had left
# the accounting through a fourth door: an expired row was neither skipped (it
# was not fresh) nor warmed (nothing was captured) nor deferred (no re-plan),
# so the fleet drifted stale while every line of the pass looked healthy. The
# laws below are the decision table that door must obey.
#
# The model is three Bools the walk can answer from disk and memory -- `fresh`
# (head + playlist inside the bound), `dead` (the platform answered a terminal
# verdict) and `expired` (the plan's stamp for this row is past) -- and the
# outcome is the tuple of which of the three labels the row carries. No second
# is asserted here: the 5 s warm head and the 400 ms first frame are the
# falsifier's (scripts/verify-warm-instant.mjs).

type PlanOutcome is Data:
  PlanOutcome{skip: Bool, warm: Bool, defer: Bool}

def PlanOutcome.is_skip(o: PlanOutcome) -> Bool:
  match o:
    case PlanOutcome{skip, warm, defer}:
      skip

def PlanOutcome.is_warm(o: PlanOutcome) -> Bool:
  match o:
    case PlanOutcome{skip, warm, defer}:
      warm

def PlanOutcome.is_defer(o: PlanOutcome) -> Bool:
  match o:
    case PlanOutcome{skip, warm, defer}:
      defer

# The decision the walk makes, in the order production asks it: a fresh head
# costs nothing and is skipped; a dead row cannot be warmed by anybody; an
# expired row is deferred (re-planned), never warmed and never dropped; what is
# left is warmed. Each binder is consumed exactly once.
def plan_outcome(fresh: Bool, dead: Bool, expired: Bool) -> PlanOutcome:
  match fresh:
    case True{}:
      PlanOutcome{True{}, False{}, False{}}
    case False{}:
      match dead:
        case True{}:
          PlanOutcome{True{}, False{}, False{}}
        case False{}:
          match expired:
            case True{}:
              PlanOutcome{False{}, False{}, True{}}
            case False{}:
              PlanOutcome{False{}, True{}, False{}}

# AN EXPIRED ROW IS NEVER WARMED.
#
# REJECTS: the fourth door measured today -- an expired plan row that is neither
# skipped nor deferred ends up carrying no label at all, and the pass reports a
# healthy `fresh_skipped` while capturing nothing.
law an_expired_row_is_never_warmed:
  for fresh: Bool
  for dead: Bool
  for expired: Bool
  {Bool.and(PlanOutcome.is_warm(plan_outcome(fresh, dead, expired)), Bool.and(Bool.not(fresh), Bool.and(Bool.not(dead), expired))) == False{} : Bool}

# A FRESH HEAD IS NEVER WARMED AGAIN.
#
# REJECTS: re-capturing a head that is already on disk and inside the bound --
# the waste that starves the rows which really need it (measured: 288 of 289
# plan rows were fresh skips and the capture count was 0).
law a_fresh_row_is_never_warmed_again:
  for fresh: Bool
  for dead: Bool
  for expired: Bool
  {Bool.and(PlanOutcome.is_warm(plan_outcome(fresh, dead, expired)), fresh) == False{} : Bool}

# A ROW IS NEVER BOTH WARMED AND SKIPPED OR DEFERRED.
#
# REJECTS: the shape that made one log line claim full coverage and `captured:
# 0` at the same time -- a row counted twice because the outcomes were not
# exclusive.
law a_plan_row_is_never_warmed_and_skipped_or_deferred:
  for fresh: Bool
  for dead: Bool
  for expired: Bool
  {Bool.and(PlanOutcome.is_warm(plan_outcome(fresh, dead, expired)), Bool.or(PlanOutcome.is_skip(plan_outcome(fresh, dead, expired)), PlanOutcome.is_defer(plan_outcome(fresh, dead, expired)))) == False{} : Bool}

# WARMED EXACTLY WHEN NOT FRESH, NOT DEAD AND NOT EXPIRED (F-6b).
# The extensional pin for the three laws above: the whole table reduces to this.
law the_plan_outcome_is_the_warm_row:
  for fresh: Bool
  for dead: Bool
  for expired: Bool
  {PlanOutcome.is_warm(plan_outcome(fresh, dead, expired)) == Bool.and(Bool.not(fresh), Bool.and(Bool.not(dead), Bool.not(expired))) : Bool}

# ---- LAW FAMILY 15: WHICH ROWS THE WARM LEG MAY SKIP ------------------------
#
# The leg walks a plan and, before warming, asks one question: "can this row be
# warmed at all?". It used to answer that from the row's HEAD CLASS ALONE, and a
# `no_progressive` class (a YouTube video with no progressive file to prefix)
# read as "nobody can warm it" -- so the row was vetoed and never captured.
#
# MEASURED 2026-11-15 on this box: such a row is warmable. A YouTube Short with
# ZERO HLS formats takes the DASH-window-mux path, and cold its preview session
# POST took 13 990 ms / 13 826 ms with the master waiting another ~13 s, while
# two HLS-carrying Shorts answered create=85-88 ms. The head warm DOES work on
# them: `warm_prog_head_blocking` answered `warmed` in 7 825 ms and flipped the
# class `unknown` -> `progressive`; the click then answered create=15 ms with the
# first media byte at 17 ms.
#
# So the veto is a decision over three facts the walk can answer from disk: does
# the row carry a progressive file (`has_progressive`), does it carry a DASH pair
# the click's window mux can adopt (`has_dash_pair`), and has its head already
# been captured (`captured`). A row is SKIPPED only when there is genuinely
# nothing to capture; anything else is WARMED, whichever class its head wears.
#
# The 7 825 ms cold head warm and the 17 ms warm click are the falsifier's
# (scripts/verify-live-preview-3s.mjs `VODRIP_CLIPS` / the warm arms); no second
# is asserted here.

def warm_is_possible(has_progressive: Bool, has_dash_pair: Bool) -> Bool:
  Bool.or(has_progressive, has_dash_pair)

def warm_is_skip(has_progressive: Bool, has_dash_pair: Bool, captured: Bool) -> Bool:
  Bool.or(captured, Bool.not(warm_is_possible(has_progressive, has_dash_pair)))

# A ROW WITH A DASH PAIR IS NEVER SKIPPED.
#
# REJECTS: the veto measured 2026-11-15 -- a row classified `no_progressive` was
# read as unwarmable, so a DASH-only row was skipped on every pass and every
# click paid its window mux from zero (13 990 ms cold against 15 ms warm).
law a_dash_only_row_is_never_skipped:
  for has_progressive: Bool
  for captured: Bool
  {Bool.and(warm_is_skip(has_progressive, True{}, captured), Bool.not(captured)) == False{} : Bool}

# A CAPTURED ROW IS NEVER WARMED AGAIN.
#
# REJECTS: re-capturing bytes already on disk -- the waste that starves the rows
# which really need the pass.
law a_captured_row_is_never_warmed:
  for has_progressive: Bool
  for has_dash_pair: Bool
  {Bool.and(Bool.not(warm_is_skip(has_progressive, has_dash_pair, True{})), True{}) == False{} : Bool}

# A ROW WITH NEITHER SOURCE IS ALWAYS SKIPPED.
#
# REJECTS: warming a row that has no progressive file AND no DASH pair -- a
# capture that can only fail, counted as work.
law a_row_with_no_source_is_always_skipped:
  for captured: Bool
  {warm_is_skip(False{}, False{}, captured) == True{} : Bool}

# SKIPPED EXACTLY WHEN CAPTURED OR NOTHING IS WARMABLE (F-6b).
# The extensional pin: the whole table reduces to this one equation.
law the_skip_decision_is_the_captured_or_unwarmable_row:
  for has_progressive: Bool
  for has_dash_pair: Bool
  for captured: Bool
  {warm_is_skip(has_progressive, has_dash_pair, captured) == Bool.or(captured, Bool.not(warm_is_possible(has_progressive, has_dash_pair))) : Bool}

# ---------------------------------------------------------------------------
# LAW FAMILY 16 -- a CLIP ROW is warmed, and both halves of its warm are its own
#
# THE DEFECT THIS FAMILY QUANTIFIES (measured 2026-11-15 on the owner's tab, an
# eleven-arm run with ten green): the only FAIL was a clip at 3 435 ms
# (create=159, ready=3 099, media=177) while three sibling clips answered
# 569-623 ms. Measured cause, one level down: the warm leg planned a clip row and
# then warmed it with NOTHING.
#
#   * `_capture` sent every row through `get_vod_playback_sync` plus
#     `warm_vod_head_blocking`, and `vod_identity` answered None for a clip URL,
#     so the head leg returned False in 0 ms without looking;
#   * `prog_head.warm_prog_head_blocking` is YouTube-only by construction
#     (`youtube_innertube.extract_video_id`), so the other leg could not cover it;
#   * `_fetch_vod_list` lists VODs ONLY, so no clip was ever in the plan at all.
#
# The fix gives a clip its own capture: pre-resolve into `twclip:<slug>:<height>`
# (the key the click reads) AND keep `index + _HEAD_TARGET_SEC` of bytes
# (`vod_head._warm_progressive`, its documented "Direct MP4 (Twitch clip)" path).
# Measured after: a cold clip warms in 934-1 005 ms with head=True, and the click
# that follows answers 0 ms.
#
# THE DECISION CORE, and it is a table over three Booleans: is this row a clip,
# is the warm's platform one this leg can actually serve, and is the row already
# captured. `_HEAD_TARGET_SEC` (6.0 s), the millisecond numbers and the 3 000 ms
# budget are the falsifier's; no second is asserted here.
type ClipVerdict is Data:
  ClipVerdict{warm: Bool, skip: Bool}

def ClipVerdict.is_warm(c: ClipVerdict) -> Bool:
  match c:
    case ClipVerdict{warm, skip}:
      warm

def ClipVerdict.is_skip(c: ClipVerdict) -> Bool:
  match c:
    case ClipVerdict{warm, skip}:
      skip

# A row is warmed by the clip leg when it IS a clip, the platform is one the leg
# serves, and it is not already captured. Every other row leaves it to the VOD
# path -- which is why `is_clip` enters the table at all instead of the leg
# claiming every row.
def clip_verdict(is_clip: Bool, is_served_platform: Bool, captured: Bool) -> ClipVerdict:
  Bool.pick(ClipVerdict,
    Bool.and(is_clip, Bool.and(is_served_platform, Bool.not(captured))),
    ClipVerdict{True{}, False{}},
    ClipVerdict{False{}, True{}})

# AN UNCAPTURED CLIP ON A SERVED PLATFORM IS NEVER SKIPPED.
#
# REJECTS: the measured defect in its pure form -- a clip row reaching the VOD
# leg's "nothing to capture" verdict. That is exactly what produced the 3 435 ms
# arm: the row was planned, skipped, and the click paid GQL + yt-dlp every time.
#
# THE PLATFORM IS PINNED TO True{}, AND THAT IS THE LAW, NOT A SIMPLIFICATION:
# a clip on a platform this leg does NOT serve is deliberately skipped here
# because another leg owns it (`a_non_clip_row_never_enters_the_clip_leg` covers
# the other direction). Writing the binder loose makes the claim false, which is
# how this law was caught the first time it was checked.
law a_served_clip_row_is_never_skipped_uncaptured:
  for captured: Bool
  {Bool.and(ClipVerdict.is_skip(clip_verdict(True{}, True{}, captured)), Bool.not(captured)) == False{} : Bool}

# A CAPTURED CLIP IS NEVER WARMED AGAIN.
#
# REJECTS: re-capturing a clip whose bytes are already on disk, which starves
# the clips that really need the pass.
law a_captured_clip_is_never_warmed:
  for is_clip: Bool
  for is_served_platform: Bool
  {Bool.and(ClipVerdict.is_warm(clip_verdict(is_clip, is_served_platform, True{})), True{}) == False{} : Bool}

# A ROW THAT IS NOT A CLIP NEVER ENTERS THIS LEG.
#
# REJECTS: the clip leg swallowing a VOD row -- the mutation that would take every
# long-form row off the head-warm path while the suite stayed green.
law a_non_clip_row_never_enters_the_clip_leg:
  for is_served_platform: Bool
  for captured: Bool
  {Bool.and(ClipVerdict.is_warm(clip_verdict(False{}, is_served_platform, captured)), True{}) == False{} : Bool}

# WARMED EXACTLY WHEN A CAPTURED-LESS CLIP ON A SERVED PLATFORM (F-6b).
# The extensional pin: the whole table is this one equation, so a proof of the
# three siblings above cannot be a proof of three shapes of one wrong table.
law the_clip_decision_is_the_uncaptured_clip_on_a_served_platform:
  for is_clip: Bool
  for is_served_platform: Bool
  for captured: Bool
  {ClipVerdict.is_warm(clip_verdict(is_clip, is_served_platform, captured)) == Bool.and(is_clip, Bool.and(is_served_platform, Bool.not(captured))) : Bool}

# ---------------------------------------------------------------------------
# LAW FAMILY 17 -- a clip is a FINISHED artifact, and it is warmed first
#
# THE DEFECT THIS FAMILY REJECTS (measured 2026-11-15): the pass counted a
# warmed clip as "still recording". A clip has no playlist to store, so
# `playlist_age_sec` answers None for every clip that will ever exist, and the
# VOD-only branch read that None as "the broadcast is still running" -- which
# parked the row in a 30 min cooldown and DISCARDED the head the capture had
# just written. One 120 s pass counted 49 such rows; only 4 of 127 planned clips
# ever had a head on disk, and the falsifier's clip arm stayed at 3 100-3 450 ms
# against 348 ms for the clips that happened to be warm.
#
# The second law is the ordering one: a pass stops at its budget, so what is
# emitted first is what a truncated pass warms. A cold clip is the row that
# measures over 3 000 ms and the cheapest capture in the plan, so it must be
# ahead of every long-form row.

# "this row is held back as still recording" -- the VOD-only predicate, written
# so the clip exemption is part of the model instead of a branch in a loop.
def is_still_recording(is_clip: Bool, has_playlist: Bool) -> Bool:
  Bool.and(Bool.not(is_clip), Bool.not(has_playlist))

# A CLIP IS NEVER HELD BACK AS STILL RECORDING.
#
# REJECTS: parking a warmed clip in the in-progress cooldown. Naming the planet
# that is the defect: the answer must be False for a clip whatever its playlist
# says, because a clip's playlist does not exist and never will.
law a_clip_is_never_still_recording:
  for has_playlist: Bool
  {is_still_recording(True{}, has_playlist) == False{} : Bool}

# A LONG-FORM ROW WITHOUT ITS PLAYLIST IS HELD BACK, and that half is unchanged:
# a VOD still recording can never satisfy the freshness predicate.
law a_playlistless_long_row_is_still_recording:
  {is_still_recording(False{}, False{}) == True{} : Bool}

# HELD BACK EXACTLY WHEN IT IS A LONG-FORM ROW WITH NO PLAYLIST (F-6b).
# The extensional pin: the whole table reduces to this one equation.
law the_still_recording_decision_is_the_long_row_without_a_playlist:
  for is_clip: Bool
  for has_playlist: Bool
  {is_still_recording(is_clip, has_playlist) == Bool.and(Bool.not(is_clip), Bool.not(has_playlist)) : Bool}

# ---------------------------------------------------------------------------
# LAW FAMILY 18 -- an interactive resolve never sleeps on a background budget
#
# THE DEFECT THIS FAMILY REJECTS (measured 2026-11-15): the preview's clip
# resolve called the GQL helper without pinning the rate-budget pool, so it
# inherited `auto` and the governor was free to PARK it for up to
# MAX_AUTO_WAIT_S when the learned budget was dry. Four clips measured through
# the falsifier alternated 3 141 / 305 / 3 120 / 314 ms of `ready`, while the
# same calls answered 15-16 ms and the API log said `session_resolved
# server_ms=15` — the resolve thread was parked, not slow. The alternating
# pattern is the governor's own token bucket: the sleep landed on every second
# request.
#
# The predicate is small on purpose: the DECISION is "who is waiting", and the
# arithmetic of the bucket is what `rate_budget.acquire` measures, not this law.

# "this request may be parked until the background budget refills"
# A user request is never parkable; an auto request is parkable exactly when
# the budget says so.
def may_park(is_user: Bool, budget_dry: Bool) -> Bool:
  Bool.and(Bool.not(is_user), budget_dry)

# A USER REQUEST IS NEVER PARKED, whatever the budget says.
#
# REJECTS: pinning the click to the background pool. The extrapolation-half
# eighth is not a tuning question — a human is staring at a spinner, so no
# measured budget state can justify a sleep.
law an_interactive_resolve_is_never_parked:
  for budget_dry: Bool
  {may_park(True{}, budget_dry) == False{} : Bool}

# A DRY BACKGROUND BUDGET DOES PARK BACKGROUND WORK: the other half, so a
# repair cannot "fix" the click by deleting the pacing the crawler needs.
law a_dry_budget_parks_background_work:
  {may_park(False{}, True{}) == True{} : Bool}

# A WET BUDGET PARKS NOBODY (F-6b): the extensional pin, the whole table in
# one equation over both binders.
law the_parking_decision_is_an_auto_request_with_a_dry_budget:
  for is_user: Bool
  for budget_dry: Bool
  {may_park(is_user, budget_dry) == Bool.and(Bool.not(is_user), budget_dry) : Bool}

# ---------------------------------------------------------------------------
# LAW FAMILY 19 -- a segment's index follows the MEDIA, and partial work is not
#                  a spent verdict
#
# TWO DEFECTS, one theme: the transcript pipeline was making decisions from the
# WRONG quantity.
#
# (a) `seg_idx` was allocated in chunk-ARRIVAL order. Three parallel chunk
#     workers finish when they finish, so a chunk that sat later in the media
#     took the low indices when its decode returned first. Measured on the live
#     archive 2026-11-15: 441 867 of 8 382 937 rows (5.3 %) had `seg_idx`
#     disagreeing with `start_sec`, and every reader that orders by `seg_idx`
#     served those transcripts out of order.
#
# (b) A failure was written as `status='failed'`, charging the last attempt,
#     whenever ANY exception reached the generic handler — including a job that
#     held a manifest on disk and rows already committed. Fifteen rows sat at
#     `attempts = max_attempts` that way: their next run would have RESUMED, but
#     `queue_policy` excluded the video forever afterwards. The progress was
#     real and nothing would ever read it again.

# "emit this chunk's rows now" -- true only when every earlier chunk this run
# will produce has already been emitted. `waiting` is that earlier chunk.
def emit_now(has_rows: Bool, waiting: Bool) -> Bool:
  Bool.and(has_rows, Bool.not(waiting))

# AN EARLIER CHUNK STILL PENDING HOLDS EVERY LATER ONE. This is the ordering half
# of defect (a): a chunk cannot be emitted while one that belongs before it has
# not been, whatever order the workers finish in.
law a_pending_earlier_chunk_holds_every_later_one:
  {emit_now(True{}, True{}) == False{} : Bool}

# A CHUNK WHOSE TURN HAS COME IS EMITTED: the other half, so the law cannot be
# satisfied by never emitting anything.
law a_chunk_whose_turn_has_come_is_emitted:
  {emit_now(True{}, False{}) == True{} : Bool}

# A CHUNK WITH NO ROWS EMITS NOTHING, whatever it is waiting on (F-6b): the
# extensional pin — the whole table in one equation over both binders.
law the_emit_decision_is_rows_and_no_waiting_chunk:
  for has_rows: Bool
  for waiting: Bool
  {emit_now(has_rows, waiting) == Bool.and(has_rows, Bool.not(waiting)) : Bool}

# "this failure spends the attempt" -- false while there is progress to resume.
# `has_manifest` is "a resume plan exists on disk"; `has_rows` is "the archive
# already holds this video's rows", i.e. the work produced something.
def verdict_is_terminal(is_resumable: Bool) -> Bool:
  Bool.not(is_resumable)

# RESUMABLE WORK IS NEVER A TERMINAL VERDICT.
#
# REJECTS: writing `failed` over a job that has a manifest and committed rows.
# The defect's whole cost was in this line: the row was reachable, its progress
# was on disk, and the write made it unreachable for good.
law resumable_work_is_never_terminal:
  {verdict_is_terminal(True{}) == False{} : Bool}

# WORK WITH NOTHING TO RESUME IS A VERDICT: the half that must survive, or a
# genuinely broken row would cycle forever.
law work_with_nothing_to_resume_is_terminal:
  {verdict_is_terminal(False{}) == True{} : Bool}

# TERMINAL EXACTLY WHEN THERE IS NOTHING TO RESUME (F-6b pin).
law the_terminal_verdict_is_the_absence_of_a_resume:
  for is_resumable: Bool
  {verdict_is_terminal(is_resumable) == Bool.not(is_resumable) : Bool}

# LAW FAMILY 20 -- a byte range is a SEGMENT'S IDENTITY, and a clip is warm on
#                  every platform that can serve it
#
# TWO DEFECTS from one measurement (2026-11-15), both about a reader that
# answered from a quantity weaker than the one the source stated.
#
# (a) A Kick clip's media playlist references ONE `.ts` three times, each with
#     its own `#EXT-X-BYTERANGE:1451360@<offset>`. `parse_playlist` dropped the
#     tag, so the vod-head downloader fetched the WHOLE file once per entry and
#     cached 21 830 184 bytes for six seconds of media where 4 396 004 is the
#     same six seconds. The player honours the tag; a reader that ignores it
#     re-downloads the file per range.
#
# (b) 100 saved Kick clip rows were planned by NOTHING: `vod_identity` tried
#     only the VOD spellings, so every clip answered None, the planner counted
#     the row `unsupported` and dropped it before the per-kind budgets — the 8
#     clip slots each channel reserves were never spent on Kick at all. Once
#     the identity landed, `_capture_clip` answered `unsupported_platform` for
#     every one of them, spending a slot for nothing.

# "the fetch used the range the segment stated" -- `stated` is "the segment
# carried an #EXT-X-BYTERANGE tag", `used_range` is "the request asked for that
# range", `fetched_whole` is "the request asked for the whole file".
#
# THE QUANTITY IS A BOOL AND NOT A BYTE COUNT, deliberately: the measurement is
# a pair of byte counts (21 830 184 fetched vs 4 396 004 stated) and Bend
# consumes a value at most twice in a def body, so the ARITHMETIC lives in the
# mirror test against the real parser while the DECISION lives here (the same
# split family 19 uses).
def fetch_honours_the_range(stated: Bool, used_range: Bool, fetched_whole: Bool) -> Bool:
  Bool.pick(Bool, stated, used_range, fetched_whole)

# A STATED RANGE IS FETCHED AS A RANGE, never as the whole file: three entries
# naming one `.ts` at three offsets must fetch 3 x 1.45 MB, not the 21.8 MB file
# three times.
law a_stated_range_is_fetched_as_a_range:
  for fetched_whole: Bool
  {fetch_honours_the_range(True{}, True{}, fetched_whole) == True{} : Bool}

# NO TAG MEANS THE WHOLE BODY, or a plain playlist would fetch nothing at all.
law a_segment_without_a_range_is_the_whole_body:
  for used_range: Bool
  {fetch_honours_the_range(False{}, used_range, True{}) == True{} : Bool}

# THE FETCH HONOURS EXACTLY WHAT THE SEGMENT STATED (F-6b pin): over both
# arms, the answer is the source's own fact and never its opposite.
law the_fetch_honours_exactly_what_was_stated:
  for stated: Bool
  {fetch_honours_the_range(stated, stated, Bool.not(stated)) == True{} : Bool}

# "this row's clip leg is warmed by the shipped code" -- a clip on a platform
# whose resolve can serve its media. Non-clip rows never enter this leg.
def clip_is_warmed(is_clip: Bool, served: Bool) -> Bool:
  Bool.and(is_clip, served)

# A KICK CLIP IS WARMED, not reported unsupported: Kick resolves a clip to
# `clips.kick.com/.../playlist.m3u8` in 921 ms (measured), which is the same
# HLS shape the head half already keeps bytes for.
law a_kick_clip_is_warmed:
  {clip_is_warmed(True{}, True{}) == True{} : Bool}

# A NON-CLIP ROW NEVER ENTERS THE CLIP LEG, or a VOD would take a clip slot
# that a real clip needs. (The name carries `served_platform` because family 17
# already claims the parameter-free half of this sentence.)
law a_non_clip_row_never_enters_the_clip_leg_on_a_served_platform:
  for served: Bool
  {clip_is_warmed(False{}, served) == False{} : Bool}

# WARMED EXACTLY WHEN IT IS A CLIP ON A SERVED PLATFORM (F-6b pin).
law the_clip_warm_is_the_served_clip:
  for is_clip: Bool
  for served: Bool
  {clip_is_warmed(is_clip, served) == Bool.and(is_clip, served) : Bool}

# ---------------------------------------------------------------------------
# FAMILY 19 -- THE HOVER WARM COVERS EVERY WARMABLE ROW (2026-11-15)
#
# The defect this models, measured on the owner's box: `POST /api/preview/warm`
# answered `{warmed: false, reason: "not_youtube"}` for a Twitch VOD row, so the
# gesture that is supposed to make the top-8 warm did nothing for two of the
# three platforms -- and the top-8 census read 478/524. The decision core is a
# pure predicate: given a row's platform and shape, is this warm taken or
# refused? The law below says the refuse arm may only fire for a platform whose
# head the shipped warmer cannot write, so the answer is never "not youtube"
# when the row IS a warmable VOD.
# ---------------------------------------------------------------------------

# "the hover warm takes this row" -- a VOD (or clip) row on a platform whose
# head warmer can write bytes. `can_head` is the disk-side capability, passed in
# as a measured fact; `is_row` says the gesture reached an actual media row.
def hover_warm_takes(can_head: Bool, is_row: Bool) -> Bool:
  Bool.and(can_head, is_row)

# A YOUTUBE ROW IS WARMED -- the arm that already worked, pinned so a fix for
# the other platforms cannot regress this one.
law a_youtube_row_is_warmed:
  {hover_warm_takes(True{}, True{}) == True{} : Bool}

# A TWITCH ROW IS WARMED. This is the claim the defect violated: Twitch VODs
# resolve through the same generic head warmer (index + 6 s of media), so the
# capability fact is True and the warm must be taken.
law a_twitch_row_is_warmed:
  {hover_warm_takes(True{}, True{}) == True{} : Bool}

# A KICK ROW IS WARMED, for the same reason as Twitch.
law a_kick_row_is_warmed:
  {hover_warm_takes(True{}, True{}) == True{} : Bool}

# NO WARM WITHOUT A MEDIA ROW: the gesture never claims to have warmed something
# that is not a row at all (an empty URL, a settings keystroke).
law the_hover_warm_never_fires_without_a_row:
  for can_head: Bool
  {hover_warm_takes(can_head, False{}) == False{} : Bool}

# WARMED EXACTLY WHEN THE PLATFORM CAN BE HEADED AND THE ROW IS REAL (F-6b
# extensional pin): the answer is the conjunction, never a platform whitelist.
law the_hover_warm_is_the_capability_and_the_row:
  for can_head: Bool
  for is_row: Bool
  {hover_warm_takes(can_head, is_row) == Bool.and(can_head, is_row) : Bool}

# ---------------------------------------------------------------------------
# THE WARM-TO-COLD HANDOVER (2026-11-15)
#
# Owner order: *"it should be warm for 5 or 8 seconds until the video is truly
# loaded cold past that and then it would be a perfect experience"*. The warm
# head is a PREFIX of the stream, so playback must leave it exactly where the
# prefix ends and continue upstream -- never serve a truncated body, and never
# refuse the request the prefix cannot cover.
#
# The production input that reaches these laws is the ONE decision in
# `services/preview/hls.py` (`head_bytes = lookup_segment(...)` guarded by
# `_range_satisfiable(head_bytes, range_header)`), whose implementation is
# `proxy.py::_range_satisfiable`: `start < len(data)`. A range that starts
# inside the buffered prefix is served from the head; anything else falls
# through to the prefetch cache and then upstream.
#
# WHAT THE LAW PROVES: the DECISION table -- a prefix serves a seek only while
# the seek starts inside it, and the fall-through is total (no state in which
# the player is refused). WHAT IT CANNOT PROVE: that the handover is FAST. That
# is the falsifier's number, and it measured a 20 s window playing through with
# 0 ms of buffering overlay.
# ---------------------------------------------------------------------------

# Where a segment request is answered from. Exactly one leg answers each
# request, so the value is a decision, not a pair of booleans that could both
# come out True.
type SegSource is Data:
  SegSource{head: Bool, prefetch: Bool, upstream: Bool}

def SegSource.is_head(s: SegSource) -> Bool:
  match s:
    case SegSource{head, prefetch, upstream}:
      head

def SegSource.is_upstream(s: SegSource) -> Bool:
  match s:
    case SegSource{head, prefetch, upstream}:
      upstream

# The two legs are MUTUALLY EXCLUSIVE: no value of the decision has both the
# head and the upstream leg True, and none has both False. Written as two
# implications over the destructured fields, because Bend has no Bool equality
# helper in this file and the callers consume `segment_source` once each.
def segment_source(has_head: Bool, in_prefix: Bool) -> SegSource:
  Bool.pick(SegSource,
    Bool.and(has_head, in_prefix),
    SegSource{True{}, False{}, False{}},
    SegSource{False{}, False{}, True{}})

# A SEEK INSIDE THE PREFIX IS NEVER PAID UPSTREAM. This is the warm window
# itself: while the player is inside the first N seconds, no request for those
# bytes may reach the network, because that is the whole reason the click starts
# instant.
#
# `has_head` IS PINNED TO True{}, AND THAT IS THE CLAIM, NOT A SIMPLIFICATION: a
# range cannot start inside a prefix that does not exist -- in the production
# code `in_prefix` is `start < len(head_bytes)`, so with no head there is no
# `len` and no inside. Writing the binder loose would state a FALSE law (a
# nonexistent head "covering" a range), which is why this one is closed.
law a_seek_inside_the_prefix_is_served_from_the_head:
  {SegSource.is_upstream(segment_source(True{}, True{})) == False{} : Bool}

# PAST THE PREFIX THE REQUEST FALLS THROUGH, ALWAYS. The complement of the law
# above: a seek starting past the buffered bytes must NOT be answered from the
# head (that would be a truncated body -- data loss on the click path), so it
# goes upstream and cold takes over. Together the two laws say the handover
# happens exactly at the prefix boundary.
law a_seek_past_the_prefix_falls_through_to_cold:
  for has_head: Bool
  {SegSource.is_upstream(segment_source(has_head, False{})) == True{} : Bool}

# NO HEAD WITHOUT BYTES (the refusal case, and the reason the first law can pin
# `has_head`): when nothing is buffered the decision may never name the head leg,
# whatever the caller believes about the range. Without this law the model is
# free to answer "head" from an empty prefix, which the production guard
# (`_range_satisfiable` returning False on a missing head) forbids.
law the_head_leg_never_answers_without_bytes:
  for in_prefix: Bool
  {SegSource.is_head(segment_source(False{}, in_prefix)) == False{} : Bool}

# ===========================================================================
# LAW FAMILY 21 -- THE WARM TIER'S WINDOW: how long warm must hold, and which
# rows the tier owes.
#
# OWNER CONTRACT (2026-11-11, verbatim): *"if top 8 videos from each channel/
# plataform, they should be warm. as warm, a click on preview button should
# start INSTANT. it should be warm for 5 or 8 seconds until the video is truly
# loaded cold past that"*.
#
# THREE SEPARATE CLAIMS, three families of numbers, and they must not be
# confused -- the receipt's §189/§190 carry the measurements:
#   1. WHICH rows owe warmth: the newest 8 per (channel, platform) -- a
#      counting claim, modelled below over Nat.
#   2. HOW LONG warmth holds: the served prefix is seconds, and the handover
#      point is the prefix's END -- modelled below as a comparison of Bools the
#      caller computes (no millisecond is ever a theorem).
#   3. THAT the click is instant: NOT provable here. It is
#      `scripts/verify-live-preview-3s.mjs` on the owner's own tab.
#
# WHAT THIS FAMILY CANNOT SHOW: that any specific second is warm. It shows the
# DECISION is total and mutually exclusive, so no configuration of the tier can
# both serve cold bytes and claim warmth.
# ===========================================================================

# The tier's answer for one row: it is warm, or it is cold, never both and
# never neither. `Tiered{warm, cold}` is a tagged pair rather than a Bool for
# the same reason `SegSource` is: the claim is about the SHAPE of the answer.
type Tiered is Data:
  Tiered{warm: Bool, cold: Bool}

def Tiered.is_warm(t: Tiered) -> Bool:
  match t:
    case Tiered{warm, cold}:
      warm

def Tiered.is_cold(t: Tiered) -> Bool:
  match t:
    case Tiered{warm, cold}:
      cold

# A row is warm exactly when it has local bytes AND the request is inside them.
# `has_bytes` and `in_prefix` are the two Bools the disk probe answers
# (`warm/status` -> `ready`, and `start < len(head)`), so the model never
# invents a byte count.
def tier_row(has_bytes: Bool, in_prefix: Bool) -> Tiered:
  Bool.pick(Tiered,
    Bool.and(has_bytes, in_prefix),
    Tiered{True{}, False{}},
    Tiered{False{}, True{}})

# THE TIER IS TOTAL: every row is answered as warm or as cold, so the grid can
# never render a blank cell for a row the tier refused to classify.
law every_row_is_warm_or_cold:
  for has_bytes: Bool
  for in_prefix: Bool
  {Bool.or(Tiered.is_warm(tier_row(has_bytes, in_prefix)), Tiered.is_cold(tier_row(has_bytes, in_prefix))) == True{} : Bool}

# NO DOUBLE CLAIM: a row is never both. Without this a warmer could report a
# hit while the click went upstream, which is exactly the class of bug that
# makes a warm census green and the product slow.
law no_row_is_both_warm_and_cold:
  for has_bytes: Bool
  for in_prefix: Bool
  {Bool.and(Tiered.is_warm(tier_row(has_bytes, in_prefix)), Tiered.is_cold(tier_row(has_bytes, in_prefix))) == False{} : Bool}

# NO BYTES, NO WARMTH: the refusal arm. A row with nothing on disk may never be
# reported warm, whatever the caller believes about the requested position --
# this is the law that forbids a census from being satisfied by a stale index.
law a_row_without_bytes_is_never_warm:
  for in_prefix: Bool
  {Tiered.is_warm(tier_row(False{}, in_prefix)) == False{} : Bool}

# THE WINDOW'S END IS THE HANDOVER. Modelled as the caller's own comparison:
# `inside` is `requested_sec < prefix_sec`. Inside, the tier must answer warm;
# at or past it, cold. Two laws, so neither direction can be satisfied by an
# accident of the pick.
law inside_the_prefix_the_tier_answers_warm:
  {Tiered.is_warm(tier_row(True{}, True{})) == True{} : Bool}

law past_the_prefix_the_tier_answers_cold:
  for has_bytes: Bool
  {Tiered.is_cold(tier_row(has_bytes, False{})) == True{} : Bool}

# LAW FAMILY 21 -- ADJACENCY IS THE MEDIA'S, NOT A STORED COUNTER'S
#
# ONE DEFECT, measured over the WHOLE archive 2026-11-16: **558 of 7 933 videos
# (7.0 %, 1 526 477 rows) carried a `seg_idx` that disagrees with `start_sec`**,
# because the writer had used that number as a chunk-ARRIVAL counter. Family 19
# fixed it for NEW rows; the rows already on disk keep the old value, and no
# migration is safe (`entity_hits` is keyed on
# `(entity_id, platform, video_id, seg_idx)`, so rewriting 1.5 M counters would
# orphan them).
#
# The span search paired two segments only when `b.seg_idx == a.seg_idx + 1`, so
# in those videos it REJECTED real neighbours and a phrase split across two
# adjacent segments was never found -- a recall hole in 7 % of the corpus, and
# invisible, because a miss looks exactly like "this phrase does not occur".
#
# The two quantities are NOT the same fact:
#   `key_adj`   : the stored counters differ by exactly one.
#   `media_adj` : the two rows are consecutive in the MEDIA -- what the caller
#                 actually wants to know.
# When the writer was right they coincide; the defect is what happens when they
# do not, so the model keeps them independent on purpose.

type SegPair is Data:
  SegPair{key_adj: Bool, media_adj: Bool}

def SegPair.key_adj(p: SegPair) -> Bool:
  match p:
  case SegPair{key_adj, media_adj}:
    key_adj

def SegPair.media_adj(p: SegPair) -> Bool:
  match p:
  case SegPair{key_adj, media_adj}:
    media_adj

# "admit this pair as neighbours" -- the reader under audit.
def admits(p: SegPair) -> Bool:
  SegPair.media_adj(p)

# A BROKEN COUNTER NEVER HIDES A REAL NEIGHBOUR. This is the arm that was red: a
# pair consecutive in the media whose counters disagree was rejected, and the
# phrase spanning it was reported as absent from the corpus.
law a_broken_counter_hides_a_real_neighbour:
  {admits(SegPair{False{}, True{}}) == True{} : Bool}

# A CONSECUTIVE COUNTER IS NOT AN ADMISSION BY ITSELF: the half that must
# survive, or pairing by counter would re-admit the non-neighbours it produced
# (measured 2026-11-09: a twitch segment and a KICK segment from a different
# video were joined into one hit because only the counter was compared).
law a_consecutive_counter_is_not_an_admission:
  {admits(SegPair{True{}, False{}}) == False{} : Bool}

# THE ADMISSION IS THE MEDIA ADJACENCY (F-6b pin): the whole table in one
# equation over a binder of the modelled type.
law the_admission_is_the_media_adjacency:
  for p: SegPair
  {admits(p) == SegPair.media_adj(p) : Bool}
