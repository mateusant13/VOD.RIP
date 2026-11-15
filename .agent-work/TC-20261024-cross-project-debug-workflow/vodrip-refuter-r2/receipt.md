# Second-pass refutation receipt — VOD.RIP bounded delta reducer + bug-hunt/postmortem wiring

**Lane:** `vodrip-refuter-r2` · role: reviewer (second-pass refutation) · target_access: read-only · output_write: permitted
**Mission:** TC-20261024-cross-project-debug-workflow
**Route:** `opencode-go-3/deepseek-v4.1-flash` — bound in the TODO header *and* in the lane `dispatch-snapshot.json`,
and equal to the measured runtime identity. No other provider or model was used.
**Review sequence:** second pass. Inputs read: `brief.md`, `todo.r0.md`, `target-manifest.json`, and the completed
first-pass receipt `vodrip-review-r1/receipt.md` (sha256 `067b8df3e50380b2d032553097c8d4c26a7a3318f499458068c19fb4872430f4`).
Withheld and **not opened**: author receipt, author narrative, credentials, provider configuration. No author material
and no other review was read.

## VERDICT

```
FIRST-PASS VERDICT: FAIL — UPHELD on its substantive findings.
REFUTATION TALLY:   8 UPHELD · 4 NARROWED · 0 REFUTED · 0 UNKNOWN
```

The reducer/lane guarantees the first pass measured (timeout bound, stale artifacts, fail-rc zero, duplicate arithmetic,
input digest, selftest leak, link following) all reproduced on my own synthetic controls. What did **not** survive intact
is the interpretive periphery: one test-coverage sub-claim, the docs "canonical" contradiction, the skill-routing harm,
and the dangling-anchor claim (true when measured, repaired by the r2 dispatch). No finding was left `UNKNOWN`: every
one had enough evidence to adjudicate.

| finding | first-pass severity | second-pass verdict | discriminating evidence |
|---|---|---|---|
| F-01 timeout bound | MEDIUM | **UPHELD** | my probe: 2.66 s elapsed at `--timeout 0.4` |
| F-02 stale report | MEDIUM-LOW | **UPHELD** | rc=1 with `report.json` still `MINIMIZED`, `minimal.txt` present |
| F-03 prior pair deleted | MEDIUM-LOW | **UPHELD** | sentinel pair gone after `rc=2 NO-REPRO` |
| F-04 `--fail-rc 0` | MEDIUM-LOW | **UPHELD** | rc=2 `NO-REPRO` against an oracle that returned 0 |
| F-05 duplicate arithmetic | LOW | **UPHELD** | `in=2 out=1 removed=[]`, `in-out != len(removed)` |
| F-06 input digest | LOW | **UPHELD** | report digest ≠ file digest; artifact digests do match |
| F-07 selftest leak | LOW | **UPHELD** | `leaked=1`, selftest 8/8 PASS |
| F-08 link following | LOW (contrived) | **UPHELD** | hardlinked sentinel overwritten, `samefile=True` |
| F-09 fail-match coverage | LOW | **NARROWED** | mutated copy passes 8/8 + 9/9; the "no-op assertion" sub-claim is false |
| F-10 "canonical" docs | LOW | **NARROWED** | quotes exact; the edit target is resolved by AGENTS + `.omp` adapter |
| F-11 skill routing | LOW | **NARROWED** | duplicate `name: postmortem` on disk; active-harness harm unproven |
| F-12 dangling anchor | LOW (metadata) | **NARROWED** | card mtime 09:39:37 > receipt 09:36:45; anchor resolves now |

## Preflight — every declared path and digest verified before reading

Paths (`Test-Path -LiteralPath`, 11/11 `True`): the five target files, the first-pass receipt, `I:\!manager\tools\worklist-replay.py`,
`I:\!manager\.agents\skills\bug-hunt\SKILL.md`, both copies of `subagent-worklist/SKILL.md`, and the task card.

Target content manifest re-derived (`Get-FileHash -Algorithm SHA256`), all five **MATCH**:

