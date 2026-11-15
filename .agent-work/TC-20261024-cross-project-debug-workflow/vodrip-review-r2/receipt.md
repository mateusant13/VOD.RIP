# Review receipt — VOD.RIP delta reducer post-fix acceptance (`vodrip-review-r2`)

**Lane:** `vodrip-review-r2` · role: reviewer (post-fix acceptance) · `target_access: read-only` · `output_write: permitted`
**Mission:** TC-20261024-cross-project-debug-workflow
**Route:** `opencode-go-3/deepseek-v4.1-flash` — declared in the TODO header and in the lane `dispatch-snapshot.json`, and equal to this session's runtime identity. No other provider or model was used.
**Review sequence:** post-fix acceptance after two sequential pre-fix reviews. Read: `brief.md`, `todo.r0.md`, `todo.md` (byte-identical to r0 at start), `target-manifest.json`, the lane `dispatch-snapshot.json`, the task-card dispatch section for this lane, the five frozen target files, the two pre-fix receipts (`vodrip-review-r1`, `vodrip-refuter-r2`), the declared `subagent-worklist` skill, and `tools/worklist-replay.py`. **Not opened:** the post-fix author receipt, any author narrative, `vodrip-delta-minimize-r1/r2`, `vodrip-refuter-r1`, credentials or provider configuration.

## VERDICT

```
VERDICT: ACCEPT — every specified acceptance control passed.
NARROWED DEFECT OPEN: F-01 is only partially fixed. The tree bound holds while
the root is alive; it does NOT hold when the root exits before --timeout and a
descendant holds stdout (measured 8.19 s at --timeout 1). See R-1.
```

The specified falsifier **passed**: the tree-kill mutation turns the focused marker control RED, the pristine control stays GREEN, and the timed-out child never writes its delayed marker. Fail-match mutation sensitivity also turns RED. F-02…F-09 are mechanically fixed and re-measured. One pre-fix finding (F-01) survives in a narrower shape, and three low-severity residuals are recorded rather than hidden.

## Preflight — paths and digests verified before any target read

All paths were `Test-Path -LiteralPath`-checked before reading. Target hashes were re-derived before and after every probe.

| file | declared (`target-manifest.json`) | measured | result |
|---|---|---|---|
| `AGENTS.md` | `739f049ee9546f1d202e3e4564f174b294b7b71027b55d26db8656ed0cf5d5d6` | identical | MATCH |
| `.agents/skills/bug-hunt/SKILL.md` | `fdd21acde968e1a71efbd4abf99f38f996cc74165cc4b37836954fbd7c5b7b46` | identical | MATCH |
| `.agents/skills/postmortem/SKILL.md` | `97bab0c886cc5c0398ef00ce8647716b898b0aba0d9e0a14ada05df2fa5bd842` | identical | MATCH |
| `tools/delta_minimize.py` | `7b459b6c424dcf70f8c8fee4f57c88352acbcb7f9e7336d9408acb8b813920dc` | identical | MATCH |
| `tests/test_delta_minimize.py` | `0dea4b2b5cad82aadec13fd11e6fa577bfe709dfa4a714435862f3fbd9bfff33` | identical | MATCH |

`target-manifest.json` sha256 = `9adc27d764ce0d176cd42867b947f8fbc4104b9fd7dbdec213429ed4a4a2fea0` = the TODO's declared `target_revision` `content_manifest_sha256`. `git rev-parse HEAD` = `a83554fde6dffcb85b0193a8fdd269a208bc82bb` = `target_head`; the five files are `M AGENTS.md` + four `??` in the worktree, so the manifest bytes, not the commit, are what was reviewed.

