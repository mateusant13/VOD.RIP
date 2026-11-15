# Review receipt — VOD.RIP bounded delta reducer + bug-hunt/postmortem wiring

**Lane:** `vodrip-review-r1` · role: reviewer (blind-first) · target_access: read-only (target untouched, proven below)
**Mission:** TC-20261024-cross-project-debug-workflow
**Route:** `opencode-go-3/deepseek-v4.1-flash` (single declared route; no other provider or model was used)
**Review sequence:** blind-first — no author receipt, author narrative, implementation note, or prior review was opened.
Only `brief.md`, `todo.r0.md`, `target-manifest.json`, the three attached skills, and the seven declared `read_paths` were read.

## VERDICT

```
VERDICT: FAIL
```

**FAIL is scoped, not total.** The reducer's *verdict engine* survived every attempt to falsify it; two
*declared guarantees* and the evidence-hygiene periphery did not.

| claim under review | result | basis |
|---|---|---|
| `PASS` / `FAIL` / `UNKNOWN` semantics exact and ordered | **PASS** | F-01..F-04 arms, P5 probe, code `delta_minimize.py:158-168` |
| an unexpected rc / timeout / missing neighbour is never reported as a minimized FAIL | **PASS (falsifier refuted)** | §Falsifier, P5, 4 UNKNOWN arms |
| oracle command construction has no shell injection | **PASS** | P7/P7b/P7c, `:150-153` |
| trial count is a hard ceiling | **PASS** | 3/3 measured, `:142-147` |
| `--timeout` bounds each execution ("no unbounded wait") | **FAIL** | **F-01: measured 18.2 s at `--timeout 1`** |
| writes only a verified result; artifacts exist "on 0 only" | **FAIL (bounded)** | F-02, F-03, F-08 |
| deterministic, repeatable report | **PASS** | P11: byte-identical |
| result is genuinely 1-minimal, neighbour genuinely passes | **PASS** | probe3: independently re-derived from the oracle |
| tests can go RED on the defects they look like they guard | **FAIL (coverage)** | F-09 |

## Preflight — every declared path verified before reading

```
tools/delta_minimize.py                        True
tests/test_delta_minimize.py                   True
.agents/skills/bug-hunt/SKILL.md               True
.agents/skills/postmortem/SKILL.md             True
AGENTS.md                                      True
I:\!manager\tools\worklist-replay.py           True
I:\!manager\.agents\skills\bug-hunt\SKILL.md   True
.agent-work\...\vodrip-review-r1\              True
```

Content manifest re-derived (all five MATCH) and `HEAD` = `a83554fde6dffcb85b0193a8fdd269a208bc82bb`, matching
`target_revision`. Required skill `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` sha256 =
`c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd` = declared (version 1.1.3).

**Dispatch-contract verification (against the lane-local `dispatch-snapshot.json`, 1440 bytes)** — all four digests
it freezes were re-derived from the artifacts and all four MATCH:

| bound artifact | declared | measured |
|---|---|---|
| `todo.r0.md` | `580a2e9a…940228d` | `580a2e9a…940228d` MATCH |
| `target-manifest.json` | `9e8fc3e5…d1c10cd` | `9e8fc3e5…d1c10cd` MATCH |
| `brief.md` | `222f70fe…5d70ec` | `222f70fe…5d70ec` MATCH |
| skill at its declared path `I:\!manager\skills\subagent-worklist\SKILL.md` | `c22ba76f…9f79a4cd` | MATCH (identical bytes to the `.agents\skills` copy) |

Its `required_ids` are exactly the 27 worklist rows (`C-01..C-15, R-01..R-07, T-01..T-05`), and `todo.md` was
byte-identical to `todo.r0.md` before I touched it — so the worklist I worked and the snapshot's r0 are the same bytes.
What this **cannot** prove is the *effective payload the harness injected* (§5: orchestrator-held), recorded as U-07.

`git status` on the five target files, before and after the review, is identical (`M AGENTS.md`, four `??`), and all
five sha256s are unchanged after every probe — **the target was not modified**. Note the five files are *untracked or
modified* in the worktree: `target_revision` pins the commit, the manifest pins the bytes, and only the bytes were
what I reviewed.