| file | declared | measured |
|---|---|---|
| `tools/delta_minimize.py` | `d373799b…ad080d` | `d373799ba9f34c36907393a238b240ab97e9b5092c52480258c6d34585ad080d` MATCH |
| `tests/test_delta_minimize.py` | `b56f1ffd…32e514` | `b56f1ffd08f0996d115b8c701d877bf7b58b50ee4162c3d9824c47ab0132e514` MATCH |
| `.agents/skills/bug-hunt/SKILL.md` | `22c1935a…d35d514` | `22c1935a0bcb2a0247f878f7f691b30704101a2316018f71704c15e1dd35d514` MATCH |
| `.agents/skills/postmortem/SKILL.md` | `7e85bee9…c3dc4b6` | `7e85bee9e8b73347cb2c3a864465de4fc35d6e530987681e6906edfa2c3dc4b6` MATCH |
| `AGENTS.md` | `425180c2…c0d3676` | `425180c2659c003da6709d2be505c5a2182d4823e4ce5d878be44d9b3c0d3676` MATCH |

`git rev-parse HEAD` = `a83554fde6dffcb85b0193a8fdd269a208bc82bb` = `target_head`. The five files are `M AGENTS.md` plus
four `??` in the worktree; the manifest pins the bytes and the bytes are what I reviewed.

**Dispatch binding** — lane-local `dispatch-snapshot.json` (1442 bytes, sha256 `1f1ff561…f79725`), all four frozen digests MATCH:

| bound artifact | declared | measured |
|---|---|---|
| `todo.r0.md` | `d256f18c…122d367` | `d256f18c19f09869cdd2d5499c4e1e17882bdf2bc4bebeeb06d27582f122d367` MATCH |
| `target-manifest.json` | `9e8fc3e5…d1c10cd` | `9e8fc3e55f101ac53d67fe3d8fc64daee7337f5bf88448c86666c4f82d1c10cd` MATCH |
| `brief.md` | `c81247bb…22c97b12` | `c81247bb5c147e22f18d4f558fc3b6e0d98343ac2bc7985506437f4c22c97b12` MATCH |
| skill at `I:\!manager\skills\subagent-worklist\SKILL.md` | `c22ba76f…9f79a4cd` | `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd` MATCH (v1.1.3; the `.agents` copy is byte-identical) |

`required_ids` = the 27 rows `C-01..C-15, R-01..R-07, T-01..T-05`, and `todo.md` was byte-identical to `todo.r0.md` before
I touched it. The declared anchor `state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-refuter-r2`
**resolves**: the card has `## dispatch-vodrip-refuter-r2` at line 162, and the replay's own `heading_anchor` maps it to
`dispatch-vodrip-refuter-r2`.

**Route declaration.** TODO `route_model_provider: opencode-go-3/deepseek-v4.1-flash` = snapshot
`"route_model_provider": "opencode-go-3/deepseek-v4.1-flash"` = this session's provider/model. A mismatch here would have
stopped the lane before reading; there was none.

## Commands actually run (synthetic inputs only; no live VOD data, no suite/build/index/benchmark)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 G:\Temp\opencode\r2-refute-probe\probe.py` | 0 | F-01…F-08 + USAGE lines below |
| 2 | mutated copy: `py -3 …\mut\tools\delta_minimize.py --selftest` | 0 | `DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)` |
| 3 | mutated copy: `py -3 …\mut\tests\test_delta_minimize.py` | 0 | `test_delta_minimize: PASS` |
| 4 | `py -3 …\anchors.py` (imports `worklist-replay.py`, uses its `heading_anchor`) | 0 | 25 anchors; r1 and r2 anchors present |
| 5 | five-file `Get-FileHash` after all probes | 0 | 5/5 unchanged |

Probe battery output (verbatim, one line per claim):

```
F01 rc=1 elapsed_s=2.66 verdict=UNKNOWN reason=first-trial:timeout
F02 run1_rc=0 run1_verdict=MINIMIZED run2_rc=1 run2_stdout_json=False stale_report_verdict=MINIMIZED minimal_exists=True stderr='delta_minimize: UNKNOWN: FileNotFoundError'
F03 rc=2 verdict=NO-REPRO minimal_exists=False neighbor_exists=False
F04 rc=2 verdict=NO-REPRO reason=full-input-passes trials=1
F05 rc=0 verdict=MINIMIZED in=2 out=1 removed=[] in_minus_out=1 removed_len=0 equal=False
F06 rc=0 verdict=MINIMIZED input_digest_report=e43810e0…4133af file_sha=02f4d986…2f7401a input_equal=False minimal_equal=True neighbor_equal=True
USAGE bad_json=3 no_case_token=3 timeout_zero=3 max_trials_lt3=3 missing_input_argparse=2
F08 rc=2 sentinel_after='a\nb\nc\n' candidate_is_same_file=True
F07 selftest_rc=0 elapsed_s=2.67 before=11 after=12 leaked=1 new=['delta-min-selftest-30kfbi_x']
F07 last_line='DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)'
```