| bound artifact | declared | measured | result |
|---|---|---|---|
| `todo.r0.md` | `d1b41f789b1ac8adf15610a42d2aabc0f5a202d670f50df8e30ba77695d228ed` | identical | MATCH |
| `target-manifest.json` | `9adc27d764ce0d176cd42867b947f8fbc4104b9fd7dbdec213429ed4a4a2fea0` | identical | MATCH |
| `brief.md` | `83a0fab2229772cbfe09119220c2f766c8930b99a7d4248f2074f03caf1f72f3` | identical | MATCH |
| skill `I:\!manager\skills\subagent-worklist\SKILL.md` | `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd` | identical; `.agents` copy byte-identical | MATCH |

`required_ids` = the 27 rows `C-01..C-15, R-01..R-07, T-01..T-05`. `todo.md` and `todo.r0.md` were byte-identical before any lane write. **Anchor:** `state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-review-r2` resolves under the manager root `I:\!manager`; `## dispatch-vodrip-review-r2` is at line 192, and the replay's heading rule maps it to `dispatch-vodrip-review-r2`. A strict reading relative to the VOD root finds no card — recorded as friction, not a lane defect.

## Commands run (synthetic inputs only; no live VOD, full suite, build, index or benchmark; no target edits)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 tests/test_delta_minimize.py` (`PYTHONDONTWRITEBYTECODE=1`) | **0** | 21/21 `ok`, `test_delta_minimize: PASS`, 19.98 s |
| 2 | `py -3 tools/delta_minimize.py --selftest` | **0** | `DELTA-MINIMIZE-SELFTEST PASS (9/9 arms)`, 4.47 s, `leaked=[]` |
| 3 | `probe.py` (TREE-A, TREE-B, STALE, FAILRC0, MULTISET, DIGEST, HARDLINK, SYMLINK, CAP, ARCHIVE, CONCURRENT) | 0 | lines below, 22.42 s |
| 4 | `treemut.py` (pristine vs tree-kill-removed, isolated copies) | 0 | `PRISTINE GREEN` / `MUTATED RED`, 1.70 s / 3.19 s |
| 5 | `mutate.py` (tree-kill arm, fail-match arm, NO-REPRO, INCOMPLETE, concurrency) | 0 | lines below, 33.34 s |
| 6 | `orphan.py` (descendant closes stdio, writes late) | 0 | `marker_at_return=False marker_after_6s=True` |
| 7 | `hold.py` (root exits, descendant holds stdout 8 s) | 0 | `elapsed_s=8.19` at `--timeout 1` |

Verbatim probe lines:

```
TREE-A rc=1 elapsed_s=1.69 verdict=UNKNOWN reason=first-trial:timeout marker_written=False
TREE-B rc=1 elapsed_s=2.20 verdict=UNKNOWN reason=first-trial:output-drain-timeout marker_written=True
STALE run1_rc=0 run1_verdict=MINIMIZED run2_rc=1 top_verdict=UNKNOWN top_reason=input-error:FileNotFoundError top_artifacts={} pair_preserved=True archived_run1=True
FAILRC0 rc=3 report=False report_exists=False stderr='delta_minimize: USAGE: --fail-rc must be > 0'
MULTISET rc=0 in=3 out=2 removed=['BAD'] arithmetic=True
DIGEST rc=0 report_sha=580fcc…07380 file_sha=580fcc…07380 equal=True source=raw-file-bytes
HARDLINK rc=1 sentinel='keep\n' stderr='delta_minimize: UNKNOWN: UnsafeOutputPath: hardlink:candidate.txt'
SYMLINK rc=1 sentinel='keep\n' stderr='delta_minimize: UNKNOWN: UnsafeOutputPath: symlink:candidate.txt'
CAP rc=1 elapsed_s=0.22 verdict=UNKNOWN reason=first-trial:signature-mismatch
ARCHIVE rc=0/0/0 id1=3b6acb476c8b37bb id2=3b6acb476c8b37bb-1 id3=3b6acb476c8b37bb ids_differ_same_outdir=True fresh_outdir_id_equal=True first_archive_kept=True archive_bytes_equal=True
CONCURRENT rc=0/1 run_ids=['3b6acb476c8b37bb', '3b6acb476c8b37bb'] archives=['3b6acb476c8b37bb']
SELFTEST rc=0 elapsed_s=4.47 leaked=[] last='DELTA-MINIMIZE-SELFTEST PASS (9/9 arms)'
TREEMUT PRISTINE control=GREEN rc=1 elapsed_s=1.70 reason=first-trial:timeout marker_written=False
TREEMUT MUTATED  control=RED   rc=1 elapsed_s=3.19 reason=first-trial:timeout marker_written=True
MUT-SIG focused_control=RED rc=1 verdict=UNKNOWN reason=first-trial:signature-mismatch
MUT-SIG shipped_positive_arm=RED rc=1
MUT-SIG selftest rc=1 last='DELTA-MINIMIZE-SELFTEST FAIL (8/9 arms)'
SIG-POSITIVE rc=0 verdict=MINIMIZED retained=['BAD']
NOREPRO-REAL rc=2 verdict=NO-REPRO artifacts={} pair_preserved=True
INCOMPLETE-MIDRUN verdict=INCOMPLETE reason=run-started run_id=None
CONCURRENT top_verdict=UNKNOWN top_reason=publish-error:PermissionError archives=['341020a68b555c3b'] rc=1/1
ORPHAN-AFTER-RETURN elapsed_s=0.38 rc=1 verdict=UNKNOWN reason=budget-exhausted:max-trials=3 marker_at_return=False marker_after_6s=True
HOLD-ROOT-EXITED elapsed_s=8.19 timeout=1 rc=1 verdict=UNKNOWN reason=first-trial:output-drain-timeout marker_at_return=True
```

## Claim-by-claim result against the frozen post-fix bytes

### F-01 — timeout is a process-tree wall bound — **PARTIALLY FIXED (root-alive: PASS; root-exited: UPHELD defect)**

`_kill_tree` (`tools/delta_minimize.py:163-182`) is real: `taskkill /F /T /PID` on Windows, `os.killpg` on a `start_new_session` group on POSIX. The timeout branch (`:242-265`) kills the tree before returning. Measured with an oracle that spawns a stdout-inheriting descendant sleeping 3 s and then sleeps 30 s:

```
PRISTINE --timeout 1: rc=1 elapsed_s=1.70 reason=first-trial:timeout marker_written=False  => GREEN
MUTATED  --timeout 1: rc=1 elapsed_s=3.19 reason=first-trial:timeout marker_written=True   => RED
```

The mutation removes only the `taskkill`/`killpg` block and keeps `proc.kill()`. The focused control requires (UNKNOWN verdict) ∧ (elapsed ≤ timeout + 4 s) ∧ (no delayed marker); it goes GREEN on the shipped bytes and RED on the mutation. **The specified falsifier is met.**

The drain branch is **not** bounded the same way. When the root exits before `--timeout` and a descendant holds stdout, `_kill_tree(proc)` at `:273` receives an already-exited root pid, so `taskkill /T` is a no-op; `pipe.close()` at `:275` then blocks until the descendant closes stdout. Measured:

```
root exits rc=2, descendant holds stdout for 8 s:
HOLD-ROOT-EXITED elapsed_s=8.19 at --timeout 1, verdict=UNKNOWN, reason=first-trial:output-drain-timeout
```

That is 8.2× the declared cap and scales with the descendant's lifetime, so the docstring's "worst case is max_trials * (timeout + margin)" (`:26-27`), `AGENTS.md:244-250`, `bug-hunt/SKILL.md:66-71` and `postmortem/SKILL.md:81-84` are false for this shape. The verdict stays `UNKNOWN` (honest), so this is a bound defect, not a false claim. Also measured: a descendant that closes stdio is never signalled at all — `ORPHAN-AFTER-RETURN` returned in 0.38 s and the marker appeared after 6 s. Severity: MEDIUM (same class as the pre-fix F-01, narrower trigger).

