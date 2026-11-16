#!/usr/bin/env bash
# Bend laws gate -- the "one proof, not a green test" check for VOD.RIP's
# preview decision core (bend_core/).
#
# Usage:
#   tools/bend_verify.sh            # verify PROOF.bend (must pass)
#   tools/bend_verify.sh -v         # + print each witness from PROOF.bend
#
# STRUCTURE (split 2026-10-28, P0.42): bend_core/LAWS.bend holds the CLAIMS and
# the model definitions the claims mention; bend_core/PROOF.bend imports it and
# holds one `def Laws.<law name>` per claim. The gate therefore runs the file
# that carries the PROOFS. Running the claims alone is a different, useful
# reading -- it reports every law as an open claim ("N TODOs found") -- and that
# output is asserted below, because it is the evidence that the proofs really
# left the claim file instead of being duplicated there.
#
# What this does, in order:
#   1. Runs `bend --verdict PROOF.bend` inside the WSL toolchain. The kernel
#      must print ALL PROOFS CHECK. Anything else is a real failure.
#   2. Runs `bend --verdict` on every NEGATIVE*.bend control (the set is pinned).
#      Each states a claim that must NOT check (a false law, or a true law with a
#      naive proof). Any of them printing ALL PROOFS CHECK means the gate is
#      decoration, so we fail. One file per control because the kernel stops at
#      the FIRST failing law: two false claims in one file only ever exercise the
#      first. Each control must also fail WITH A NAMED Location -- a parse error
#      is not a counterexample.
#   3. E11.5 PROOF-STATE GUARD. A green verdict on the file as written cannot
#      see a law DELETED (nothing checks it any more) or a proof body EMPTIED
#      (a proof of a weaker statement is still a proof). Three guards close both,
#      and each is required to be able to fail here:
#        (a) the `law` inventory of LAWS.bend is pinned -- a deleted or renamed
#            law changes it and fails;
#        (b) a copy with one proof definition DELETED must NOT check;
#        (c) a copy with one proof BODY EMPTIED must NOT check -- if either
#            prints ALL PROOFS CHECK, the gate is not reading proof state.
#   4. MIRROR COVERAGE. A law proves a statement over the MODEL; only a mirror
#      test binds it to production. Every pinned law must be named literally by
#      at least one mirror file (`src/*.test.ts`, `backend/tests/*law*.py`).
#      Strength is not mechanisable -- a weak arm passes -- but "no binding at
#      all" is, and that is the state a law added without its mirror reaches.
#
# Exit codes (POL-6 -- typed, never silent):
#   0  every law checks, and every negative control fails for the right reason
#   2  a law did NOT check (proof failure -- fix the proof/law)
#   3  a negative control misbehaved: it checked, its set drifted from the pin,
#      or it failed without naming the law it was written to falsify
#   4  toolchain unusable: WSL distro missing, bend missing, no verdict line, or
#      the verdict is a BendTT translation limit rather than a checked claim
#   5  the law inventory of LAWS.bend drifted from the pinned list (a law was
#      deleted/renamed, or a new one was added without updating the pin)
#   6  a proof-state tamper probe misbehaved (a gutted proof still checked, the
#      probe could not build a changed copy, or it failed for the wrong reason)
#   7  a pinned law has NO mirror test (no production function is bound to it)
#
# Toolchain install: docs/EVOLUTION_TOOLCHAIN.md

set -u

# The repository this script BELONGS to, derived from the script's own location.
#
# This used to be a hardcoded /mnt/c/.../consultgpt path, which made the gate lie
# inside every git worktree: running it from a worktree verified the MAIN
# checkout's laws, so a worktree with a deliberately broken law still printed
# "gate green". Deriving the root from $BASH_SOURCE, and printing it below, is
# what makes that failure visible instead of silent.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_WIN="$(cd -- "$SCRIPT_DIR/.." && pwd)"

if [ ! -f "$REPO_WIN/bend_core/LAWS.bend" ] || [ ! -f "$REPO_WIN/bend_core/PROOF.bend" ]; then
  echo "FAIL: $REPO_WIN/bend_core/{LAWS,PROOF}.bend not found -- wrong repository root."
  exit 4
fi

