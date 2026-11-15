# vodrip-delta-minimize-r1 — receipt

**Task:** TC-20261024-cross-project-debug-workflow
**Lane:** vodrip-delta-minimize-r1 · role worker · output_write permitted
**Route:** opencode-go-4 / deepseek-v4.1-flash (only route used)
**Target:** `C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP` @ `a83554fde6dffcb85b0193a8fdd269a208bc82bb`
**Date:** 2026-10-24 · **State:** spawned → returned
**review:** skipped (orchestrator discretion, `review_sequence: n/a` in the dispatched TODO; no reviewer input was declared)

## Measured at start

| fact | value | how |
|---|---|---|
| target HEAD | `a83554fde6dffcb85b0193a8fdd269a208bc82bb` | `git rev-parse HEAD` |
| baseline AGENTS.md | `EDCCB0E9…0993A1` (49833 B) | sha256, matches `baseline.json` |
| baseline postmortem | `F96B61F6…EB6C` (9899 B) | sha256, matches `baseline.json` |
| `tools/delta_minimize.py` | ABSENT | `Test-Path` |
| `tests/test_delta_minimize.py` | ABSENT | `Test-Path` |
| `.agents/skills/bug-hunt/SKILL.md` | ABSENT | directory listing |
| existing reducer/shrinker/ddmin | NONE | recursive name+content grep over `*.py *.ps1 *.mjs *.sh *.md`, excluding `node_modules/dist/_internal/vendor/.git` |
| `tools/` contents | `pytest.ini`, `__pycache__`, `ejs-probe` | listing |
| skill digest | `c22ba76f…a4cd` = `required_skill_sha256` | sha256 of `I:\!manager\skills\subagent-worklist\SKILL.md` |
| dirty tree | 36 modified + untracked foreign files | `git status --porcelain` (all pre-existing; none touched) |

## Files delivered

| path | before | after | bytes |
|---|---|---|---|
| `AGENTS.md` | `EDCCB0E9…0993A1` | `425180C2…D3676` | 51618 (+32 lines, **0 removed**) |
| `.agents/skills/postmortem/SKILL.md` | `F96B61F6…EB6C` | `7E85BEE9…DC4B6` | 10676 (2 hunks, 6 removed / 20 added) |
| `.agents/skills/bug-hunt/SKILL.md` | ABSENT | `22C1935A…D514` | 5272 (new adapter) |
| `tools/delta_minimize.py` | ABSENT | `D373799B…080D` | 27983 |
| `tests/test_delta_minimize.py` | ABSENT | `B56F1FFD…E514` | 7467 |

The AGENTS.md delta was rebuilt from `target-before/AGENTS.md` and re-diffed:
`removed=0 added=32`, and the file's 30 pre-existing lone-LF bytes were restored
after an intermediate normalisation of mine rewrote them. The existing dirty
additions are preserved byte for byte.

## Commands executed (focused only)

| command | rc | result |
|---|---|---|
| `py -3 tools/delta_minimize.py --selftest` | 0 | `DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)` |
| `py -3 tests/test_delta_minimize.py` | 0 | `test_delta_minimize: PASS` (9 arms) |
| mutated temp copy, `--selftest` | 1 | `FAIL (7/8 arms)` — timeout arm went red |
| `python I:\!manager\tools\worklist-replay.py --validate-header …` | 0 | `VERDICT: PASS code=PASS mode=header paths=13` |
| `py -3 I:\!manager\tools\performance-gate.py status` | 4 | `AMBER` (see Gate) |

No full suite, build, index, benchmark or mutation campaign was run. The mutation
was one line in a copy under `G:\Temp`, deleted afterwards.

## Gate (recorded at the moment of work)

```
performance-gate: AMBER
  reasons: commit-pct=86.7 >= amber 80.0
  policy: heavy_allowed=False amber_light_allowed=True amber_light_ttl_max=300.0s
  leases: heavy=0/1 light=0/1
  state_dir: I:\!manager\state\performance-gate
```

Heavy work was not attempted and no lease was taken; the only external processes
were short `py -3` runs of the two new files.

## Falsifier and controls

- **Mutation (W-03):** `Trial(UNKNOWN, None, "timeout")` → `Trial(PASS, 0, "")` in a
  copy. The selftest went **RED** (`expected rc=1 got 2`, arm `unknown-timeout`),
  proving the gate can fail. Owned file sha256 unchanged before/after
  (`D373799B…080D` both reads).
