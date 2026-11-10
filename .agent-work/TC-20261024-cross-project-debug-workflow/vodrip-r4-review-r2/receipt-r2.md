# Independent blind review — VOD.RIP delta reducer corrective r4 (`vodrip-r4-review-r2`)

**Lane:** `vodrip-r4-review-r2` · role: reviewer (independent, evidence-only, blind to the author's account) · `target_access: read-only` · `output_write: permitted`
**Mission:** TC-20261024-cross-project-debug-workflow
**Route:** `opencode-go-4/deepseek-v4.1-flash` — as declared in the TODO header and the dispatch snapshot; no other provider or model was used.
**Review sequence:** Go4 fallback after the Go6 weekly-quota refusal; blind review after the r4 author closeout and the r3 findings. **Never opened:** `vodrip-corrective-r4/receipt-r4.md`, any author narrative, `vodrip-r4-review-r1/**`, credentials, live VOD data. Read: the five target files, the r4 target manifest, the r3 review receipt, the r4 author `todo.r0.md` (declared review input), the r2 acceptance receipt for the four-defect baseline, the required skill v1.1.3, this lane's TODO/snapshot.

## VERDICT

```
VERDICT: FAIL — the acceptance's first clause is RED: the five current target
hashes match the frozen manifest 0/5. The declared target_revision
(content_manifest_sha256=b7d8c044…) names the PRE-r4 bytes; the manifest was
written at 11:01:26 and the corrected files carry mtimes 11:10:26–11:12:23, so
no manifest in the lane binds the bytes this review measured.

On the measured bytes, every mechanism claim (A, B, C, D) and the four r2
defects (E) are TRUE, each with an independent probe I ran in reviewer scratch
and each with a mutation that turned its control RED.
```

| # | Claim under test | Independent result |
|---|---|---|
| A | a second-pair replace failure preserves the prior verified pair; report is the commit point | **TRUE — measured** (injected 2nd-replace `PermissionError` → both files byte-identical; report-commit failure → pair rolled back) |
| B | process-tree membership before child user code, incl. a 0.5 s assignment delay | **TRUE — measured** (pristine race MINIMIZED/0 markers; delay-with-barrier 0 markers; barrier removed → marker, RED) |
| C | inability to create/assign the robust job never reports MINIMIZED | **TRUE — measured** (job=None, assign=False, resume=False each → UNKNOWN `tree-guard-unavailable:*`, rc=1, no marker) |
| D | WinAPI HANDLE declarations are pointer-width | **TRUE — measured** (`CreateJobObjectW`/`CreateToolhelp32Snapshot`/`OpenThread` restype `HANDLE`, argtypes declared; default `c_int` truncation demonstrated; declaring mutation → my check RED) |
| E | the four r2 defects remain fixed | **TRUE — measured** (drain bounded 1.25 s at `--timeout 3`, no survivor; UNKNOWN carries no claims; one writer; failed rerun preserves the pair) |
| F | the review is bound to the declared revision | **FALSE — measured** 0/5 hashes match; see F-1 |

## Preflight — what the manifest binds, and what it does not

| artifact | declared | measured | result |
|---|---|---|---|
| `AGENTS.md` | `fe86a3a4…843489` / 53717 B | `68cdf327…f2a256` / 54872 B | **MISMATCH** |
| `tools/delta_minimize.py` | `980b6b2c…1ae63f9` / 54583 B | `da61c345…668a1c3` / 68024 B | **MISMATCH** |
| `tests/test_delta_minimize.py` | `7b507960…5c4834c5` / 28270 B | `1e628cfd…995b5b7` / 35631 B | **MISMATCH** |
| `.agents/skills/bug-hunt/SKILL.md` | `206af1b3…298ff020c9` / 6314 B | `f6379609…5df0a6e73` / 6717 B | **MISMATCH** |
| `.agents/skills/postmortem/SKILL.md` | `33682d86…1a943b4` / 11568 B | `1c04d0df…ed893257` / 11924 B | **MISMATCH** |
| r4 target manifest | `b7d8c044…849b513c` | identical | MATCH (the file itself, not its contents) |
| r3 review receipt | `04b444d7…a3ce8e62` | identical | MATCH |
| skill `subagent-worklist` v1.1.3 | `c22ba76f…5f79a4cd` | identical | MATCH |
| lane `todo.r0.md` / `todo.md` | snapshot `2447b1d8…785586e` | identical to each other and to the snapshot | MATCH |
| lane `dispatch-snapshot.json` | — | `36c0b76f…274e7336` | recorded |

The manifest's `files` block is byte-identical to `vodrip-r3-review-target-manifest.json` (the same five hashes and sizes). The r4 manifest was written at **11:01:26**; the five worktree files carry mtimes **11:10:26–11:12:23**. The corrections therefore exist and are what I measured, but they are named by no manifest. `git status` for the five paths: `M AGENTS.md` and `??` for the other four — the revision is worktree-only, not a commit (`HEAD a83554f`). Target hashes were re-derived **after** all probes and are unchanged, so this lane wrote nothing into the target.

## Commands run

All scratch under `G:\Temp\opencode\vodrip-r4-review-r2`; synthetic inputs only; no full suite, build, index, benchmark, live VOD or out-of-scope mutation sweep. Performance gate at start: **AMBER** (`commit-pct=86.8 ≥ 80.0`) → light lease `b40073a7178345dd93a15df5cc8822d1` granted (TTL 300 s) for the probe window; heavy refused.

| # | command | rc | observed |
|---|---|---|---|
| 1 | `python probe_api_pair.py <target> <scratch>` | 0 | `restype/argtypes declared; HANDLE=64-bit; JOB_EXTENDED=144B`; `second-replace … minimal=b'OLD-MIN\n'`; `report-commit … pair_restored=True`; mutant `minimal=b'NEW-MIN\n'` → `RESULT GREEN` |
| 2 | `python probe_barrier.py <target> <scratch>` | 0 | `pristine race rc=0 MINIMIZED guard=job-object marker=False`; `delay-only rc=0 MINIMIZED marker=False`; `no-barrier rc=1 UNKNOWN marker=True`; `no-job/assign-false/resume-false → UNKNOWN tree-guard-unavailable:* marker=False`; `hold rc=1 UNKNOWN output-drain-timeout 1.25 s @timeout 3 marker=False`; `failed rerun rc2=2 NO-REPRO pair_preserved=True` → `RESULT GREEN` (15.8 s) |
| 3 | `python probe_api_pair.py <decl-mutant> …` | 1 | `FAIL P1-api-pointer-width … CreateJobObjectW restype=<class 'ctypes.c_long'> want=c_void_p` — declaration check RED |
| 4 | `python -m pytest tests/test_delta_minimize.py -q -k "pair_write_restores or descendant_spawned_as_the_roots_first_act or mutation_without_a_job_object or mutation_assigning_after_spawn or mutation_without_pair_restore or tree_guard_names"` | 0 | `6 passed, 26 deselected in 14.00s` |
| 5 | `python -m pytest … -k "concurrent_writers or report_claims_no_result or failed_rerun_preserves or failed_rerun_does_not_present"` | 0 | `4 passed … 7.88s` |
| 6 | `python -m pytest … -k "mutation_without_the_output_latch"` | 0 | `1 passed … 5.90s` |
| 7 | `python tools/delta_minimize.py --selftest` | 0 | `10/10 arms … DELTA-MINIMIZE-SELFTEST PASS` (8.9 s) |

## Findings

### A — pair transaction and report commit — TRUE

`tools/delta_minimize.py:765-829` reads both prior targets before writing, writes `minimal.txt` then `neighbor.txt`, verifies each read-back, and on any `OSError` calls `_restore_pair` before re-raising; a restore that cannot complete raises `PairRestoreError` rather than reporting success. `:1149-1187` makes `report.json` the commit point and restores the pair if the report write fails. `:1301-1317` then records `UNKNOWN`/`publish-error:*`, clears every claim and corrects the archived report.

Measured, not asserted: command 1 injected a `PermissionError` on the **second** `os.replace` against a prior pair and the files stayed `OLD-MIN\n`/`OLD-NEI\n`; the same injection with the restore line removed produced `minimal=b'NEW-MIN\n'` (split pair), so the control is falsifiable. Command 1's third arm failed the report commit after the pair landed and the pair was rolled back.

Residual (LOW, code-read): the archive correction at `:1312-1315` is `try/except OSError: pass`; if both the report commit and the archive correction fail, the archive keeps a `MINIMIZED` report for an unpublished run. The top-level report is always corrected. This is a double-failure window, not the shape the finding named.

### B — assignment barrier — TRUE

`prepare()` (`:345-355`) creates the job **before** `subprocess.Popen`, and returns `creationflags=CREATE_SUSPENDED`; `_run_bounded` (`:556-579`) spawns suspended, `bind()` (`:357-377`) assigns and only then resumes (`:401-436`), refusing when `ResumeThread` did not report a previous count of exactly 1.

Measured: command 2's pristine `race` oracle (descendant spawned as the root's literal first statement) returned `MINIMIZED`, `job-object`, no marker. The **0.5 s delay with the barrier intact** also stayed `MINIMIZED` with no marker — the barrier, not interpreter timing, is load-bearing. Removing the flag and keeping the delay leaked a marker (`no-barrier … marker=True`), so the positive control is falsifiable. This closes the r3 finding that a 0.5 s delay leaked.