# One gate, two toolchain environments. Everything below this block is the gate;
# this block only decides how to reach `bend`, so that CI and a Windows checkout
# run the SAME assertions instead of two copies that drift apart.
if command -v wsl >/dev/null 2>&1; then
  # Windows: the toolchain lives in a dedicated glibc WSL distro (the Alpine
  # distro cannot run --verdict) -- see docs/EVOLUTION_TOOLCHAIN.md.
  #
  # There is deliberately NO override for the repository under test. An override
  # that can point the gate at a different checkout is exactly the failure this
  # script exists to prevent: a worktree whose law does not check would print
  # "gate green" using another tree's passing laws. To verify another checkout,
  # run that checkout's copy of this script.
  DISTRO="${BEND_WSL_DISTRO:-ubuntu-bend}"
  REPO="$(wsl -d "$DISTRO" -e wslpath -a "$REPO_WIN" 2>/dev/null | tr -d '\r')"
  if [ -z "$REPO" ]; then
    echo "FAIL: cannot translate $REPO_WIN to a WSL path (is the '$DISTRO' distro installed?)"
    exit 4
  fi
  WHERE="distro: $DISTRO"
  run_bend() {  # run_bend <file>; prints the verdict text, RETURNS bend's status
    # The status is the function's exit status, not a variable set inside: the
    # caller invokes this as `out="$(run_bend ...)"`, which runs in a subshell, so
    # any variable assigned in here would be discarded and the caller would read a
    # stale value. An earlier revision did exactly that, which made its status
    # check vacuous.
    local out status
    # $REPO and the file name are passed as ARGV, never interpolated into the
    # inner script: a checkout path containing a quote (or any metacharacter)
    # would otherwise break the command or change what it runs. `bash -lc SCRIPT
    # _ a b` makes $1=a, $2=b inside SCRIPT.
    out="$(MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' wsl -d "$DISTRO" -e bash -lc \
      'export PATH=/root/.bend/bin:$HOME/.elan/bin:$PATH; cd "$1/bend_core" && bend --verdict "$2"' \
      _ "$REPO" "$1" </dev/null 2>&1)"
    status=$?
    printf '%s\n' "$out" | tr -d '\0'
    return $status
  }
  run_witness() {
    MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' wsl -d "$DISTRO" -e bash -lc \
      'export PATH=/root/.bend/bin:$HOME/.elan/bin:$PATH; cd "$1/bend_core" && bend PROOF.bend' _ "$REPO" 2>&1 | tr -d '\0'
  }
  run_version() {
    wsl -d "$DISTRO" -e bash -lc \
      "export PATH=/root/.bend/bin:\$HOME/.elan/bin:\$PATH; bend version" 2>&1 | tr -d '\0'
  }
  run_lean_version() {
    wsl -d "$DISTRO" -e bash -lc \
      "export PATH=/root/.bend/bin:\$HOME/.elan/bin:\$PATH; lean --version" 2>&1 | tr -d '\0' | head -1
  }
else
  # POSIX (CI): the workflow installs the toolchain on PATH.
  #
  # The elan bin dir is added because bend SHELLS OUT to a Lean toolchain that
  # elan installs there: measured 2026-10-30, `bash tools/bend_verify.sh` from
  # inside the distro printed `lean: command not found` while bend itself was
  # on PATH at /usr/local/bin. The gate still passed (bend carries its own
  # kernel) but a toolchain warning inside a green run is a lie the next reader
  # has to re-investigate.
  PATH="$HOME/.elan/bin:/root/.elan/bin:$PATH"
  export PATH
  REPO="$REPO_WIN"
  if ! command -v bend >/dev/null 2>&1; then
    echo "FAIL: bend is not on PATH. Install it (https://bend-lang.com/install.sh) or set up the WSL distro."
    exit 4
  fi
  WHERE="native: $(command -v bend)"
  run_bend() {  # same contract as the WSL branch above
    local out status
    out="$( ( cd "$REPO/bend_core" && bend --verdict "$1" ) </dev/null 2>&1 )"
    status=$?
    printf '%s\n' "$out"
    return $status
  }
  run_witness() {
    ( cd "$REPO/bend_core" && bend PROOF.bend ) 2>&1
  }
  run_version() {
    bend version 2>&1
  }
  run_lean_version() {
    lean --version 2>&1 | head -1
  }
fi

echo "== bend laws gate ($WHERE) =="
echo "== repo under test: $REPO =="

# Bend 2 ONLY. There are two different distributions with the same binary name:
#
#   bend-lang 0.2.38  (crates.io / cargo install, prints "bend-lang 0.2.38")
#       -> Bend 1: HVM-era CLI (check/run-rs/gen-c), no `law`, no `--verdict`
#   bend 2.x          (bend-lang.com installer, prints "bend 2.x.y")
#       -> Bend 2: the distribution bend_core/ is written against
#
# bend_core/*.bend is Bend 2 SYNTAX (type ... is Data:, law ... for ... {==}).
# On this Windows host a Bend 1 `bend.exe` sits on PATH at H:\cargo\bin\bend.exe
# and shadows nothing in the WSL branch, but in the native branch it would be
# picked up and every law would die at parse time ("expected: Type variable or
# '='"). That failure is indistinguishable from "the laws are broken", so the
# gate asserts the DISTRIBUTION before it judges any law.
#
# Measured 2026-10-18: `bend-lang 0.2.38 check LAWS.bend` -> error at line 52
# `type Row is Data:`; `bend 2.0.37 --verdict LAWS.bend` -> ALL PROOFS CHECK.
#
# The exact patch version is pinned by CI (.github/workflows/bend-laws-gate.yml);
# here the requirement is the distribution, because a gate that only runs on one
# exact patch would refuse a newer Bend 2 for no reason.
BEND_VERSION="$(run_version)"
if ! printf '%s' "$BEND_VERSION" | grep -Eq '^bend 2\.[0-9]+\.[0-9]+'; then
  echo "FAIL: this gate needs Bend 2 (prints 'bend 2.x.y'); got: ${BEND_VERSION:-<no output>}"
  echo "      Bend 1 is the public bend-lang crate (v0.2.38) -- it has no --verdict"
  echo "      and cannot parse bend_core/*.bend. Install Bend 2 instead:"
  echo "      curl -fsSL https://bend-lang.com/install.sh | sh"
  echo "      See docs/EVOLUTION_TOOLCHAIN.md section 2."
  exit 4