### F-02 — rc and `report.json` disagree after a failed rerun — **FIXED**

`run()` publishes an `INCOMPLETE` skeleton before reading the input (`:663-664`) and republishes `UNKNOWN` on an input error (`:666-672`); `minimal.txt`/`neighbor.txt` are touched only by `_publish_run` with non-`None` text (`:643-646`). Measured in a reused out-dir:

```
run1 rc=0 MINIMIZED; run2 missing --input rc=1
top_verdict=UNKNOWN top_reason=input-error:FileNotFoundError top_artifacts={} pair_preserved=True archived_run1=True
```

Mid-run publication is also honest: after 0.5 s of a hanging rerun the top report read `verdict=INCOMPLETE reason=run-started`. Residual nuance (R-2): a **publish-error** report keeps result fields — see below.

### F-03 — a non-MINIMIZED run deletes the prior verified pair — **FIXED**

`:35-38` and `:643-646` replace the pair only on `MINIMIZED`. Measured: `NOREPRO-REAL rc=2 verdict=NO-REPRO artifacts={} pair_preserved=True` with byte-identical `minimal.txt`. The pair survives a failed rerun; the archive keeps the producing run's own report.

### F-04 — `--fail-rc 0` accepted — **FIXED**

Validated in `Oracle.__init__` (`:342-343`), `run()` (`:655-656`) and the CLI (`:821-823`). Measured: `rc=3`, no `report.json`, `delta_minimize: USAGE: --fail-rc must be > 0`.

### F-05 — duplicate elements vanish from `removed` — **FIXED**

`multiset_delta` (`:125-139`) consumes one matching copy per element. Measured `BAD\nBAD\nPAIR → in=3 out=2 removed=['BAD']`, and `in - out == len(removed)` is true.

### F-06 — `input_sha256` was a normalised-render digest — **FIXED**

`sha256_file_bytes(raw)` at `:674`, with `input_sha256_source: "raw-file-bytes"` (`:576`). Measured on a file with no trailing newline: `report_sha == file_sha`, `equal=True`. Artifact digests remain digests of the exact bytes written (`:728-729`).

### F-07 — `--selftest` leaked a temp directory — **FIXED**

`selftest()` now wraps `_selftest_root` in `try/finally: shutil.rmtree` (`:897-902`). Measured `leaked=[]` around a `9/9` run.

### F-08 — a pre-existing link was followed at `candidate.txt` — **FIXED**

`_assert_safe_outputs` (`:289-304`) refuses an `out_dir` symlink and any existing symlink/hardlink at `candidate.txt`, `minimal.txt`, `neighbor.txt`, `report.json`; `_atomic_write_text` (`:307-322`) writes beside and `os.replace`s, never through a link. Measured with both link kinds (symlink creation succeeded on this host, so it was exercised, not inferred):

```
HARDLINK rc=1 sentinel='keep\n' stderr=UnsafeOutputPath: hardlink:candidate.txt
SYMLINK  rc=1 sentinel='keep\n' stderr=UnsafeOutputPath: symlink:candidate.txt
```

### F-09 — no arm supplied a **matching** `--fail-match` — **FIXED**

The matcher is `if self.fail_match and self.fail_match not in (out + err)` (`:386-389`). A positive arm now exists in the selftest (`:1014-1024`, arm 6b) and in the tests (`tests/test_delta_minimize.py:291-297`). Measured:

```
SIG-POSITIVE rc=0 verdict=MINIMIZED retained=['BAD']
MUT-SIG (matcher replaced by `if self.fail_match:`) focused_control=RED, shipped_positive_arm=RED, selftest 8/9 (rc=1)
```

### F-10 — "canonical" used in two scopes — **NARROWED, unchanged (docs only)**