## Commands actually run (synthetic temp inputs only; no live VOD data, no suite/build/index/benchmark)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 tools/delta_minimize.py --selftest` | **0** | `DELTA-MINIMIZE-SELFTEST PASS (8/8 arms)`, 2.8 s; `12->1 elements, 8 trials` |
| 2 | `py -3 tests/test_delta_minimize.py` | **0** | 9 `ok` lines + `test_delta_minimize: PASS`, 7.16 s |
| 3 | probe.py (P1–P9, `/tmp`-class scratch) | 0 | see findings, 4.5 s |
| 4 | probe2.py (P7b/P7c/P10/P11) | 0 | **P10 elapsed 18.2 s**, 19.9 s total |
| 5 | probe3.py (independent 1-minimality) | 0 | `10→3`, every single removal `rc=0` |
| 6 | stale-run demo (run1 MINIMIZED, run2 unusable `--input`) | 1 | `rc=1` + `report.json` still `MINIMIZED` |
| 7 | `py -3 I:\!manager\tools\worklist-replay.py --validate-header --todo <lane>/todo.md --repo-root <vod>` | **0** | `VERDICT: PASS code=PASS mode=header paths=4` |

## Findings (path:line · evidence · what would reverse it)

### F-01 — MEDIUM — `--timeout` is not a bound on wall clock; the trial's limit is whatever child holds stdout

`tools/delta_minimize.py:149-157` uses `subprocess.run(..., timeout=)`. On timeout CPython kills the **direct** child
and then calls `communicate()` again with **no timeout**, which blocks until every writer of the stdout pipe closes it.
A child that spawns a grandchild which inherits stdout keeps the pipe open, so the reducer waits for the grandchild.

Measured (P10): oracle spawns a 20 s grandchild, then sleeps 20 s; reducer invoked with `--timeout 1 --max-trials 3`:

```
P10 --timeout 1 rc=1 elapsed_s=18.2 verdict=UNKNOWN reason=first-trial:timeout
```

The verdict is right; the **bound is wrong by 18×**, and with a grandchild that never exits it does not bound at all.