fi
echo "== bend: $BEND_VERSION =="
# THE JUDGE, not just the compiler. Two measured reasons to print this on its own
# line: (a) kernel-comparison PRs (#1892, #1864) WIDEN what `ALL PROOFS CHECK`
# means between patch releases with the laws unchanged, and (b) upstream issue
# #1907 proposes a `+BUILD` suffix, so a fork build can satisfy a version
# assertion that a human reads as "the official release". A gate log that says
# which bend AND which Lean produced the green is the only artifact that can
# tell "the laws still hold" from "the kernel accepts more".
LEAN_VERSION="$(run_lean_version)"
if [ -z "$LEAN_VERSION" ]; then
  echo "      lean: <not found on PATH> -- the verdict cannot be attributed to a kernel"
else
  echo "== lean: $LEAN_VERSION =="
fi

# verdict_class <verdict text> -> green | out-of-scope | proof-fail | no-verdict
#
# WHY a classifier instead of four inline greps: `--verdict` reports a
# TRANSLATION LIMIT with the same words as a false law (`SOME PROOFS FAIL`).
# Measured upstream (issue #1897): `BendTT: out of scope: ...`). Without this
# distinction the gate would exit 2, "a law did not check", and send the next
# agent to debug a proof that is fine -- a false red with a wrong diagnosis.
# The classifier is exercised by `--selftest` below, so it is not a branch that
# only a future release can reach.
verdict_class() {
  local text="$1"
  if printf '%s\n' "$text" | grep -q "ALL PROOFS CHECK"; then
    printf 'green\n'
  elif printf '%s\n' "$text" | grep -q "BendTT: out of scope"; then
    printf 'out-of-scope\n'
  elif printf '%s\n' "$text" | grep -q "SOME PROOFS FAIL"; then
    printf 'proof-fail\n'
  else
    printf 'no-verdict\n'
  fi
}

if [ "${1:-}" = "--selftest" ]; then
  # Four fixtures, one per class, including the one no fixture in this repo can
  # produce (out-of-scope). Each assertion is a pair (input, expected class).
  # A classifier that always answered "green" would fail on three of them.
  selftest_fail=0
  selftest_case() {
    local label="$1" text="$2" want="$3" got
    got="$(verdict_class "$text")"
    if [ "$got" = "$want" ]; then
      echo "PASS: selftest $label -> $got"
    else
      echo "FAIL: selftest $label -> $got (wanted $want)"
      selftest_fail=1
    fi
  }
  selftest_case "green"        "ALL PROOFS CHECK"                                  green
  selftest_case "out-of-scope" "SOME PROOFS FAIL
Error:
BendTT: out of scope: - use: an application with no known head type"              out-of-scope
  selftest_case "proof-fail"   "SOME PROOFS FAIL
Location: Laws.judge_deadline_never_fires_both"                                   proof-fail
  selftest_case "garbage"      "bend: parse error at line 3"                        no-verdict
  if [ "$selftest_fail" -ne 0 ]; then
    exit 3
  fi
  echo "== selftest green (verdict classification) =="
  exit 0
fi

# has_location <output> <exact-law-name>
#
# True when the output carries a `Location: <name>` line whose name is EXACTLY
# the expected law. Literal comparison, not a regex: law names contain dots, and
# `Nat.min_le_r` as an ERE also matches `NatXminYle_r`, which would let a
# different failure satisfy the assertion (measured: the ERE form ACCEPTS
# `Location: NatXminYle_r` for `Nat.min_le_r`; this form rejects it). The empty
# `Location:` a parse error prints never matches a name, which is the point.
#
# A non-empty named Location is the ONLY discriminator available here between a
# proof failure and a parse error. Measured on 2.0.37: a parse error and a
# garbage file also print `SOME PROOFS FAIL`, `- expected :` and `- observed :`
# (so none of those is usable as a signal); they differ only in printing
# `Location:` with an EMPTY name. A line echoed in source context is
# line-number-prefixed (`NN | ...`), so it cannot produce a column-0 `Location:`
# line. This coupling to bend's diagnostic TEXT is the gate's known soft spot --
# there is no JSON verdict (`bend --help` offers none) -- so it must be
# re-measured on a Bend upgrade; if the format moves, the tamper probes fail
# loudly (exit 6) rather than passing silently.
has_location() {
  printf '%s\n' "$1" | awk -v want="$2" '
    /^Location:/ { name = $0; sub(/^Location:[ \t]*/, "", name); sub(/[ \t\r]+$/, "", name)
                   if (name != "" && name == want) found = 1 }
    END { exit(found ? 0 : 1) }'
}

LAWS_OUT="$(run_bend PROOF.bend)"
LAWS_STATUS=$?
echo "$LAWS_OUT" | grep -E "ALL PROOFS CHECK|SOME PROOFS FAIL" || true