`AGENTS.md:216-218` calls `.agents/skills/postmortem/SKILL.md` "the canonical copy … (`.omp/skills/postmortem/` is a one-line adapter)"; the same file at `:8-10` says "Adapted from the shared canonical skill (`I:\!manager\…`)"; `bug-hunt/SKILL.md:10-13` says the manager copy is canonical and this file is the adapter. The two statements do not disagree about which file to edit (AGENTS and the `.omp` adapter both resolve `.agents`), so this remains a wording overload, not a contradiction. LOW, not a code defect.

### F-11 — duplicate `postmortem` id; no `.omp` adapter for `bug-hunt` — **NARROWED, unchanged (out of the five-file set)**

On disk `.omp/skills/` still holds `postmortem` + `steady-watcher` and no `bug-hunt`; both `postmortem` files declare `name: postmortem`. The `.omp` adapter itself declares `.agents/skills/postmortem/SKILL.md` the OpenCode-discovered path, which bounds the active-harness harm. Not in the frozen five-file fix set; recorded, not scored as a fix failure. LOW.

### F-12 — the declared dispatch anchor did not resolve — **FIXED**

`## dispatch-vodrip-review-r2` exists at `I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md:192`; applying the replay's own heading rule yields `dispatch-vodrip-review-r2`. MATCH.

## Required mutations (isolated copies; target untouched)

| control | pristine | mutated | required |
|---|---|---|---|
| tree-kill branch removed (`taskkill`/`killpg` → `pass`, `proc.kill()` kept) | GREEN, 1.70 s, no marker | **RED**, 3.19 s, marker written | RED ✅ |
| fail-match matching disabled (`if self.fail_match:`) | MINIMIZED, rc=0 | **RED**, rc=1, UNKNOWN | RED ✅ |

The shipped `test_timeout_bounds_the_whole_child_tree` also went RED on the tree-kill mutation (`AssertionError: 20.188…`), so the shipped suite is red-capable for that mutation; it detects it via the elapsed bound (the surviving descendant blocks `pipe.close()` for its lifetime), not via a marker assertion. That is a weaker signal than the focused control, and it is the gate-doubt logged below.

## Residuals and UNKNOWNs

- **R-1 (MEDIUM, measured) — F-01 drain shape.** Root exits before `--timeout`, descendant holds stdout → the trial returns only when the descendant exits (`8.19 s` at `--timeout 1`). A descendant that closes stdio is never signalled (`0.38 s` return, marker after 6 s). Cause: `_kill_tree(proc)` at `:273` targets a dead root; `pipe.close()` at `:275` waits for the last writer. Falsifier: a stdout-holding descendant that still returns within `timeout + margin`. Not observed.
- **R-2 (LOW, measured) — publish-error keeps result fields.** Measured top report: `verdict=UNKNOWN reason=publish-error:PermissionError retained=['n1','BAD','PAIR'] removed=[] elements_out=3 artifacts={}`. The verdict is authoritative and artifacts are cleared, but `retained`/`removed`/`elements_out` survive on a report whose documentation says "nothing was claimed" (`:12-13`). Falsifier: `retained is None` on every UNKNOWN report.
- **R-3 (LOW, measured) — concurrent writers collide.** Two processes on one out-dir both compute the same `run_id` (`_next_run_id`, `:604-614`, checks only on-disk dirs) and race `os.replace` (`:638`). Measured `rc=0/1` and `rc=1/1`; in the second the authoritative top report was `UNKNOWN publish-error:PermissionError` with one archive. The tool is single-writer by usage, but the assumption is undeclared. Falsifier: two writers produce two archives and a top report that matches one of them.
- **R-4 (UNKNOWN).** POSIX branch (`:174-178`, `:194-196`) is present but unmeasured on this Windows host; the same dead-root limitation is expected because `os.getpgid` on an exited pid raises into the `except OSError` swallow.
- **R-5 (UNKNOWN, code-inspected).** Cancellation: no signal handler, `try/finally` or `atexit` around `Popen`; a Ctrl+C can leave the oracle tree running, while publication stays safe (top report remains `INCOMPLETE`). Not exercised (synthesising a console control event would itself disturb the shared console).
- **R-6 (UNKNOWN).** A failing/unavailable `taskkill` is swallowed (`:172-173`); the bound then degrades to R-1. Not exercised.
- **R-7 (UNKNOWN).** Effective payload injected at the lane boundary is orchestrator-held; I verified artifact digests, not injection.
- **R-8 (UNKNOWN).** No live VOD repro was used, by the brief; nothing here says the reducer works on a real capture.