- **Timeout arm:** a 5 s sleep against `--timeout 0.4` → `UNKNOWN /
  first-trial:timeout`, rc 1, no `minimal.txt`.
- **Budget arm:** `--max-trials 3` → `UNKNOWN / budget-exhausted`, `trials=3`, rc 1.
- **Predicate-removal arms:** input without the toxic element → `NO-REPRO` rc 2;
  oracle that ignores the case → `UNKNOWN / no-passing-neighbour` rc 1. Neither
  writes an artifact, so neither can be mistaken for a false PASS.
- **Signature arm:** rc matches but the required output signature does not →
  `UNKNOWN / signature-mismatch`, i.e. a different failure is not "the same bug".
- **Positive arm:** 12 elements → `["TOXIC"]` in 8 trials, neighbour = 0 elements,
  and both files were replayed independently (minimal fails, neighbour passes).
  Two runs produced identical trial counts and identical artifact bytes.

## Friction

1. **`git diff`-invisible byte drift in a dirty file.** AGENTS.md is CRLF **and**
   already carried 30 lone-LF bytes from another lane. My edit was clean (32 added,
   0 removed), but my follow-up "normalise the endings" rewrote those 30 foreign
   bytes; only the `target-before` snapshot exposed it. Fix: rebuild from the
   snapshot plus my block, then assert `removed=0` **and** byte-length delta = 0.
   A dirty shared file needs a byte-level before/after diff, not a line diff.
2. **A replay helper that read its own tool error as evidence.** My first test
   harness passed `-` as the case path while the oracle opens a file; the
   `FileNotFoundError` (rc 1) looked exactly like "reproduces", and only the
   neighbour assertion caught it. Same class the reducer fails closed on.
3. **No shell-string `--cmd`.** Requiring a JSON argv array costs a little
   ergonomics but is the only form that survives Windows backslashes and paths with
   spaces (`Nova pasta (3)`); document and move on.

## Not verified

- The reducer was **not** run against a real VOD.RIP defect: no live repro existed
  in this lane's write scope, and inventing one would have made the acceptance a
  tautology. Its oracle contract is exercised end-to-end against synthetic oracles
  only.
- No pytest collection run: `tests/` is new and no root `pytest.ini` exists, so the
  module was executed directly. Whether CI collects it is **UNKNOWN**.
- No `.omp/skills/bug-hunt/` adapter: that path is not owned by this lane. The
  canonical bug-hunt now lives at `.agents/skills/bug-hunt/SKILL.md`, the same
  directory the repo's own postmortem adapter names as OpenCode-Go's discovery path.
- The 36 foreign modified files were not inspected beyond `git status`.

## Closure replay

Executed before the digest line was written into the returned TODO (the orchestrator
re-runs the same command on the final bytes, where the digest resolves):

```
python I:\!manager\tools\worklist-replay.py --r0 todo.r0.md --final todo.md \
  --require-receipt-digests --repo-root "C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP"

VERDICT: PASS code=PASS rows=24 required=24 settled=24
counts=done:24,not-applicable:0,waived:0,blocked:0,open:0,doing:0 digests=24/24
rc=0
```

A PASS here proves the recorded worklist transitions and each `done` receipt binding.
It proves nothing about whether the reducer works; that is the selftest's and the
mutation's job.

The binding is not a rubber stamp: the same command on a copy whose bound digest was
altered by one hex character prints `VERDICT: RED code=RECEIPT_DIGEST_MISMATCH`, and
the process exit code measured **1**, not 0. The copy lived in `G:\Temp` and was
deleted; the returned TODO was untouched.

## C-01

Mission field confirmed from `todo.r0.md`: task `TC-20261024-cross-project-debug-workflow`,
lane `vodrip-delta-minimize-r1`, role worker, `target_access: write-capable`,
`output_write: permitted`, route `opencode-go-4/deepseek-v4.1-flash`, target = the
VOD.RIP root on `C:`. Cross-checked against `brief.md`; no conflicting field.

## C-02

The task was read from its own artifacts, not from chat: `todo.r0.md`
(sha `a0f2401d…d98d9`), `baseline.json` (sha `955c4936…493b`), `dispatch-snapshot.json`,
`effective-payload.md` (sha `5f1823c7…75eb`), `brief.md` (sha `45541d6b…ad37`).

## C-03

Readiness basis: HEAD `a83554f` and both baseline hashes matched exactly; the gate
was measured AMBER before any write; the route was the single declared one. No
unknown could flip the result, so no blocker.

## C-04