# A translation limit is not a counterexample (see verdict_class). Checked
# BEFORE the failure branch, because that branch would otherwise diagnose it as
# "a law did not check" and point the next agent at a proof that is fine.
if [ "$(verdict_class "$LAWS_OUT")" = "out-of-scope" ]; then
  echo "FAIL: the kernel did not see every proof -- bend reported a BendTT translation limit."
  echo "      This is NOT a refuted law (upstream #1897). Either restate the law so it"
  echo "      translates, or wait for the translator to widen; do not 'fix' the proof."
  echo "$LAWS_OUT" | head -20
  exit 4
fi

# Failure is tested FIRST and on its own, deliberately. The success test is an
# unanchored substring search, so testing it first made the gate's answer depend
# on which string it happened to see: an output carrying BOTH verdicts would have
# passed as green, with a failing law inside it.
if echo "$LAWS_OUT" | grep -q "SOME PROOFS FAIL"; then
  if echo "$LAWS_OUT" | grep -q "ALL PROOFS CHECK"; then
    echo "FAIL: bend printed BOTH verdicts; refusing to guess which one is authoritative."
    echo "$LAWS_OUT" | head -20
    exit 4
  fi
  echo "FAIL: a law did not check (proof failure in PROOF.bend)."
  echo "$LAWS_OUT" | head -20
  exit 2
fi

if ! echo "$LAWS_OUT" | grep -q "ALL PROOFS CHECK"; then
  echo "FAIL: toolchain unusable (no verdict line from bend)."
  echo "$LAWS_OUT" | head -20
  exit 4
fi

# The text alone is not the verdict. `bend --verdict` reports the outcome in its
# exit status too (measured: 0 only when every law checks; 1 for a false law, for
# NEGATIVE.bend, and for a file that is not a Bend program at all). Requiring the
# two to AGREE closes the hole where a success substring in the output would pass
# the gate while the command itself was reporting failure.
if [ "$LAWS_STATUS" -ne 0 ]; then
  echo "FAIL: bend printed a success verdict but exited $LAWS_STATUS; refusing to trust it."
  echo "$LAWS_OUT" | head -20
  exit 4
fi
echo "PASS: every law in LAWS.bend checks (proofs in PROOF.bend)."

# One negative control per MODEL DEF that a real defect can get wrong, each in
# its own file: `choose` (source selection, family 1), `judge_deadline` (the
# two-ceiling judgement, families 2 and 3) and `retry_decides` (the escalation
# rule, family 4). The kernel stops at the FIRST failing law, so two false
# claims in one file would only ever exercise the first: splitting them is what
# makes each control a real control.
#
# `next_attempts` (family 5) has no control on purpose: its three laws are
# single computed rows (`next_attempts(False{}, was_retry, prev) == 0n`, ...),
# so a "mutant" there is not a plausible production defect with a different
# shape -- it is the same arithmetic with a different constant, and the kernel
# refutes it by reduction on the row itself.
#
# A control must fail for the RIGHT reason, not merely fail. Measured on bend
# 2.0.37:
#
#   genuine counterexample -> "SOME PROOFS FAIL" + "Location: <LawName>"
#   parse / type error     -> "- expected : a term" + "Location:" (empty name)
#
# so the gate requires each control to fail WITH A NAMED LOCATION, and that the
# name is the law the control was written to falsify. Without this, a control
# that merely stopped parsing (a typo) satisfied "it fails" while testing
# nothing -- the same class of vacuity the proof-state guard exists to close.
#
# The control set is PINNED for the reason the law inventory is pinned: a
# control deleted, or added without a registered expectation, silently removes a
# falsifier and nothing about a green run would say so.
EXPECTED_CONTROLS="$(cat <<'EOF'
NEGATIVE.bend=retry_decides_is_the_session_silence
NEGATIVE_SELECT.bend=choose_the_candidate_that_exists
NEGATIVE_DEADLINE.bend=judge_deadline_never_fires_both
NEGATIVE_WARM.bend=warm_plan_never_keeps_a_duplicate
NEGATIVE_GATE.bend=gate_armed_never_refuses_a_playable_rung
NEGATIVE_BATCH.bend=a_frozen_platform_is_never_claimed_as_warmed
NEGATIVE_STALL.bend=an_under_floor_pull_is_dead
NEGATIVE_PARK.bend=a_stall_never_ends_the_row
NEGATIVE_SLUG.bend=the_recorded_slug_is_the_declared_or_the_discovered
NEGATIVE_QUANT.bend=no_part_of_a_quantised_snapshot_is_optional
NEGATIVE_INPUT.bend=the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it
NEGATIVE_FRESH.bend=a_done_row_is_skipped_exactly_when_both_halves_are_on_disk
NEGATIVE_WINDOW.bend=a_relative_byterange_playlist_is_never_windowed
NEGATIVE_PLAN.bend=an_expired_row_is_never_warmed
NEGATIVE_DASH.bend=a_dash_only_row_is_never_skipped
NEGATIVE_CLIP.bend=a_non_clip_row_never_enters_the_clip_leg
NEGATIVE_CLIPHOLD.bend=a_clip_is_never_held_back
NEGATIVE_PARKED.bend=an_interactive_resolve_is_never_parked
NEGATIVE_ARRIVAL.bend=a_pending_earlier_chunk_holds_every_later_one
NEGATIVE_TERMINAL.bend=resumable_work_is_never_terminal
NEGATIVE_RANGE.bend=a_stated_range_is_fetched_as_a_range
NEGATIVE_KICKCLIP.bend=a_kick_clip_is_warmed
NEGATIVE_WARMROUTE.bend=a_twitch_row_is_warmed
NEGATIVE_HANDOVER.bend=a_seek_past_the_prefix_falls_through_to_cold
NEGATIVE_WARMTIER.bend=no_row_is_both_warm_and_cold
NEGATIVE_ADJACENCY.bend=a_broken_counter_hides_a_real_neighbour
EOF
)"
EXPECTED_CONTROL_FILES="$(printf '%s\n' "$EXPECTED_CONTROLS" | sed 's/=.*//' | sort)"
GOT_CONTROL_FILES="$( ( cd "$REPO_WIN/bend_core" && ls NEGATIVE*.bend ) 2>/dev/null | sort)"
if [ "$GOT_CONTROL_FILES" != "$EXPECTED_CONTROL_FILES" ]; then
  echo "FAIL: the negative-control set drifted from the pinned list."
  echo "--- expected (pinned) ---"; printf '%s\n' "$EXPECTED_CONTROL_FILES"
  echo "--- found in bend_core ---"; printf '%s\n' "$GOT_CONTROL_FILES"
  exit 3