## Worklist closure

### C-01
Mission, lane, role, route and target read from the dispatch artifacts; route equals this session's runtime identity (`opencode-go-3/deepseek-v4.1-flash`).

### C-02
`brief.md`, `todo.r0.md`, `target-manifest.json` and the lane `dispatch-snapshot.json` read as the task's own artifacts; author receipt and narrative not opened.

### C-03
Readiness basis: 11/11 declared paths exist, 5/5 target hashes MATCH, `HEAD` MATCH, 4/4 snapshot digests MATCH, skill digest MATCH at both declared paths.

### C-04
Every declared path was existence-checked before reading; the target card resolves under the manager root at line 192.

### C-05
Skill `skills/subagent-worklist/SKILL.md` v1.1.3 sha256 `c22ba76f…9f79a4cd`, identical at `.agents`; the four snapshot digests MATCH; injection remains R-7.

### C-06
This receipt is written at the exact declared `receipt.md` path and nowhere else.

### C-07
Target 5/5 sha256 unchanged before/after every probe; `git status` identical; all writes confined to the owned lane dir and `G:\Temp\opencode` scratch.

### C-08
Acceptance executed: per-claim verdicts, path:line evidence, commands with rc/output, mutations, residuals and UNKNOWNs.

### C-09
Falsifier attempted: tree-kill and fail-match mutations both turned the focused controls RED; the timed-out child wrote no marker. The drain shape produced a counterexample (R-1) rather than a pass.

### C-10
Controls exercised: positive (MINIMIZED + pair, matching signature, archive equality), negative (timeout UNKNOWN, NO-REPRO, link refusal), mutation (both required mutants RED).

### C-11
Lane state reconciled: `todo.md` 27/27 rows settled; `todo.r0.md` left pristine at `d1b41f78…228ed`.

### C-12
Change log appended r1..r27, one `status` row per item, exact before/after records, monotonic revisions, no wall-clock values.

### C-13
No `attempted`, `in-progress`, `partial` or blank status used; every required id is `done`; no blocked row.

### C-14
Closure checked against the lane `dispatch-snapshot.json`: `required_ids` 27/27, `todo_r0_sha256` MATCH; the declared anchor resolves at card line 192.

### C-15
Hand-back receipt is this file, ending in `## SELF-AUDIT`.

### R-01
Lens declared: evidence-only post-fix acceptance of the reducer's declared guarantees and the bug-hunt/postmortem wiring.

### R-02
Reviewer is not the author: read-only target access, zero target writes, five hashes unchanged; authorship is outside my read paths.

### R-03
Independent ordering respected: preflight → frozen bytes → independent probes; no author receipt, narrative or prior review outside the two declared pre-fix receipts.

### R-04
No self-approval: nothing in the target was edited, so there is no self-review to approve.

### R-05
Independent control executed: my own marker oracle, my own timing harness, and two isolated mutations of the shipped tool.

### R-06
Correlated-error risk: my probes use the same CPython/`subprocess` path as the tool, and every oracle is mine. Bounds: the tree results are timing measurements, the mutations are real code changes run against the shipped suite, and the archive check compares actual bytes across fresh out-dirs.

### R-07
Verdict line present at the top, split into the specified-control result and the one narrowed defect.

### T-01
F-01..F-12 re-derived from the frozen post-fix bytes and the two pre-fix receipts; classifications: 8 fixed, 2 narrowed-unchanged, 1 partially fixed, 1 fixed (F-12).