This falsifies four documents that state the bound as a property of the design, not of the oracle's cooperation:
`delta_minimize.py:22-24` ("there is no unbounded wait"), `AGENTS.md:244-246` ("Bounded by form: at most
`--max-trials` oracle runs, each capped by `--timeout`"), `.agents/skills/bug-hunt/SKILL.md:66-67`, and
`.agents/skills/postmortem/SKILL.md:81-82`. It is also the house **tool-wedge** shape: a wall-clock ceiling with no
first-output/progress ceiling and no tree kill cannot prove bounded return by form.

**Reversed by:** a repro that spawns a stdout-inheriting child and still returns within ~timeout. **Consequence if
left:** a hunt lane wedges on a repro that shells out (ffmpeg, node, a supervisor) — the failure mode is a hang, not a
wrong verdict, which is why severity is MEDIUM and not higher.

### F-02 — MEDIUM-LOW — rc and `report.json` can disagree; a stale verified artifact survives a failing run

`run()` writes `report.json` only on the path that reaches the end (`:390-401`); the abort paths return before it
(`:351` `load_elements`, and the `OSError` catch at `:477-480`). Nothing carries a run identity or freshness marker
(a clock value is deliberately excluded, `:17-20`), and the stale-unlink covers only `minimal.txt`/`neighbor.txt`
(`:354-357`).

Measured: run 1 → `rc=0`, `report.json.verdict=MINIMIZED`; run 2 into the **same** out-dir with a non-existent
`--input` →

```
delta_minimize: UNKNOWN: FileNotFoundError
run2 rc=1 report_verdict_still=MINIMIZED  minimal.txt exists=True
```

Exit 1 (UNKNOWN) with a directory that presents a complete MINIMIZED pair. Mitigation exists but is undocumented at
the point of use: `report.input_sha256`/`minimal_sha256`/`neighbor_sha256` (`:369`, `:395-396`) bind the artifacts,
so a consumer *can* prove the report belongs to the intended input — nothing tells it to.

**Reversed by:** a failed run into a reused out-dir leaving no `report.json` from the earlier run (i.e. a freshness
marker or an all-artifact clear at start).

### F-03 — MEDIUM-LOW — a non-MINIMIZED run deletes the previous run's verified pair before any verdict exists

`:354-357` unlinks `minimal.txt` and `neighbor.txt` immediately after reading the input, before a single trial.

Measured (P4): out-dir pre-seeded with `minimal.txt` = `SENTINEL-PREVIOUS-VERIFIED-RESULT` and `neighbor.txt`;
verdict `rc=2 NO-REPRO` → `minimal.txt exists=False neighbor.txt exists=False`.

The docstring's invariant (`:33` "plus minimal.txt and neighbor.txt on 0 only") holds *within* one run and is false
*across* runs. The pair is what both skills call "the finding" (`bug-hunt:68-69`, `postmortem:100-103`), so a lane that
re-runs the reducer in the same scratch after an UNKNOWN loses the evidence it was asked to keep. `AGENTS.md:235`'s
`<lane-scratch>` convention mitigates this; the code does not.

**Reversed by:** the sentinel pair surviving a `NO-REPRO`/`UNKNOWN` re-run.

### F-04 — MEDIUM-LOW — `--fail-rc 0` is accepted and produces a false `NO-REPRO`

Order is `rc == 0 → PASS` (`:160-161`) before `rc == fail_rc → FAIL` (`:162`), so a declared failure code of `0` can
never be a FAIL. `--timeout` and `--max-trials` are validated (`:465-470`); `--fail-rc` is not.

Measured (P2), oracle exits `0` (the code the caller declared as the failure):

```
P2 --fail-rc 0 rc=2 verdict=NO-REPRO reason=full-input-passes in=3 trials=1
```

The tool reports "the full input does not reproduce the declared failure" about an input that returned exactly the
declared failure code. `2` is a *verdict about the bug*, not a usage error, so the caller is told something false.

**Reversed by:** `--fail-rc 0` → `rc=3 USAGE`.

### F-05 — LOW — `removed` is computed by value membership, so duplicates disappear from the report

`:374-375` (`e not in result.minimal`) is a value test, not a multiset difference. Measured (P3), input
`TOXIC\nTOXIC`:

```
P3 rc=0 verdict=MINIMIZED in=2 out=1 removed=[]   consistency: in-out=1 removed_len=0 equal=False
```

The verdict and the artifacts are correct; the report's own arithmetic is not. **Reversed by:** `in - out ==
len(removed)` holding for a duplicated element.

### F-06 — LOW — `input_sha256` is a digest of the normalised render, not of the input file

`:369` hashes `render(elements)` (`:76-80`), which always appends a trailing newline. Measured (P3) with an input
written without one:

```
input_sha256(report)=eccd9930…b2b18   file_sha256=06ac5abd…4b01d   equal=False
minimal_sha256 == sha256(minimal.txt)=True   neighbor_sha256 == sha256(neighbor.txt)=True
```

The two artifact digests *are* file digests (same function, same bytes); the input digest is not, whenever the input
lacks a trailing newline. A provenance consumer comparing `report.input_sha256` to its fixture gets a mismatch and
must not read it as tampering. **Reversed by:** equality for an input that ends with a newline (the only case where
the field is a file digest).

### F-07 — LOW — `--selftest` leaks one temp directory per invocation

`:542` `tempfile.mkdtemp(...)` with no cleanup and no `finally`. Measured (P9): `before=10 after=11 leaked=1`. The test
module is clean (`TemporaryDirectory`, `tests/test_delta_minimize.py:72`), so the leak is only the tool's own gate.
**Reversed by:** `leaked=0`.

### F-08 — LOW (contrived) — a pre-existing link at `<out-dir>/candidate.txt` is followed

`:145` `write_text` follows the path's target; there is no `is_symlink`/`lstat` check. Measured (P8): a hardlink
`out/candidate.txt → ../outside-sentinel.txt` (no privilege needed) was overwritten:

```
P8 hardlinked candidate.txt rc=2 sentinel_after='keep\n'
```

`AGENTS.md:257-258` — "The reducer writes only into the `--out-dir` you hand it" — is true of the path string, not of
the resolved target. Requires a link to already exist inside a directory the caller chose, and a *write* escape
cannot manufacture a false FAIL, hence LOW. **Reversed by:** the sentinel unchanged.

### F-09 — LOW — the tests cannot go RED on a broken `--fail-match`, and one assertion is a no-op

Every arm that supplies `--fail-match` supplies a string the oracle **never prints**
(`delta_minimize.py:647`, mismatch is the expected verdict). No arm anywhere supplies a signature that **does**
match — not in the 8 selftest arms, not in the 9 test arms. An implementation that returned `UNKNOWN` whenever
`--fail-match` was given passes all 17.

The shipped code is correct — P1 supplies the matching signature and gets `rc=0 MINIMIZED retained=['TOXIC']` — so
this is coverage, not a live defect. Same shape for `USAGE`: the test module only greps `--help` for the token
(`tests/test_delta_minimize.py:171`); the live USAGE arms do work (P6a–P6d all `rc=3`).

`tests/test_delta_minimize.py:84` `assert "BAD" in neighbour or "PAIR" in neighbour` is true for any non-empty
neighbour, so it cannot fail; the real guard is `:97` (`run(neighbour) == 0`), and `:78` already pins the size.

**Reversed by:** an arm that fails when `--fail-match` matching is disabled.

### F-10 — LOW (docs) — "canonical" is asserted in both directions

`AGENTS.md:216-217` — "`.agents/skills/postmortem/SKILL.md` — **the canonical copy**" — while that same file says at
`:8-10` "Adapted from the shared canonical skill (`I:\!manager\.agents\skills\postmortem\SKILL.md`)". The bug-hunt
adapter uses the opposite model ("Canonical skill, read it in full: `I:\!manager\…`", `bug-hunt/SKILL.md:10-12`).
Two files disagree about which one to edit.
**Reversed by:** either statement naming the other as its source.

### F-11 — LOW (routing) — duplicate `postmortem` id across two skill dirs, and no `.omp` adapter for `bug-hunt`

`.agents/skills/` holds `bug-hunt` + `postmortem`; `.omp/skills/` holds `postmortem` (an explicit adapter: "Do not add
content here") + `steady-watcher`, and **no** `bug-hunt`. If the harness prefers `.omp/skills`, the post-containment
lane is visible and the live-defect lane is invisible. If it loads both, two skills share `name: postmortem` and
precedence decides which one fires. Which branch is live is **UNKNOWN** from inside this workspace (see U-03).

### F-12 — LOW (dispatch metadata, not the target) — the declared dispatch-snapshot anchor does not resolve

`state/cards/TC-20261024-cross-project-debug-workflow.md` exists, but no heading in it normalises to an anchor
containing `vodrip-review` (computed with the documented rule: lowercase, punctuation dropped, whitespace→`-`;
`anchors_containing_lane_id=[]`). The lane-local `dispatch-snapshot.json` (1440 bytes) exists, so the *content* was
delivered; the *reference* is dangling, and a strict replay stops on an unresolvable anchor rather than calling it
missing. C-14 was therefore checked against the lane-local `dispatch-snapshot.json` (four digests MATCH) instead of
the named anchor; the anchor itself remains dangling and belongs to the dispatcher to fix.

## Passes worth stating positively (a review that only reports defects is one-pass)

- **P-01 Verdict ordering.** `:158-168` implements exactly the documented order; `timeout`/`spawn-error`/`unexpected-rc`/
  `signature-mismatch` all yield UNKNOWN, never FAIL, never PASS. Confirmed by 4 UNKNOWN arms and P5.
- **P-02 No shell.** `subprocess.run(argv_list)` with no `shell=` (`:150-153`). P7b passed a token
  `b && echo HIT; $(echo SUB) | cat` and required that exact string via `--fail-match`: `rc=0 MINIMIZED` ⇒ the literal
  bytes reached the oracle's stdout; no side-effect file was created. `{case}` embedded in a larger token works
  (P7c, `--in={case}`). A path containing spaces and parentheses (`Nova pasta (3)`) works (P7).
- **P-03 Never a false MINIMIZED — independently certified.** probe3 uses my own oracle (needs `NEE1∧NEE2∧NEE3`), 10
  elements, non-adjacent: `10→3, trials=29`; the *oracle, not the report*, then confirms full `rc=1`, each of the three
  single removals `rc=0`, neighbour `rc=0` and exactly one element smaller, retained = the three needed elements.
- **P-04 Determinism.** Two runs → byte-identical `report.json` (`P11 True`, `trials=6`); no clock value; `sort_keys`.
- **P-05 Budget is a real ceiling.** `:142-147` checks before incrementing, so `trials ≤ max_trials`; measured 3/3 and
  `budget-exhausted:max-trials=3`.
- **P-06 Writes confined (in the path sense).** The reducer's own writes are `candidate.txt`, `minimal.txt`,
  `neighbor.txt`, `report.json`, all under `--out-dir`; target hashes unchanged across the whole review (F-08 is the
  link-following exception).
- **P-07 Cross-references are accurate.** `AGENTS.md:231` "§4 of the bug-hunt skill" = the 4th H2 of the manager skill
  (`## 4. Minimize with Delta Debugging`); the adapter's "eight gates" = §1–§8 in the order it lists them; "the only
  reducer in this tree" holds for `tools/`, `scripts/`, `backend/` and a repo-wide `ddmin|delta debug` search.

## Falsifier — attempted, and **refuted**

TODO falsifier: *"an unexpected oracle result, timeout, missing neighbor, output escape, or budget exhaustion is
incorrectly reported as a minimized FAIL rather than UNKNOWN."*

| branch | probe | result |
|---|---|---|
| unexpected rc **mid-run** (not just first trial) | P5: oracle exits 9 on an empty candidate | `rc=1 UNKNOWN reason=unverified-removal:unexpected-rc:9`, no artifacts |
| timeout | selftest arm 4 | `rc=1 UNKNOWN reason=first-trial:timeout` |
| missing neighbour | selftest arm 3 | `rc=1 UNKNOWN reason=no-passing-neighbour` |
| budget exhaustion | selftest arm 7 | `rc=1 UNKNOWN after 3 trials (cap 3)` |
| output escape | P7b | literal argv, no injection, `MINIMIZED` |
| different failure class | selftest arm 6 | `rc=1 UNKNOWN reason=signature-mismatch` |

**Refuted.** No path was found that reports a non-verdict as a minimized FAIL. The reducer is conservative in the
direction that matters: it refuses to certify (`_one_minimal`, `:213-248` returns `UNKNOWN` on *any* UNKNOWN
single-removal, which is stricter than 1-minimality strictly requires).

## UNKNOWN — explicit, with what would settle each

1. **U-01** A grandchild that never exits: not measured (it would wedge the lane). F-01 proves the trial's bound is
   the child's lifetime; the *unbounded* case is inferred from that, not observed.
2. **U-02** Cancellation: `rg` finds no `signal`, `KeyboardInterrupt`, `finally` or `atexit` in the reducer, so a
   Ctrl+C leaves `candidate.txt` and no `report.json` — **inferred from code, not exercised** (I did not synthesise
   SIGINT into a child console on Windows within budget).
3. **U-03** Which of `.agents/skills` / `.omp/skills` the harness actually loads in the VOD root, and their precedence.
   Not determinable from the filesystem alone; F-11 states both branches.
4. **U-04** Cost on a realistic large repro. Trials grew 6 (4 elements) → 29 (10); the 1-minimal pass is O(n·k) oracle
   calls against a 200-trial budget. Whether a 500-element capture finishes inside `--max-trials` is **not measured**
   (that would be a benchmark, outside the brief).
5. **U-05** Non-Windows behaviour. Only Windows was measured. POSIX kills only the direct child, so the F-01 shape is
   at least as likely there; not measured.
6. **U-06** `fail_match` tested against `out + err` concatenated (`:163`): a signature could in principle be
   manufactured across the stdout/stderr boundary. Requires the oracle to exit `fail_rc` and to straddle that
   boundary; not reproduced, therefore not claimed.
7. **U-07** The bytes *I received* for `subagent-worklist` v1.1.3: the skill at its declared path hashes to
   `c22ba76…` and the attachment matches it by content spot-check (version, §3a, §6b wording), but I did not hash the
   attachment itself, and *effective-payload* evidence (what the harness actually injected at the lane boundary) is
   orchestrator-held. C-05 is `done` on the four frozen digests above; the injection half is the orchestrator's check.
8. **U-08** Authorship (R-02). I can prove I did not author these files (read-only target access, no writes, hashes
   unchanged); who did is outside my `read_paths`.

## Correlated-error risk (R-06)

My probes drive the same interpreter and the same stdlib `subprocess` path as the tool, and every oracle fixture is
mine. A shared misreading of "FAIL" would not show up as a disagreement. The control against that is probe3, which
re-derives the verdict from the oracle's exit codes directly instead of from `report.json` — if the tool and I agreed
on a wrong definition of FAIL, that probe would still disagree with the tool.

## Budget

**Steps: ≈50 tool calls — the lane EXCEEDED its declared 30-step budget.** Counted from the transcript. The overrun is
mine, not the target's: three replay iterations to learn the change-log grammar (`PARSE_ERROR` → `ORDER_FIELD` →
`RECEIPT_NO_ANCHOR`) and five probe rounds. I am recording it rather than trimming the record, because C-13 forbids an
`attempted`/`partial` fiction and the same logic forbids a tidy budget line.