### C — degraded guard refuses, never MINIMIZED — TRUE

Creation failure raises `TreeGuardUnavailable` before any spawn (`:349-350`), assignment/resume failure raises after a suspended spawn and `_discard_process` kills it (`:365-368`, `:574-579`). `:1286-1291` additionally demotes any `MINIMIZED` whose `tree_guard` is not in `_robust_guard_modes()` (Windows: `job-object` only).

Measured: three separate mutants (`_win_job()`→None, `_assign`→False, `_resume`→False) each produced `rc=1`, `verdict=UNKNOWN`, `reason` `tree-guard-unavailable:{job-object,assign-failed,resume-failed}`, `tree_guard='none'`, and **no marker** — no oracle code executed. The r3 shape (degraded guard publishing MINIMIZED with four survivors) is unreachable in the measured bytes.

### D — pointer-width declarations — TRUE, but unprotected by the repo's gate

`tools/delta_minimize.py:253-273` declares `restype`/`argtypes` for all nine WinAPI calls; `CreateJobObjectW`, `CreateToolhelp32Snapshot` and `OpenThread` return `wt.HANDLE`. Structure fields use `c_size_t` for `SIZE_T`/`ULONG_PTR`; `_ExtendedLimit` measures 144 B.

Measured: command 1 shows the default `c_int` truncating a bit-31 handle while `wt.HANDLE` preserves it; removing the single declaration line turns that check RED (command 3). **Gap:** no arm in `tests/test_delta_minimize.py` and no `--selftest` arm asserts a declaration, so a regression to the default restype would leave the shipped suite green. Recorded under `falta-no-gate:`.