fi

# The control list is fed with a heredoc, NOT `... | while read`: a pipe would run
# the loop in a subshell, so `exit 3` inside it would exit only the subshell and
# the gate would carry on as if the control had passed.
while IFS='=' read -r NEG NEG_LAW; do
  [ -n "$NEG" ] || continue
  NEG_OUT="$(run_bend "$NEG")"
  NEG_STATUS=$?
  if echo "$NEG_OUT" | grep -q "ALL PROOFS CHECK"; then
    echo "FAIL: negative control $NEG checked -- the gate is broken."
    exit 3
  fi
  if ! echo "$NEG_OUT" | grep -q "SOME PROOFS FAIL"; then
    echo "FAIL: $NEG produced no verdict (toolchain problem)."
    echo "$NEG_OUT" | head -20
    exit 4
  fi
  if [ "$NEG_STATUS" -eq 0 ]; then
    echo "FAIL: $NEG printed a failure verdict but exited 0; refusing to trust it."
    echo "$NEG_OUT" | head -20
    exit 4
  fi
  if ! has_location "$NEG_OUT" "$NEG_LAW"; then
    echo "FAIL: $NEG failed WITHOUT naming $NEG_LAW."
    echo "      A parse/type error is not a counterexample -- the control is not a control."
    echo "$NEG_OUT" | head -20
    exit 3
  fi
  echo "PASS: negative control $NEG fails on $NEG_LAW, as it must."
done <<EOF
$EXPECTED_CONTROLS
EOF

# ---------------------------------------------------------------------------
# E11.5 PROOF-STATE GUARD (exit 5 / 6)
#
# A green verdict on the file AS WRITTEN is blind to two silent changes:
#
#   * a law DELETED or renamed -- nothing checks it any more, yet the file is
#     still internally consistent and still prints ALL PROOFS CHECK;
#   * a proof body EMPTIED -- a proof of a weaker statement is still a proof,
#     and `law` + `def` with a gutted body can still check.
#
# The first is closed by pinning the `law` INVENTORY. The second by building a
# tampered copy with one proof body deleted and requiring the verdict to DIFFER
# -- if a gutted proof still checks, the gate is not reading proof state at all.
# ---------------------------------------------------------------------------