Instrumented command time: 2.8 + 7.16 + 4.5 + 19.9 + ~3 + ~3 + 1 ≈ **41 s** of measured command runtime.
First-output ceiling (≤ 90 s): **not instrumented** — the first emitted action was the path-existence preflight on
turn 1 (re-measured ≈ 1 s), but I cannot prove the original latency, so I do not claim it. Cancellation ack (≤ 60 s):
nothing was cancelled; the 18.2 s run resolved on its own, so there was no acknowledgement to measure. Total lane
wall-clock: **UNKNOWN** (not instrumented).

## Worklist closure (every required id, and what settled it)

| id | settled by |
|---|---|
| C-01 | mission, lane, role and route are in the header above and were read from the dispatch artifacts |
| C-02 | `brief.md`, `todo.r0.md`, `target-manifest.json` read as the task's own artifacts; all three digests verified |
| C-03 | readiness basis is the preflight table above (8/8 paths, 5/5 content hashes, skill digest) |
| C-04 | every declared path was `Test-Path`-checked to `True` before any read |
| C-05 | four frozen snapshot digests MATCH (skill at its declared path, r0, manifest, brief); injection half is U-07 |
| C-06 | deliverable written at the exact declared `receipt.md` path, and only there |
| C-07 | target sha256s unchanged before/after; writes confined to the owned lane dir and `G:\Temp\opencode` scratch |
| C-08 | acceptance executed: verdict, path:line findings, commands with rc and output, falsifier, UNKNOWNs |
| C-09 | falsifier attempted and refuted (§Falsifier) — a refutation is a result |
| C-10 | conditional: true and exercised — positive controls P-01/P-03, negative controls P-05/arm 3/arm 7 |
| C-11 | lane state reconciled: `todo.md` 27/27 rows updated, r0 left pristine (`580a2e9a…` verified) |
| C-12 | append-only change log r1..r27, one row per item change, quoted per §6b |
| C-13 | done/blocked discipline: no `attempted`, `in-progress`, `partial` or blank status was used |
| C-14 | closure checked against `dispatch-snapshot.json`: `required_ids` 27/27 and `todo_r0_sha256` MATCH; the TODO's own card anchor is dangling (F-12) |
| C-15 | hand-back receipt is this file, ending in `## SELF-AUDIT` |
| R-01 | lens declared: evidence-only falsification of the reducer's contract and the wiring around it |
| R-02 | reviewer is not the author: read-only target access, zero writes, hashes unchanged; authorship is U-08 |
| R-03 | independent ordering: blind-first — no author receipt, narrative, or prior review was opened |
| R-04 | no self-approval: nothing in the target was edited, so there is no self-review to approve |
| R-05 | independent control executed: probe3 re-derives the verdict from oracle exit codes, not from `report.json` |
| R-06 | correlated-error risk stated (§Correlated-error risk) |
| R-07 | verdict line present at the top, with a per-claim split |
| T-01 | input model and state transitions challenged against the CLI oracle contract: P-01, P-05, F-04, F-05, F-06 |
| T-02 | path escape / false-minimization / timeout classification attacked: F-08 (escape), §Falsifier (false FAIL), F-01 (timeout) |
| T-03 | ceilings, cancellation, cleanup and the passing neighbour: P-05, U-02, F-07, probe3 |
| T-04 | focused positive and negative controls run independently, synthetic inputs only, no live VOD data |
| T-05 | AGENTS/skill routing plus a falsifiable verdict with UNKNOWNs: F-09, F-10, F-11, F-12, P-07 |