Context paths verified to exist: `AGENTS.md`, `.agents/skills/postmortem/SKILL.md`,
`I:\!manager\.agents\skills\bug-hunt\SKILL.md`, `skills/subagent-worklist/SKILL.md`
(sha `c22ba76f…a4cd`), `tools/`, `.agent-work/…/vodrip-delta-minimize-r1/`. The two
output files and the bug-hunt adapter were confirmed **absent**, which is what the
lane creates.

## C-05

Skill and TODO delivery: the dispatch record carries `effective-payload.md`,
`session-id.txt` (`ses_e92297c00ffeuZ5PoRDbnTzJxY`) and the snapshot's
`skill_sha256` / `todo_r0_sha256`, which equal the bytes I measured. This receipt
names the skill (`skills/subagent-worklist/SKILL.md` v1.1.3) and the TODO revision
(`r0`, sha `a0f2401d…d98d9`) it read.

## C-06

Every deliverable is at its exact declared path and inside `owned_paths`; hashes in
"Files delivered". No deliverable was written to a scratch path and copied later.

## C-07

Write-path discipline: files written are the five deliverables plus
`.agent-work/…/vodrip-delta-minimize-r1/` (`todo.md`, `receipt.md`,
`finalize_todo.py`, scratch). `G:\Temp` was used for the mutation copy and two
throwaway measurement scripts, all deleted. No branch, worktree, commit or index
change; `git log -1` still `a83554f`.

## C-08

Acceptance executed verbatim:
`py -3 tools/delta_minimize.py --selftest` → rc 0, final line
`DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)`. Independently,
`py -3 tests/test_delta_minimize.py` → rc 0, `test_delta_minimize: PASS`.

## C-09

Falsifier attempted and observed: the timeout→PASS mutation turned the selftest RED
(7/8, rc 1) while the original bytes stayed identical; the timeout and budget arms
return `UNKNOWN` rather than a false PASS. Details in "Falsifier and controls".

## C-10

Controls run where the claim is mechanical (this row is `conditional: true` and is
applicable): positive = pair reduced to 2 elements with a replayable passing
neighbour; negative = predicate removed from input (`NO-REPRO`) and from oracle
(`UNKNOWN`); unknown = timeout, tool error, signature mismatch, exhausted budget.
All eight arms executed, both in the tool's `--selftest` and again through the test
module with different fixtures.

## C-11

Lane state reconciled: all 24 required rows are `done` with a receipt anchor; no row
is `open`, `blocked`, `waived` or `not-applicable`. `todo.md` is the r0 worklist plus
one `status` change-log row per item; no row, id, order or `conditional` flag was
added, removed or renumbered.

## C-12

Change log appended for every worklist edit: 24 rows, revisions `r1`–`r24`, each
carrying `before`/`after` serialized records, `actor: vodrip-delta-minimize-r1`,
and the receipt anchor it settles. Prior rows are untouched; `changes: []` was the
r0 initial state.

## C-13

Done/blocked discipline: nothing was renamed `waived` or `not-applicable`; the two
conditional rows were applicable and are settled by executed evidence. The lane
claims `returned`, not `done` — closure is the orchestrator's replay, not this file.

## C-14

Closure checked against the dispatch snapshot: `todo.r0.md` is still
sha `a0f2401d…d98d9` (pristine), `required_ids` in `dispatch-snapshot.json` are all
present in the final TODO, and the header already passed the house checker in
dispatch mode (`PASS code=PASS mode=header paths=13`). Closure-mode replay is
`python I:\!manager\tools\worklist-replay.py --r0 <lane>\todo.r0.md --final
<lane>\todo.md --require-receipt-digests --repo-root <VOD.RIP>`; its verdict is
reported in the lane hand-back. **A replay PASS proves recorded transitions and
receipt bindings only — it says nothing about the code working.**

## C-15

Hand-back receipt written at
`.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-delta-minimize-r1/receipt.md`,
ending with this SELF-AUDIT.

## W-01

Smallest change that satisfies acceptance: one stdlib-only module (no dependency,
no config, no new tracker), one test module, and three surgical doc edits. No
existing file was rewritten; AGENTS.md is +32 lines / 0 removed.

## W-02

Focused controls can go RED: the mutation arm is the mechanical proof (7/8, rc 1);
the negative arms fail closed by construction rather than by assertion wording.

## W-03

Required mutation path exercised: one-line classifier mutation in a copy under
`G:\Temp`, gate RED, copy deleted, owned file sha256 unchanged. No campaign.

## W-04