# (a) INVENTORY. Adding a law requires extending this list, which is the review
# checkpoint; deleting or renaming one changes the set and fails the gate.
EXPECTED_LAWS="$(cat <<'EOF'
judge_deadline_never_fires_both
judge_deadline_judges_silence_by_the_first_output_time
judge_deadline_reports_silence_when_nothing_arrived
retry_attempts_advance_on_the_same_media
retry_attempts_reset_on_a_different_media
retry_attempts_reset_on_a_fresh_failure
retry_decides_is_the_session_silence
retry_does_not_escalate_on_the_playback_silence
retry_does_not_escalate_on_the_session_timeout
retry_escalates_on_the_session_silence
choose_nothing_when_no_candidate_exists
choose_the_better_rank_when_both_exist
choose_the_candidate_that_exists
choose_the_second_candidate_when_only_it_exists
warm_plan_dedupes_exactly_the_duplicate
warm_plan_keeps_exactly_the_url_that_is_not_a_duplicate
warm_plan_never_keeps_a_duplicate
gate_armed_never_refuses_a_playable_rung
gate_serves_exactly_the_armed_rung
gate_open_always_continues
gate_refuses_exactly_the_armed_empty_hand
a_frozen_platform_is_never_claimed_as_warmed
an_open_platform_is_always_claimed
a_warm_plan_claims_exactly_the_rows_it_did_not_skip
a_frozen_platform_never_starts_a_youtube_warm
an_under_floor_pull_is_dead
a_pull_at_the_floor_is_alive
a_stall_at_the_threshold_parks_the_row
a_stall_below_the_threshold_backs_off
a_stall_never_ends_the_row
a_declared_slug_is_never_replaced
the_recorded_slug_is_the_declared_or_the_discovered
the_page_window_keeps_a_dated_row_exactly_inside_it
the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it
a_channel_is_pending_until_its_attempt_is_fresh
no_part_of_a_quantised_snapshot_is_optional
a_done_row_is_skipped_exactly_when_both_halves_are_on_disk
a_done_row_with_a_missing_half_is_never_skipped
the_done_decision_is_exactly_one_outcome
a_vod_playlist_is_stored_exactly_when_the_caller_knows_it_is_a_vod
the_default_path_never_stores_a_live_shaped_playlist
a_relative_byterange_playlist_is_never_windowed
the_window_decision_is_the_length_without_a_relative_range
a_window_never_serves_a_position_it_starts_after
the_serving_decision_is_the_start_at_or_before_and_the_cover
an_expired_row_is_never_warmed
a_fresh_row_is_never_warmed_again
a_plan_row_is_never_warmed_and_skipped_or_deferred
the_plan_outcome_is_the_warm_row
a_dash_only_row_is_never_skipped
a_captured_row_is_never_warmed
a_row_with_no_source_is_always_skipped
the_skip_decision_is_the_captured_or_unwarmable_row
a_served_clip_row_is_never_skipped_uncaptured
a_captured_clip_is_never_warmed
a_non_clip_row_never_enters_the_clip_leg
the_clip_decision_is_the_uncaptured_clip_on_a_served_platform
a_clip_is_never_still_recording
a_playlistless_long_row_is_still_recording
the_still_recording_decision_is_the_long_row_without_a_playlist
an_interactive_resolve_is_never_parked
a_dry_budget_parks_background_work
the_parking_decision_is_an_auto_request_with_a_dry_budget
a_pending_earlier_chunk_holds_every_later_one
a_chunk_whose_turn_has_come_is_emitted
the_emit_decision_is_rows_and_no_waiting_chunk
resumable_work_is_never_terminal
work_with_nothing_to_resume_is_terminal
the_terminal_verdict_is_the_absence_of_a_resume
a_stated_range_is_fetched_as_a_range
a_segment_without_a_range_is_the_whole_body
the_fetch_honours_exactly_what_was_stated
a_kick_clip_is_warmed
a_non_clip_row_never_enters_the_clip_leg_on_a_served_platform
the_clip_warm_is_the_served_clip
a_youtube_row_is_warmed
a_twitch_row_is_warmed
a_kick_row_is_warmed
the_hover_warm_never_fires_without_a_row
the_hover_warm_is_the_capability_and_the_row
a_seek_inside_the_prefix_is_served_from_the_head
a_seek_past_the_prefix_falls_through_to_cold
the_head_leg_never_answers_without_bytes
every_row_is_warm_or_cold
no_row_is_both_warm_and_cold
a_row_without_bytes_is_never_warm
inside_the_prefix_the_tier_answers_warm
past_the_prefix_the_tier_answers_cold
a_broken_counter_hides_a_real_neighbour
a_consecutive_counter_is_not_an_admission
the_admission_is_the_media_adjacency
EOF
)"
GOT_LAWS="$(grep -E '^law[[:space:]]+' "$REPO_WIN/bend_core/LAWS.bend" \
  | sed -E 's/^law[[:space:]]+([^:]+):.*/\1/' | sort)"
EXPECTED_SORTED="$(printf '%s\n' "$EXPECTED_LAWS" | sed '/^$/d' | sort)"
if [ "$GOT_LAWS" != "$EXPECTED_SORTED" ]; then
  echo "FAIL: LAWS.bend law inventory drifted from the pinned list."
  echo "--- expected (pinned) ---"
  printf '%s\n' "$EXPECTED_SORTED"
  echo "--- found in LAWS.bend ---"
  printf '%s\n' "$GOT_LAWS"
  exit 5
fi
echo "PASS: law inventory matches the pinned $(printf '%s\n' "$GOT_LAWS" | grep -c . ) laws."

# (a2) SPLIT ASSERTION. If the proofs were ever moved back into the claim file,
# `bend --verdict LAWS.bend` would print ALL PROOFS CHECK and the review
# separation the split buys would be gone -- while every other assertion here
# stayed green. So the claim file must report its laws as OPEN claims: bend
# counts them ("N TODOs found", measured on 2.0.39). Witnessed red: the
# pre-split LAWS.bend from git HEAD prints `ALL PROOFS CHECK`, rc=0 (probe run
# 2026-10-28, G:\Temp\opencode\bend-revert-probe), so this branch does fire on
# the real regression it is written for.
#
# A PARTIAL move -- one proof back into the claim file while PROOF.bend keeps
# its def -- is caught one file earlier by bend itself, measured the same day:
# `- expected : a fresh name (Laws is an import's alias)`, because the claim
# file now exports `Nat.is_le_refl` and PROOF.bend's `def Laws.Nat.is_le_refl`
# would collide with it. That is why there is no separate "count is exactly N"
# assertion here: it would be a branch no mutation can reach.
CLAIMS_OUT="$(run_bend LAWS.bend)"
CLAIMS_STATUS=$?
if echo "$CLAIMS_OUT" | grep -q "ALL PROOFS CHECK"; then
  echo "FAIL: LAWS.bend checks on its own -- proofs leaked back into the claim file."
  exit 2