## SELF-AUDIT

1. **Protocols missing.** One, named rather than papered over: the *effective-payload* half of C-05 (what the harness
   injected at the lane boundary) is orchestrator-held and cannot be proven from inside the lane — U-07. Also, the
   `dispatch_snapshot_ref` anchor named in the TODO header does not resolve (F-12), so C-14 was checked against the
   lane-local `dispatch-snapshot.json` instead. I did not exercise the replay's approval/waiver paths: this lane had no
   waiver or applicability requests, so those branches are untested by me.
2. **Extra verification.** Beyond the brief: independent 1-minimality certification with my own oracle (probe3), a
   byte-identical-report determinism check (P11), a comment-free `git status` + sha256 target-integrity check before
   and after, and `worklist-replay --validate-header` on the lane TODO (`PASS paths=4`).
3. **New checkboxes (named, mechanical).**
   - `bounded-by-form:` a reducer's declared ceiling must be proven with an oracle that spawns a stdout-inheriting
     child; pass only if elapsed ≤ timeout + 2 s.
   - `artifact-freshness:` after a run that exits non-zero, the out-dir must contain no `report.json` from a previous
     run (else the report must carry a run id the consumer can bind).
   - `signature-positive-arm:` at least one arm where `--fail-match` **matches** and the verdict is MINIMIZED.
   - `usage-arm:` every documented `USAGE` precondition has an executed `rc=3` arm.