### E — the four r2 defects remain fixed — TRUE

- **drain / root-exits-first** (r2 R-1): command 2's `hold` oracle (root exits, descendant holds stdout 6 s) returned in **1.25 s** at `--timeout 3` with `UNKNOWN output-drain-timeout` and no marker; the job, not the dead root, did the killing (`:639-665`).
- **no result claim after a publish error** (r2 R-2): `:1304-1307` clears claims; command 4's pair test asserted `artifacts == {}`, `elements_out is None`, `minimal_sha256 is None`.
- **one writer per output directory** (r2 R-3): `:687-713`; command 5's two-writer arm passed, and command 6's latch mutation went RED.
- **a failed rerun does not destroy the prior pair** (r2 F-03): command 2's `failed rerun` returned `NO-REPRO` with the pair byte-identical; command 5's `failed_rerun_preserves` arm passed.

### F-1 — the reviewed bytes are not the manifest-bound revision (process, material)

See Preflight. The acceptance clause "verify all five current target hashes against the frozen manifest" is **0/5**. The manifest predates the corrections by ~9–11 minutes and its `files` block equals the r3 review manifest. Consequence: the author's r4 receipt (withheld, hash `d178065e…`) cannot be reconciled with a frozen revision by any third party, and a future reviewer cannot prove the corrections they read are the corrections that were reported. Corrective: regenerate the r4 target manifest **after** the final write, record the r4 receipt hash into it, and dispatch the review against that digest.

## Required mutations

| control | pristine | mutant | required |
|---|---|---|---|
| second top-level replace fails | pair byte-identical | restore removed → `minimal.txt` replaced (`NEW-MIN`) | RED ✅ |
| assignment ordering (0.5 s) | 0 markers | barrier removed + delay → marker written | RED ✅ |
| guard creation/assignment/resume | `MINIMIZED`, `job-object` | forced failure → `UNKNOWN tree-guard-unavailable`, no marker | RED ✅ |
| HANDLE declaration | `restype=HANDLE` | declaration removed → `restype=c_long` | RED ✅ |
| output latch | writer 2 refuses | latch removed → collision (shipped arm) | RED ✅ |

## UNKNOWNs (not green)

- POSIX process-group branch (`:354-355`, `:453-461`) — unmeasured on this host.
- `TerminateJobObject` pathological hang and Ctrl+C cancellation — unexercised.
- A restore that itself fails (`PairRestoreError`) — the top report degrades to `publish-error:PairRestoreError`; which file failed is not in the report. Not injected.
- Effective-payload injection at the lane boundary is orchestrator-held; I verified the captured file exists, not the injection.
- The author's r4 receipt and narrative were deliberately not opened; the r4 author's own measurements are therefore unassessed by design.
- The dispatch packet's PowerShell interpolation was unexpanded (`$(@{schema=…}.header.mission)`, `.out_dir`, `.receipt`): mission/out_dir/receipt were recovered from the frozen TODO and the snapshot, not from the packet.