fi
if ! echo "$CLAIMS_OUT" | grep -q "TODOs found"; then
  echo "FAIL: LAWS.bend produced no open-claim count (toolchain problem)."
  echo "$CLAIMS_OUT" | head -20
  exit 4
fi
if [ "$CLAIMS_STATUS" -eq 0 ]; then
  echo "FAIL: LAWS.bend exited 0 while claiming open TODOs; refusing to trust it."
  exit 4
fi
echo "PASS: LAWS.bend alone reports its laws as open claims: $(echo "$CLAIMS_OUT" | grep 'TODOs found' | head -1)"

# (a3) MIRROR COVERAGE (exit 7). The kernel proves the MODEL; only a mirror
# binds the model to production, and a law no mirror names is evidence of
# nothing. Measured 2026-11-09: `warm_plan_dedupes_exactly_the_duplicate` HAD a
# law-named arm that asserted only `deduped <= planned` -- it stayed green under
# a classifier that never dedupes. Nothing mechanical can tell a strong arm from
# a weak one; what this check refuses is the state where the binding does not
# exist at all, which is the state a law added today reaches by default.
#
# Coverage is by NAME: every pinned law must appear literally in a mirror file
# (`src/*.test.ts`, `backend/tests/*law*.py`). The paths are relative to the
# repo root and contain no spaces; the unquoted `$MIRROR_FILES` is the file list
# grep should read, not a word to match.
MIRROR_FILES="$(cd "$REPO_WIN" && ls src/*.test.ts backend/tests/*law*.py 2>/dev/null)"
if [ -z "$MIRROR_FILES" ]; then
  echo "FAIL: no mirror files found (src/*.test.ts, backend/tests/*law*.py)."
  exit 7
fi
UNMIRRORED=""
while IFS= read -r LAW; do
  [ -n "$LAW" ] || continue
  # shellcheck disable=SC2086  # intentional: $MIRROR_FILES is the file list
  if ! ( cd "$REPO_WIN" && grep -qF -- "$LAW" $MIRROR_FILES ); then
    UNMIRRORED="$UNMIRRORED $LAW"
  fi
done <<EOF
$EXPECTED_SORTED
EOF
if [ -n "$UNMIRRORED" ]; then
  echo "FAIL: laws with no mirror test (no production function is bound to them):$UNMIRRORED"
  echo "      A law proves a statement over the model. Without a mirror it says nothing about this app."
  exit 7
fi
echo "PASS: every pinned law is named by a mirror test ($(printf '%s\n' $MIRROR_FILES | grep -c .) files scanned)."

# (b) PROOF-STATE TAMPER PROBES. Two tampered copies, because "the proof is gone"
# and "the proof is there but empty" are DIFFERENT edits, and a gate that claims
# to read proof state must refuse both. They are built from PROOF.bend, because
# that is where the proofs live since the P0.42 split. Measured on 2.0.39:
#
#   copy A: the body of `def Laws.choose_the_candidate_that_exists` replaced by
#           one that PROVES THE OPPOSITE (the `True{}` arm answers `False{}`)
#           -> SOME PROOFS FAIL, Location: Laws.choose_the_candidate_that_exists,
#              "- expected : {True{} == True{} : Bool} / observed : Bool"
#   copy B: `def Laws.judge_deadline_never_fires_both` kept, body replaced by the
#           bare `{==}`
#           -> SOME PROOFS FAIL, Location: Laws.judge_deadline_never_fires_both,
#              "- expected : Bool.and(...) / observed : False{}"
#
# (both outputs re-measured on 2.0.39 in this repository, 2026-11-08)
#
# The Location form changed with the split: bend names the DEF, alias included,
# not the bare law name. That is why the expected names below carry `Laws.`.
#
# (an earlier revision of this gate ran only copy A while its prose claimed "one
#  proof body deleted" -- the probe tested less than the sentence beside it, so
#  the sentence was the thing that had to change.)
#
# The copies live next to PROOF.bend (dot-prefixed, so `git status` stays clean)
# because BOTH toolchain branches `cd` into bend_core and read them there. The
# name carries $$ so two concurrent gate runs cannot clobber each other's copy
# mid-verdict. Cleanup is on EXIT, and HUP/INT/TERM force an exit first so an
# interrupted run (Ctrl-C, a CI cancel) still removes them -- SIGKILL cannot be
# trapped, so a -9 leaves the two dot-files behind; they are harmless and
# dot-prefixed, and `git status` stays clean either way.
PROOF_SRC="$REPO_WIN/bend_core/PROOF.bend"
TAMPER_A_REL=".bend-tamper-a-$$.bend"
TAMPER_B_REL=".bend-tamper-b-$$.bend"
TAMPER_A="$REPO_WIN/bend_core/$TAMPER_A_REL"
TAMPER_B="$REPO_WIN/bend_core/$TAMPER_B_REL"
cleanup_tamper() { rm -f "$TAMPER_A" "$TAMPER_B"; }
trap cleanup_tamper EXIT
# Force an exit on the catchable signals so the EXIT trap above actually runs.
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Copy A: one proof body replaced by one that PROVES THE OPPOSITE. The
# mutation must be a proof-level failure with a NAMED Location, so it cannot be
# confused with a parse error. Measured on 2.0.39 in this repository: the
# `True{}` arm becomes `False{}` and the kernel answers
# "- expected : {True{} == True{} : Bool} / observed : Bool" at
# "Location: Laws.choose_the_candidate_that_exists".
#
# WHY NOT "DELETE THE PROOF DEF" (the probe consultgpt uses): in this repo a
# deleted proof def leaves the LAW unproved, and bend reports that as
# "Error: 1 TODO found." -- a count, with NO Location. A count cannot name the
# law, so it cannot be asserted on, and the older probe shape would have
# degraded this guard into "the file no longer checks" (which a typo would
# also cause). The mutation below fails AT the law instead, which is what the
# guard needs to read proof state.
awk '{ if ($0 ~ /^def Laws[.]choose_the_candidate_that_exists/) { print; print "  match a_best:"; print "    case True{}:"; print "      False{}"; print "    case False{}:"; print "      False{}"; skip=1; next }
       if (skip==1) { if ($0 ~ /^[^ \t]/) { skip=0 } else next }
       print }' \
  "$PROOF_SRC" > "$TAMPER_A"