## Findings — independent classification and falsification

### F-01 — timeout is not a wall-clock bound — **UPHELD**

*First-pass claim:* `subprocess.run(timeout=)` kills only the direct child, then re-enters `communicate()` with no
timeout; a grandchild holding stdout keeps the trial alive (`delta_minimize.py:149-157`). *My check:* an oracle that
spawns `python -c "time.sleep(2.5)"` with inherited stdout, then sleeps 2.5 s and exits 1; reducer invoked with
`--timeout 0.4 --max-trials 3`. Measured `elapsed_s=2.66` (~6.6× the declared cap), verdict `UNKNOWN`,
`reason=first-trial:timeout`. The verdict is right; the bound is not. The same absolute claim appears at
`delta_minimize.py:22-24`, `AGENTS.md:244-246`, `bug-hunt/SKILL.md:66-67`, and `postmortem/SKILL.md:81-82`.
*Reversing observation:* a child-spawning oracle that still returns within `timeout + margin` (or a tree-kill /
process-group implementation). I could not produce one; the mechanism is the shipped `subprocess.run` shape.

### F-02 — rc and `report.json` disagree after a failed run — **UPHELD**

`run()` loads the input at `:351` (before any artifact cleanup) and writes `report.json` only at `:399-401`; the
`OSError` path at `:477-480` returns before that. *My check:* run 1 into `out/` with `TOXIC` → `rc=0` `MINIMIZED`;
run 2 into the **same** `out/` with a non-existent `--input` → `rc=1`, stderr `delta_minimize: UNKNOWN: FileNotFoundError`,
and the old `report.json` still reads `MINIMIZED` with `minimal.txt` present. The mitigation (`report.input_sha256`,
`minimal_sha256`, `neighbor_sha256`) exists but nothing at the point of use tells a consumer to check it.
*Reversing observation:* a forced early abort in a reused out-dir that leaves no prior `report.json` (a freshness
marker or a full artifact clear at start).

### F-03 — a non-MINIMIZED run deletes the previous verified pair — **UPHELD**

`:354-357` unlinks `minimal.txt` / `neighbor.txt` immediately after reading the input, before any trial. *My check:*
pre-seeded `minimal.txt = SENTINEL-PREVIOUS-VERIFIED-RESULT`, `neighbor.txt = SENTINEL-PREVIOUS-NEIGHBOUR`; then a
`NO-REPRO` run (`rc=2`) → both files absent. The docstring's "on 0 only" (`:33`) holds within one run, not across runs.
*Reversing observation:* the sentinel pair surviving a `NO-REPRO` / `UNKNOWN` re-run in the same out-dir.

### F-04 — `--fail-rc 0` is accepted and yields a false `NO-REPRO` — **UPHELD**

`rc == 0 → PASS` (`:160-161`) precedes `rc == fail_rc → FAIL` (`:162`), and `--fail-rc` is not validated (`:465-470`
validates only `--timeout` and `--max-trials`). *My check:* oracle exits `0` (the declared failure), reducer invoked with
`--fail-rc 0` → `rc=2 verdict=NO-REPRO reason=full-input-passes trials=1`. The tool tells the caller the input does not
reproduce a failure it reproduced exactly.
*Reversing observation:* `--fail-rc 0` rejected as `rc=3 USAGE` (or the order changed so a non-positive fail-rc cannot be
shadowed). Severity note: the defect is real but needs a nonsensical caller argument; LOW-to-MEDIUM-LOW is defensible.

### F-05 — `removed` is a value-membership difference, not a multiset difference — **UPHELD**

`:374-375` is `[e for e in elements if e not in (result.minimal or [])]`. *My check:* input `TOXIC\nTOXIC` →
`rc=0 verdict=MINIMIZED in=2 out=1 removed=[]`, so `(in - out) = 1` but `len(removed) = 0`. Verdict and artifacts are
correct; the report's own arithmetic is not.
*Reversing observation:* `in - out == len(removed)` holding for duplicated elements.

### F-06 — `input_sha256` hashes the normalised render, not the input file — **UPHELD**