4. **Review by another subagent.** None in this lane — blind-first forbids reading prior reviews, and the orchestrator
   owns the second pass. **My verdict is a single pass and must be refuted before it counts** (house rule: ≥ 2
   sequential passes, the 2nd trying to refute the 1st). The two claims most worth attacking: F-01's severity (is a
   caller-spawned grandchild the reducer's problem?) and F-02's real-world frequency (does the house convention already
   prevent it?).
5. **Confidence.** High on the measured items (each has a command, an rc and an excerpt) and on the refuted falsifier.
   Medium on F-02/F-03 severity, which depend on how lanes actually reuse an out-dir. Low on anything about the
   harness's skill precedence (U-03). What would move me: a passing bounded-by-form probe (kills F-01) or a
   documented run id in `report.json` (kills F-02).
6. **Not verified.** U-01..U-08. Also: no live VOD repro was used (by the brief), so nothing here says the reducer
   works on a real capture — only that its contract holds on synthetic ones; and I did not run the closure replay
   (`--r0/--final --require-receipt-digests`) against an event record, only `--validate-header`.
7. gate-doubt:
   - verde-de-verdade: `--selftest` 8/8 and the 9-arm test module are green because the shipped code really is
     correct on the paths they exercise — I re-ran both, and then found paths they do not exercise by writing my own
     oracles (the matching signature, the empty-candidate crash, the 20 s grandchild).
   - falta-no-gate: no gate exercises an oracle that spawns a child holding stdout, so a regression to "bounded by
     form" can never turn anything red; and no gate reuses an out-dir across runs, so stale-result publishing is
     invisible.
   - gate-melhor: add one selftest arm that asserts `elapsed ≤ timeout + 2` on a child-spawning oracle, and one that
     asserts `not (out/"report.json").exists()` after a forced early abort in a reused out-dir.

## Friction (one per turn, as required)

**The `target_revision` pin cannot be replayed.** The five target files are *untracked or modified* in the worktree, so
`target_head a83554f…` does not contain them: `git show a83554f:tools/delta_minimize.py` fails, and a future reviewer
who pins to the commit alone reviews nothing. The manifest's sha256 is the only thing that makes this review
reproducible, and nothing in the TODO says so — a lane brief that names a commit as "the revision" while the artifacts
are uncommitted is a brief defect, not a reviewer's mistake.