Existing sources of truth reused: `runs/DIAG-*` / `runs/TC-*` / `runs/PM-*` stay the
evidence paths, `scripts/closure-admission.sh` stays the only closure door,
`docs/instrumentation-protocol.md` and `docs/laws.md` are referenced rather than
duplicated, and the reducer writes only into its `--out-dir`. No second backlog.

## T-01

Inspected before designing: recursive name search (`minim`, `reduc`, `shrink`,
`ddmin`, `delta`) over `tools/`, `scripts/`, plus a content grep over the tree for
`ddmin|delta_minim|def minimize|reduce_failure` — all NONE outside the TODO itself.
`tools/` holds only `pytest.ini`, `__pycache__`, `ejs-probe`. The postmortem skill's
"no minimizer ships here" claim was therefore true at baseline and is now corrected.

## T-02

Implemented `tools/delta_minimize.py`: deterministic ddmin over an ordered,
line-per-element candidate; oracle = JSON argv with `{case}`; classification
PASS/FAIL/UNKNOWN with `--fail-rc` + optional `--fail-match`; hard `--max-trials`
and per-trial `--timeout`; 1-minimality pass that also captures the first passing
single removal; verdicts `MINIMIZED` / `UNKNOWN` / `NO-REPRO` / `USAGE` as exit
codes; artifacts `report.json`, and `minimal.txt` + `neighbor.txt` **only** on
MINIMIZED.

## T-03

Positive, negative and unknown arms added: 8 in `--selftest` (positive pair,
NO-REPRO, unconditional, timeout, tool error, signature mismatch, budget, help
contract) and 9 in `tests/test_delta_minimize.py`, including an independent replay
of both halves of the pair and a byte-level determinism check.

## T-04

Wired the workflow: `AGENTS.md` gains a "Minimizing a live repro" subsection inside
the existing BUG-HUNT/postmortem section; `.agents/skills/bug-hunt/SKILL.md` is the
new VOD adapter (canonical pointer + local entry points, probes, gate, hand-off);
`.agents/skills/postmortem/SKILL.md` replaces its now-false "no minimizer" paragraph
and names the `minimal.txt`/`neighbor.txt` pair, keeping postmortem strictly after
containment.

## T-05

Only focused checks were run (two `py -3` files, one header validation, one gate
status). Files, commands, limits and results are recorded above; the gate reading is
recorded with its metrics and date.

## SELF-AUDIT

1. **Protocols missing:** `scripts/closure-admission.sh` was not run (it needs a task
   card in the manager repo, not owned here); `review-gate` is `n/a` by dispatch.
   The reducer has no law under `scripts/laws/` — that is deliberate at AMBER, and
   is named as follow-on work.
2. **Extra verification:** the mutation was run on a copy so the deliverable's hash
   could be shown unchanged; AGENTS.md was rebuilt from the pre-edit snapshot and
   re-diffed at byte level after the line-ending defect was found.
3. **New checkboxes (named, mechanical):** (a) `python tools/delta_minimize.py
   --selftest` must print the PASS line before any doc cites the tool; (b) a doc edit
   in a CRLF file must show `removed=0` **and** a byte-length delta equal to the
   insertion size; (c) any reducer claim must name the pair `minimal.txt` +
   `neighbor.txt`, never the minimal case alone.
4. **Review by another subagent:** none. `review_sequence: n/a`, no reviewer lane was
   dispatched, and this file claims no review.
5. **Confidence:** high for the reducer's contract (8+9 executed arms, one RED
   mutation, deterministic bytes); high for the doc edits (byte-diffed against
   snapshots); medium for CI collection of `tests/` (no root pytest config measured).
   What moves it: one real VOD defect reduced through the tool, and a root-level
   collection check.
6. **What was NOT verified:** no real-defect reduction; no pytest collection; no
   `.omp/skills/bug-hunt` adapter (path not owned).
7. **gate-doubt:**
   - **verde-de-verdade:** the green is green because the arms are falsifiers, not
     smoke tests — the mutation made the timeout arm go RED while the untouched
     bytes stayed green, and the positive arm independently replays both halves of
     the pair.
   - **falta-no-gate:** a non-deterministic oracle: two runs can both report
     MINIMIZED with different minimal sets, and nothing in the tool detects it. A
     future change that adds retries or tolerates flaky repros would cross this.
   - **gate-melhor:** make `--selftest` re-run the positive arm twice and assert
     identical trial logs (cheap, mechanical), and have `run()` record the oracle's
     own sha256 in `report.json` so a report can be tied to the exact repro program.