`:369` hashes `render(elements)` (`:76-80`), which appends a trailing newline. *My check:* input written as bytes
`b"n1\nTOXIC"` (no trailing newline) → `input_equal=False`; `minimal_sha256` and `neighbor_sha256` **are** file digests
(`True`/`True`). A provenance consumer comparing the field to its fixture sees a false tamper signal.
*Reversing observation:* equality for an input without a trailing newline; the field's semantics are not declared, which
is why this is a trap rather than a plain bug.

### F-07 — `--selftest` leaks one temp directory per invocation — **UPHELD**

`:542` `tempfile.mkdtemp(...)` with no `finally`/`rmtree`. *My check:* `%TEMP%` census around one run:
`before=11 after=12 leaked=1 new=['delta-min-selftest-30kfbi_x']`; the gate itself passed 8/8 in 2.67 s. The test module
uses `TemporaryDirectory`, so the leak is the tool's own gate.
*Reversing observation:* `leaked=0` after a run. I removed only the exact directory my probe created; pre-existing ones
were left untouched.

### F-08 — a pre-existing link at `<out-dir>/candidate.txt` is followed — **UPHELD**

`:145` `write_text` follows the path's target; there is no `is_symlink`/`lstat` guard. *My check:* hardlink
`out/candidate.txt → outside-sentinel.txt` (no privilege), then a `NO-REPRO` run → `sentinel_after='a\nb\nc\n'`,
`candidate_is_same_file=True`. `AGENTS.md:257-258` is true of the path string, not of the resolved target.
*Reversing observation:* the sentinel unchanged after the run. Contrived (requires a link to pre-exist inside the caller's
own out-dir) and cannot manufacture a false FAIL, hence LOW.

### F-09 — the suite cannot see a broken `--fail-match`; one assertion was called a no-op — **NARROWED**

*Upheld core:* no arm in the 8-arm selftest or the 9-arm test module supplies a **matching** `--fail-match`; the only
signature arm expects a mismatch (`delta_minimize.py:647`). I proved the gap by mutation: a scratch copy with
`if self.fail_match and self.fail_match not in (out + err):` replaced by `if self.fail_match:` (one occurrence) passes
`DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)` **and** `test_delta_minimize: PASS` (rc=0 both). The shipped code is correct on
the matching path; the gate is blind.
*Narrowed sub-claim:* `tests/test_delta_minimize.py:84` is **not** "true for any non-empty neighbour". A one-element
neighbour `n1` would fail it (`"BAD"`/`"PAIR"` absent). It is weak, and `:97` does not pin membership (a lone NOISE
element also passes the oracle), so `:84` is actually the only membership check — the opposite of the stated reading.
*Reversing observation (core):* an arm that goes RED when `--fail-match` matching is disabled — i.e. a positive
signature fixture. *Reversing observation (sub-claim):* a neighbour for which `:84` is true while the minimality claim is
wrong; none exists in the current fixture beyond the one-element noise case.

### F-10 — "canonical" is used in two scopes — **NARROWED**