## Budget

Declared 20 minutes / first output ≤ 90 s / focused module ≤ 90 s. Measured: first tool output within the first minute; the focused pytest slices ran in 14.0/7.9/5.9 s and the selftest in 8.9 s; **total completion exceeded 20 minutes** (manifest archaeology plus two probe scripts). Recorded, not hidden.

## Worklist closure

### C-01
Mission, lane, role, route and target read from the dispatch artifacts; route equals this session's runtime identity (`opencode-go-4/deepseek-v4.1-flash`); stop condition honoured — targets stayed read-only and this verdict was written before the author receipt was opened.

### C-02
Task read from its own artifacts: TODO r0, dispatch snapshot, r4 target manifest, r3 review receipt, r4 author `todo.r0.md`, r2 acceptance receipt. The author receipt was not opened.

### C-03
Readiness basis: 11/11 declared read paths exist; 5/5 target hashes **re-derived and recorded locally**, 0/5 matched against the frozen manifest; skill, TODO-r0 and snapshot digests MATCH; gate AMBER with a granted light lease; no competing lane in `vodrip-r4-review-r2`.

### C-04
Every read path existence-checked before reading. `I:\!manager\tools\worklist-replay.py` exists (the VOD tree has no copy — friction, as the r3 lane also recorded). `state/cards/TC-20261024-cross-project-debug-workflow.md` exists under the manager root.

### C-05
Skill `subagent-worklist` v1.1.3 sha256 `c22ba76f…79a4cd` measured at the declared path and byte-identical to the required digest; TODO r0 = TODO = `2447b1d8…785586e` = snapshot `todo_r0.sha256`; snapshot `36c0b76f…274e7336`. Injection at the harness boundary remains orchestrator-held.

### C-06
This receipt is written at the exact declared path `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md` and nowhere else.

### C-07
No target file written: the five hashes after all probes equal the hashes before them; all scratch is under `G:\Temp\opencode\vodrip-r4-review-r2`; no branch, index, commit or push.

### C-08
Acceptance executed: five claim verdicts with `path:line`, seven commands with rc and observed output, five mutant arms, and an explicit failure of the revision-binding clause.

### C-09
Falsifier attempted in every direction the brief names: restore removed → split pair; barrier removed + delay → marker; job/assign/resume forced to fail → refusal; declaration removed → width check RED. A natural race was not used as proof; the barrier mutant is deterministic (0.5 s delay).

### C-10
Conditional control exercised: positive (pair preserved, barrier holds, refusal, 0 survivors, one writer) and negative (each named mutation RED for its own observable).

### C-11
Lane state: `returned`. Integration, manifest regeneration and card closure belong to the orchestrator; this receipt claims nothing beyond it.

### C-12
Change log appended for every worklist edit: 30 `status` rows, monotonic `r1..r30`, exact before/after item records, no wall-clock timestamps.

### C-13
No `attempted`/`in-progress`/`partial`/blank status; every required id is `done` with an anchored, digest-bound receipt; no blocked row.

### C-14
Closure checked from immutable r0 against this final TODO with strict mode. Exact result: `VERDICT: PASS code=PASS rows=30 required=30 settled=30 counts=done:30,not-applicable:0,waived:0,blocked:0,open:0,doing:0 digests=30/30`, rc=0 (`python tools/worklist-replay.py --r0 … --final … --require-receipt-digests --repo-root <VOD root>`). A non-zero rc would have invalidated this receipt's digest rather than being reported as a pass. Replay PASS proves the worklist transitions and digest bindings only — not functional behaviour.

### C-15
Hand-back receipt is this file, ending in `## SELF-AUDIT` with the exact `7. gate-doubt:` field.

### R-01
Lens declared: independent evidence-only review of the r4 corrective claims, blind to the author's account until the verdict was fixed. Not a design review.

### R-02
Reviewer is not the author: read-only target access, zero target writes, five hashes unchanged before/after; the author lane id differs and its receipt stayed closed.

### R-03
Independent ordering respected: frozen inputs → source/test read → independent probes → verdict → worklist closure. No author receipt, author narrative, other reviewer lane or refuter was opened.

### R-04
No self-approval: nothing in the target was edited in this lane, so no lane edit is part of what is approved; the FAIL on the revision binding is a verdict about the dispatch shape, and I did not repair it.