### T-02
Process-tree timeout challenged with a delayed marker and a tree-kill mutation: pristine GREEN (1.70 s, no marker), mutated RED (3.19 s, marker). Root-exited drain produced the narrowed defect R-1.

### T-03
Stale rerun, prior-pair preservation, versioned archive, raw-input digest and duplicate arithmetic challenged: all fixed; archive `id1`/`id1-1`, fresh-dir determinism and archive-byte equality measured.

### T-04
Hardlink and symlink sentinels refused with the sentinel intact; selftest leaves no temp directory; `--fail-rc 0` returns `USAGE` with no report.

### T-05
Positive fail-match mutation goes RED; skill/AGENTS claims assessed (F-10/F-11 narrowed, docs consistent on the edit target); focused controls and R-1..R-8 recorded.

## SELF-AUDIT

1. **Protocols missing.** Three, named: (a) the effective-payload half of C-05 is orchestrator-held (R-7); (b) POSIX and cancellation were code-inspected, not exercised (R-4/R-5); (c) no task-event record was needed, so the replay's approval/waiver paths were not exercised. The dispatch anchor resolves only against the manager root, which is a path-scope ambiguity, not a missing card.
2. **Extra verification.** Beyond the brief: two isolated mutations run against the shipped suite, a concurrent-writer probe, a mid-run `INCOMPLETE` read, a late-marker oracle that closes stdio, and an 8 s stdout-holding drain probe.
3. **New checkboxes (named, mechanical).**
   - `drain-bound:` a trial whose root exits while a descendant holds stdout must return within `timeout + margin`; fail if elapsed exceeds it.
   - `unknown-no-result:` every UNKNOWN report must have `retained`, `removed` and `elements_out` null.
   - `single-writer:` two writers on one out-dir must either serialize or refuse; a publish error must not replace a verified top report.
4. **Review by another subagent.** None in this lane — this is the acceptance pass. The two verdicts most worth attacking: R-1's severity (is a root-exiting oracle a plausible repro?) and R-3's scope (is concurrent writing a supported use?).
5. **Confidence.** High on the measured fixes and both mutations (each has a command, rc and elapsed). High on R-1 (8.19 s is a direct measurement). Medium on R-2/R-3 severity. Low on anything outside Windows (R-4). What would move me: a stdout-holding descendant that still returns within `timeout + margin` (kills R-1), or a concurrent-writer serialization that keeps a verified top report (kills R-3).
6. **Not verified.** R-4..R-8; no live VOD capture; no full suite/build/index/benchmark; the official replay result is recorded after these bytes are frozen.
7. gate-doubt:
   - verde-de-verdade: the shipped 21/21 and 9/9 are green because the fixed code really answers those arms; I re-ran both and then attacked paths they do not cover (matching signature, marker timing, root-exited drain).
   - falta-no-gate: no shipped gate asserts that a timed-out trial leaves no delayed marker, and none asserts elapsed for the root-exited drain shape; a regression to R-1 stays green today except through the incidental 20 s pipe-close block.
   - gate-melhor: add the `drain-bound` arm to `test_timeout_bounds_the_whole_child_tree` and assert a marker file is absent after the tree timeout; add `unknown-no-result` and `single-writer` arms.

## Friction (one per turn)

The shipped `test_timeout_bounds_the_whole_child_tree` has no marker assertion, so its RED on the tree-kill mutation comes from `pipe.close()` blocking for the descendant's lifetime — an incidental 20 s stall, not the guarantee under test. A future refactor that drains differently could make that arm green while detached descendants survive. The focused marker control in this receipt is the missing gate.

The card path is also root-relative to `I:\!manager`, while the lane TODO's other paths are absolute under the VOD root; a reader who resolves `state/cards/…` against the target sees a missing card. Both are dispatch hygiene, not target defects.