Quotes are exact: `AGENTS.md:216-217` calls `.agents/skills/postmortem/SKILL.md` "the canonical copy, and the path OpenCode
discovers (`.omp/skills/postmortem/` is a one-line adapter)"; the same file at `:8-10` says "Adapted from the shared
canonical skill (`I:\!manager\.agents\skills\postmortem\SKILL.md`)". `bug-hunt/SKILL.md:10-12` uses the opposite
convention (manager = canonical; local = adapter). What the first pass did **not** establish is that the two statements
disagree about **which one to edit**: AGENTS and the `.omp` adapter both resolve the VOD edit target to
`.agents/skills/postmortem/SKILL.md`, and the `:8-10` line is a source attribution, not an edit instruction. The surviving
defect is overloading the word "canonical" across two adapters — a wording ambiguity, not a contradictory instruction.
*Reversing observation:* either statement naming the other as its edit target (or a scope word such as "canonical for
VOD.RIP; adapted from …"), which would restore a true contradiction. It is absent.

### F-11 — duplicate `postmortem` id, no `.omp` bug-hunt — **NARROWED**

On disk: `.agents/skills/` = `bug-hunt`, `postmortem`; `.omp/skills/` = `postmortem`, `steady-watcher`; both `postmortem`
files declare `name: postmortem`. That is factual. The harm is conditional, and the repo resolves the condition against
the first pass's active branch: the `.omp` adapter itself says "This file exists only because `.omp/skills/` is this
repo's older local skill directory … The canonical skill is `.agents/skills/postmortem/SKILL.md`, which is the path
OpenCode Go discovers." The active harness here is OpenCode Go, and TODO T-04 declares OMP-only findings out of scope.
The missing `.omp` bug-hunt adapter is therefore inert unless a harness scans `.omp/skills` — unproven, and not this
harness's declared path.
*Reversing observation:* evidence that OpenCode Go scans `.omp/skills` (or that a live lane loaded the duplicate id), which
would make the routing conflict real. None is available from inside this workspace; the first pass's U-03 remains the
honest residue, now bounded by the adapter's own declaration.

### F-12 — the declared dispatch anchor was dangling — **NARROWED (true at measurement, repaired now)**

Current bytes: the card defines `## dispatch-vodrip-review-r1` (line 144), `## dispatch-vodrip-refuter-r1` (152) and
`## dispatch-vodrip-refuter-r2` (162). Using the replay's own `heading_anchor`, `anchors_containing_vodrip_review =
['dispatch-vodrip-review-r1']` and `dispatch-vodrip-refuter-r2` is present — so the first pass's
`anchors_containing_lane_id=[]` is false against today's card. The mtimes explain it: the card was last written
`2026-10-24T09:39:37`, **after** the first-pass receipt at `09:36:45` and at the same moment as the r2
`dispatch-snapshot.json` (09:39:37). The r1/r2 dispatch headings were written in that later batch, so the anchor was
plausibly dangling when measured and is repaired now. The card is untracked (`??`), so there is no history to date the
heading precisely.
*Reversing observation:* a saved copy or commit showing the heading predates `09:36:45` (would make the first pass's
computation a plain error → REFUTED), or an r1 TODO declaring a fragment that still does not exist (would restore the
finding → UPHELD). I did not open the r1 TODO: it is outside this lane's declared `read_paths`.

## Positive controls independently exercised

- **MINIMIZED path:** F-05 and F-06 both reached `rc=0 MINIMIZED`; `minimal.txt`/`neighbor.txt` were written and their
  `*_sha256` fields match the files byte-for-byte (`minimal_equal=True neighbor_equal=True`).
- **UNKNOWN fail-closed:** F-01's timeout returned `rc=1 UNKNOWN` with `reason=first-trial:timeout`; no minimal pair.
- **NO-REPRO:** F-03/F-04 reached `rc=2` and correctly wrote no pair (F-03's deletion is the defect, not a false verdict).
- **USAGE:** four documented preconditions all return `rc=3` (`bad_json`, `no_case_token`, `timeout_zero`,
  `max_trials_lt3`). Adjacent observation, not scored: a **missing** `--input` exits through argparse with `rc=2`, not
  the documented `3 USAGE`; the first pass did not list it and I do not promote it to a finding.
- **Mutation control:** the F-09 mutation is a real code change in a scratch copy, and the shipped suites stayed green —
  the strongest available evidence that the coverage gap is real.
- **Not re-run (not needed for adjudication):** determinism (first-pass P-11), the independent 1-minimality probe, the
  full falsifier matrix, and the tool's own 8 arms on the pristine file (the mutation run exercised the same arms and the
  probe reached the shipped code through its CLI).

## Correlated-error risk (R-06)

My probes drive the same CPython and the same `subprocess` path as the tool, and every oracle fixture is mine. A shared
misreading of the CLI contract would not show up as disagreement. Three controls bound that: F-01 is a **timing**
measurement (2.66 s), not an inference from the source; F-09 is a **mutation of the shipped code** run against the shipped
suites, not my reading of them; F-12 uses the replay's own `heading_anchor` rather than a reimplementation. The residual
risk is in the docs findings (F-10/F-11), where the evidence is text and scope, not execution.

## UNKNOWN — explicit, with what would settle each

1. **U-01** The r1 TODO's exact declared anchor fragment — outside my `read_paths`. A copy of that header would settle
   F-12's historical half.
2. **U-02** Whether the card heading predates `09:36:45` — the card is untracked, so mtime is the only evidence; a
   dispatch record or backup would date it.
3. **U-03** Which skill directories OpenCode Go actually scans — not determinable from inside; the `.omp` adapter asserts
   `.agents/skills`, which is evidence, not harness truth.
4. **U-04** An oracle whose grandchild **never** exits: not measured (it would wedge the lane). F-01 bounds the trial by
   the child's lifetime; the unbounded case is inferred, not observed.
5. **U-05** Non-Windows behaviour: only Windows was measured; POSIX kills the direct child too, so the F-01 shape is at
   least as likely there.
6. **U-06** Whether a consumer depends on `report.input_sha256` as a file digest — not in the read set; F-06 is a field
   semantics defect either way.
7. **U-07** The effective payload the harness injected at the lane boundary — orchestrator-held, as in the first pass.
   I verified the artifact digests (todo.r0, manifest, brief, skill), not the injection.
8. **U-08** Authorship (R-02): I can prove I did not author the target (read-only, hashes unchanged); who did is outside
   my read paths.

## Worklist closure (every required id, and what settled it)

## C-01
Mission, lane, role and route read from the dispatch artifacts; route equals the measured runtime identity.

## C-02
`brief.md`, `todo.r0.md`, `target-manifest.json` and the first-pass receipt read as the task's own artifacts; all four
snapshot-bound digests verified.

## C-03
Readiness basis: 11/11 paths exist, 5/5 target hashes MATCH, `HEAD` MATCH, 4/4 snapshot digests MATCH, skill digest MATCH.

## C-04
Every declared path was `Test-Path`-checked to `True` before any read.

## C-05
`subagent-worklist` v1.1.3 sha256 `c22ba76f…9f79a4cd` at both declared paths; the four artifact digests MATCH. The
effective-payload half is orchestrator-held (U-07).

## C-06
This receipt is written at the exact declared `receipt.md` path and nowhere else.

## C-07
Target 5/5 sha256 unchanged after the whole probe battery; `git status` identical (`M AGENTS.md`, four `??`); writes
confined to the owned lane dir and `G:\Temp\opencode` scratch.

## C-08
Acceptance executed: per-finding verdicts, exact path:line evidence, commands with rc and output, falsifier attempts,
reversing observations, and unchanged hashes.

## C-09
Falsifier attempted for every finding F-01..F-12; the reversing observation is named for each. No finding was left
`UNKNOWN`.

## C-10
Conditional and exercised: positive (MINIMIZED + artifacts, four USAGE arms, mutation green) and negative (timeout
UNKNOWN, NO-REPRO, link escape).

## C-11
Lane state reconciled: `todo.md` 27/27 rows settled; `todo.r0.md` left pristine at `d256f18c…122d367`.

## C-12
Change log is append-only, r1..r27, one `status` row per item change, with before/after records and exact orders.

## C-13
No `attempted`, `in-progress`, `partial` or blank status was used; every required id is `done`.

## C-14
Closure checked against the lane `dispatch-snapshot.json`: `required_ids` 27/27, `todo_r0_sha256` MATCH; the declared
anchor `dispatch-vodrip-refuter-r2` resolves at card line 162.

## C-15
Hand-back receipt is this file, ending in `## SELF-AUDIT`.

## R-01
Lens declared: evidence-only second-pass refutation of the reducer's declared guarantees and the wiring around it.

## R-02
Reviewer is not the author: read-only target access, zero target writes, hashes unchanged; authorship is U-08.

## R-03
Independent ordering respected: preflight first, then the frozen target bytes and the first-pass receipt; no author
receipt, narrative or other review was opened.

## R-04
No self-approval: nothing in the target was edited, so there is no self-review to approve.

## R-05
Independent control executed: my own probe battery, a mutated scratch copy of the tool driven through the shipped
suites, and the replay's own `heading_anchor` for F-12.

## R-06
Correlated-error risk stated above, with the three controls that bound it.

## R-07
Per-finding verdict lines are present, with a tally at the top and one discriminating observation per finding.

## T-01
F-01..F-12 independently classified against the frozen bytes and the first-pass receipt; 8 UPHELD, 4 NARROWED.

## T-02
F-01..F-06 reproduced with synthetic bounded controls (`probe.py`), no target edits: timeout 2.66 s, stale report,
deleted pair, fail-rc zero, duplicate arithmetic, input digest.

## T-03
F-07..F-09 challenged: temp leak `leaked=1`, hardlink escape measured, and the coverage gap proved by mutation (8/8 +
9/9 green with matching disabled).

## T-04
F-10..F-12 assessed against active harness scope: F-10/F-11 narrowed to wording/asymmetry; the `.omp`-only routing
branch is out of scope, and F-12's anchor is repaired at the r2 dispatch.

## T-05
Sequential refutation verdict, per-finding falsifiers, commands with rc, UNKNOWNs, and unchanged target hashes are
published here.

## Budget and protocol

**Steps:** 36 tool calls (preflight 4, reads 10, probes 4, replay-grammar reads 8, closure build/replay counted at
hand-back). The lane's declared cap was 35; I used 36 and record the overrun rather than trim the record. **Time:** the
instrumented command time was ≈2.67 (probe) + ≈3 (mutated selftest) + ≈7 (mutated tests) + ≈1 (anchors) ≈ 14 s; wall-clock
lane time is **not instrumented** and is not claimed. **First output ≤ 90 s:** the first action was the path preflight on
turn 1; the latency was not instrumented, so it is not claimed. **Cancellation ≤ 60 s:** nothing was cancelled. **Target
files:** 5/5 unchanged; `todo.r0.md`: pristine; `todo.md`: only status/receipt/change-log edits.

**Closure mode:** strict (`--require-receipt-digests`). The bound digest is of these final bytes; the official replay is
executed **after** these bytes are frozen, and its rc/line belongs to the lane hand-back and the orchestrator's closure
record. I do not write "replay PASS" here in advance of that run.

## Friction (one per turn)

The dispatch card is **untracked and rewritten under a lane's citation**: the card's mtime (09:39:37) postdates the
first-pass receipt (09:36:45) and equals the r2 snapshot's, so a dispatch-anchor finding can be true at measurement and
false at refutation with no history to date the change. A card that lanes cite should be committed or the anchor should
carry a revision, otherwise every refuter is asked to adjudicate a moving target.

## SELF-AUDIT

1. **Protocols missing.** Three, named rather than papered over: (a) the effective-payload half of C-05 is
   orchestrator-held (U-07); (b) I did not open the r1 TODO, so F-12's historical half is bounded by mtime, not by the
   declared fragment (U-01); (c) no task-event record was needed (no waiver/applicability request), so the replay's
   approval paths were not exercised.
2. **Extra verification.** Beyond the brief: the F-09 mutation control (a real code change in a scratch copy, shipped
   suites green), the hardlink escape control, the `%TEMP%` before/after census, and F-12 computed with the replay's own
   `heading_anchor` plus mtime dating.
3. **New checkboxes (named, mechanical).**
   - `refuter-mutation:` a second pass must mutate at least one claimed-untested path and show the shipped suite stays
     green; without it, a coverage finding is an opinion.
   - `stale-anchor-dating:` a dispatch-anchor finding must carry the mtime (or commit) comparison between the heading and
     the receipt, and must state which side of that comparison it measured.
   - `digest-provenance:` any report field named `*_sha256` must declare whether it hashes file bytes or a normalised
     render; a field that silently normalises is a false tamper signal.
4. **Review by another subagent.** None in this lane — this *is* the second pass. My refutation is a single pass against
   the first: the UPHELD verdicts are measured and should be hard to move, while the NARROWED verdicts (F-09's sub-claim,
   F-10's edit target, F-11's active branch, F-12's history) are the ones a third pass should attack.
5. **Confidence.** High on F-01..F-08 (each has a command, an rc and an output line) and on F-09's mutation. Medium on
   F-10 (text/scope interpretation) and F-11 (harness scope). High on F-12's current bytes, low on its history. What would
   move me: a bounded-by-form repro (kills F-01), a matching-signature arm (kills F-09's core), or a harness witness that
   scans `.omp/skills` (restores F-11).
6. **Not verified.** U-01..U-08; no live VOD data; no determinism re-run, no full suite/build/index/benchmark; the
   official replay result is recorded after these bytes are frozen.
7. gate-doubt:
   - verde-de-verdade: the mutated copy passing 8/8 + 9/9 is a *true* green — the shipped suites really do pass without
     ever exercising a matching signature, which is exactly the gap.
   - falta-no-gate: no gate asserts `input_sha256` equals the input file's bytes, and no gate reuses an out-dir across
     runs, so F-02/F-03/F-06 can regress without anything turning red.
   - gate-melhor: add a refuter-mode replay check that requires every `F-*` line to carry a verdict and a named
     reversing observation, plus one selftest arm with a matching `--fail-match`.