### R-05
Independent control executed in separate processes against the measured bytes: two probe scripts, five mutants, two pytest slices, one mutation arm and the module selftest. The failure-injection is mine (`os.replace` wrapper, forced guard failures), not the author's read-only trick.

### R-06
Correlated-error risk stated: same CPython and `subprocess` path, same host as the author; the shipped pytest arms are the author's instrument (I executed them, but their assertions are the author's), so the load-bearing evidence is the two probe scripts and their mutants. Model diversity is absent (single model family); mechanical controls carry the weight.

### R-07
Verdict line present at the top, split into the binding failure and the five mechanism results, with `file:line` and named UNKNOWNs.

### T-01
Target paths hashed against the frozen manifest (0/5 MATCH, recorded with bytes and mtimes), the r3 reviewer receipt read, and the r4 author receipt withheld.

### T-02
Failed second-pair replace audited: rollback measured byte-identical, restore-removed mutant splits the pair, report-commit failure rolls the pair back, and the archived report is corrected.

### T-03
Process membership-before-user-code audited with a deterministic first-instruction descendant oracle and a 0.5 s assignment delay, plus the barrier-removed mutant that goes RED.

### T-04
Job creation/assignment/resume failure audited: three forced-failure mutants each return `UNKNOWN tree-guard-unavailable:*` with no oracle execution and no surviving descendant.

### T-05
Pointer-width declarations verified (three HANDLE-returning calls, nine declarations, 144 B extended-limit struct) and the declaration mutation turns the check RED; handle/job cleanup is bounded (`KILL_WAIT_S`, `guard.close()`).

### T-06
The four r2 defects re-measured with focused arms only (`6 passed`, `4 passed`, `1 passed`, `10/10 selftest arms`); no full suite.

### T-07
Targeted falsifiers run and the remaining host-bound unknowns named (POSIX, termination hang, cancellation, restore-failure, payload injection).

### T-08
Blind independent receipt written at the declared path and every reviewer TODO row replayed strictly from r0.

## SELF-AUDIT

1. **Protocols missing.** Three, named: (a) POSIX branch unmeasured on this host; (b) `TerminateJobObject` hang and Ctrl+C cancellation unexercised; (c) I did not regenerate the manifest (not my write set), so the revision binding stays RED for the orchestrator.
2. **Extra verification.** Beyond the brief: a `os.replace` wrapper that fails on an exact call index (independent of the author's read-only-file trick); a delay-with-barrier-intact arm that isolates the barrier from timing; three separate guard-failure mutants (create/assign/resume) rather than one; a declaration mutant proving the width check can go RED while the shipped suite stays green.
3. **New checkboxes (named, mechanical).**
   - `manifest-after-last-write:` the target manifest's mtime must be ≥ every file mtime it names; fail the dispatch if not.
   - `declarations-control:` a selftest arm asserting `restype is wt.HANDLE` for every HANDLE-returning call.
   - `restore-failure-report:` a `PairRestoreError` must name the file that could not be restored in `report.json`.
4. **Review by another subagent.** None in this lane — this is the review seat. The claim most worth attacking next: whether C-1's archive-correction window (double failure) is reachable in practice, and whether the revision-binding failure should itself block the r4 acceptance rather than only the dispatch.
5. **Confidence.** High on A, B, C, D and E — each has an executed command, rc and observable, and each mutant turned RED. High on the 0/5 hash mismatch (two independent derivations, before and after probes). Medium on the archive-correction residual (code-read, not injected). Low on anything outside Windows.
6. **Not verified.** POSIX, cancellation, termination hang, a restore that itself fails, effective payload injection, the author's own measurements, live VOD.
7. gate-doubt:
   - verde-de-verdade: the r4 mechanisms are green because a child really is created suspended and assigned before it runs (marker absent with a 0.5 s delay, marker present the moment the barrier is removed), the second pair write really is rolled back (byte-identical under an injected failure), and a missing job really refuses instead of degrading (UNKNOWN, no marker) — each measured on the bytes I hashed, not inferred from the author's run.
   - falta-no-gate: nothing in `tests/test_delta_minimize.py` or `--selftest` asserts a ctypes declaration, so a silent regression to the default `c_int` would keep 30/30 green; and nothing asserts that the target manifest is newer than the files it names, which is exactly how this dispatch shipped a stale `target_revision`.
   - gate-melhor: add the `declarations-control` arm to the focused module and a `manifest-after-last-write` precondition to the dispatch validator; both are one-shot mechanical checks that fail on today's r4 dispatch.