# Copy B: the proof body is GUTTED (kept, but replaced by the bare `{==}`).
# Measured on 2.0.39 in this repository: the kernel answers
# "- expected : Bool.and(...) / observed : False{}" at
# "Location: Laws.judge_deadline_never_fires_both" -- the proof exists but no
# longer discharges the statement, which a "the file still checks" gate would
# accept.
awk '{ if ($0 ~ /^def Laws[.]judge_deadline_never_fires_both/) { print; print "      {==}"; skip=1; next }
       if (skip==1) { if ($0 ~ /^[^ \t]/) { skip=0 } else next }
       print }' \
  "$PROOF_SRC" > "$TAMPER_B"

# tamper_probe <label> <local-copy> <rel-name> <must-mention> <expected-location>
# Failure must be proof-level (a NAMED Location), not a parse/type error, for the
# same reason the negative controls must be: "it failed" is not evidence.
tamper_probe() {
  local probe_label="$1" probe_file="$2" probe_rel="$3" probe_must="$4" probe_loc="$5"
  local out status
  if [ -z "$probe_must" ]; then
    echo "FAIL: tamper probe $probe_label was given an empty must-mention; that guard would be vacuous."
    exit 6
  fi
  if cmp -s "$probe_file" "$PROOF_SRC"; then
    echo "FAIL: tamper probe $probe_label could not build a changed copy (the awk pattern is stale)."
    exit 6
  fi
  out="$(run_bend "$probe_rel")"
  status=$?
  if echo "$out" | grep -q "ALL PROOFS CHECK"; then
    echo "FAIL: tamper probe $probe_label STILL checked -- the gate does not read proof state."
    echo "$out" | head -20
    exit 6
  fi
  if ! echo "$out" | grep -q "SOME PROOFS FAIL"; then
    echo "FAIL: tamper probe $probe_label produced no verdict (toolchain problem)."
    echo "$out" | head -20
    exit 6
  fi
  if [ "$status" -eq 0 ]; then
    echo "FAIL: tamper probe $probe_label printed a failure verdict but exited 0; refusing to trust it."
    exit 6
  fi
  if ! printf '%s\n' "$out" | grep -qF "$probe_must"; then
    echo "FAIL: tamper probe $probe_label failed without mentioning $probe_must -- wrong failure."
    echo "$out" | head -20
    exit 6
  fi
  if ! has_location "$out" "$probe_loc"; then
    echo "FAIL: tamper probe $probe_label failed WITHOUT a named Location ($probe_loc)."
    echo "      A parse/type error would satisfy 'it failed' while testing nothing."
    echo "$out" | head -20
    exit 6
  fi
  echo "PASS: tamper probe $probe_label is detected (proof state is checked, not assumed)."
  rm -f "$probe_file"
}

tamper_probe A "$TAMPER_A" "$TAMPER_A_REL" "Laws.choose_the_candidate_that_exists" "Laws.choose_the_candidate_that_exists"
tamper_probe B "$TAMPER_B" "$TAMPER_B_REL" "Laws.judge_deadline_never_fires_both" "Laws.judge_deadline_never_fires_both"
trap - EXIT INT TERM HUP

if [ "${1:-}" = "-v" ]; then
  echo "== witnesses (PROOF.bend) =="
  run_witness
fi

echo "== gate green =="
