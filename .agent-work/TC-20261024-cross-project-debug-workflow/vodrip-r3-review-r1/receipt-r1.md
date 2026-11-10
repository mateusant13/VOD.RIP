# Independent review — VOD.RIP delta reducer corrective r3 (`vodrip-r3-review-r1`)

**Lane:** `vodrip-r3-review-r1` · role: reviewer (independent second-stage, evidence-only) · `target_access: read-only` · `output_write: permitted`
**Mission:** TC-20261024-cross-project-debug-workflow
**Route:** `opencode-go-3/deepseek-v4.1-flash` — declared in the TODO header and in this session's runtime identity. No other provider or model was used.
**Review sequence:** independent second-stage review after the r2 findings and the corrective r3 author lane. Read: `AGENTS.md`, the bug-hunt and postmortem skills, the frozen pre-fix (baseline) manifest, the independent r2 receipt, the current r3 review target manifest, `tools/delta_minimize.py`, `tests/test_delta_minimize.py`, the required skill, and this lane's TODO/snapshot. **Not opened before this verdict was written:** the r3 author receipt, any author narrative, `vodrip-corrective-r3/**`, `vodrip-delta-minimize-r1/r2`, the refuter receipts, credentials, live VOD data.

## VERDICT

```
VERDICT: FAIL (REFUTED) — all four r2 defects are verified fixed on the exact r3
bytes, but two material r3 claims do not survive independent measurement, one
degraded-host caveat is real, and one Windows declaration is latent-unsafe.
```

| # | Claim under test | Independent result |
|---|---|---|
| R-1 | root-exits-first drain is bounded | **FIXED — measured** (1.14 s at `--timeout 5` against a 60 s stdout holder; no survivor) |
| R-2 | a publish error makes no result claim | **FIXED for the report** (`UNKNOWN`, `artifacts={}`, claims null) |
| R-3 | one out-dir, one writer | **FIXED — measured** (external lock holder → rc=1, `output-dir-in-use`, no report) |
| C-A | a failed rerun leaves the earlier pair in place | **REFUTED — measured** (`minimal.txt` replaced by an unverified reduction before the failure) |
| C-B | descendants die by handle even after the root is gone | **REFUTED as unconditional** (no assignment barrier; widened copy leaks a surviving descendant; natural Python window 0/6) |
| C-C | `MINIMIZED` implies the tree was bounded | **CAVEAT — measured** (degraded guard returns `MINIMIZED` with 4 survivors; `tree_guard` discloses it) |
| C-D | job-object API declarations are correct | **LATENT** (`CreateJobObjectW` keeps default `c_int` restype; handles measured 10-bit, so no observed failure) |

## Preflight — paths and digests verified before any target read

| artifact | declared | measured | result |
|---|---|---|---|
| `AGENTS.md` | `fe86a3a4e1d6a80b770456af92252d1ad9031e4b68564e1061b78998de843489` | identical | MATCH |
| `tools/delta_minimize.py` | `980b6b2cbd4aed8b89cf877cad86fbc55b9e987b4b009e7d1d09be6411ae63f9` | identical | MATCH |
| `tests/test_delta_minimize.py` | `7b507960f1ccc9bf2e5365328c343bb6533be92b2c7f659dfb36869a5c4834c5` | identical | MATCH |
| `.agents/skills/bug-hunt/SKILL.md` | `206af1b3fc552b26d7afebcfa61ccfd995527526d67d675ca58bf7298ff020c9` | identical | MATCH |
| `.agents/skills/postmortem/SKILL.md` | `33682d86b87deb0d85595416e565710156aa6974dc720d2e40353d2fa1a943b4` | identical | MATCH |
| r3 review manifest | `b15f64fed207085c764ed04b0829ac6c2a42be80e3eae048fe175f6157156420` | identical | MATCH |
| baseline (pre-fix) manifest | `98b9f744a705800d44ebdee340d3de548283b27fa201a89e5d9e50ab0e0e05bf` | identical | MATCH |
| r2 independent receipt | `42684e16a7386540236dfc186e3471527d32d72e319230ac88b8f28c12133325` | identical | MATCH |
| skill `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` | `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd` | identical | MATCH |
| lane `todo.md` / `todo.r0.md` | `0e4d559829daa2c8b0fc27b84b0f7d338ac43ec42564bf1f760d84994554753c` | identical to each other | MATCH |
| lane `dispatch-snapshot.json` | `03c74d7ad04598ce7b7fb2c1d62f60496dd06a38083ee00aca137463ba641807` | identical | MATCH |

The five target files are the same bytes the r3 review manifest names; the manifest is the revision under review (`target_revision`), not a commit. `required_ids` = 28 rows (`C-01..C-15`, `R-01..R-07`, `T-01..T-06`).

## Commands run

Synthetic inputs only; no full suite, build, index, benchmark, live VOD, commit or push. Scratch: `G:\Temp\opencode\vodrip-r3-review-r1`. Fleet gate at start: **AMBER** (`commit-pct=86.5 >= 80.0`), heavy refused; light lease `6628cb03816b4a15a7f7290e82d2aab4` granted and renewed (TTL 300 s). Steady Watcher: cruise / AFK / memory warn.

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 probe_api.py` | 0 | `default_restype=556 typed=556 equal=True`; both 10-bit |
| 2 | `py -3 run_lock.py` | 0 | `LOCK rc=1 report_exists=False stderr=output-dir-in-use`; `HARDLINK rc=1 sentinel='keep\n'`; `SYMLINK rc=1 sentinel='keep\n'` |
| 3 | `py -3 run_pair.py` | 0 | run1 `MINIMIZED` minimal=`BAD\nPAIR\n`; run2 `UNKNOWN publish-error`; `pair_before_intact=False minimal_changed=True` |
| 4 | `py -3 run_hold.py` | 0 | `HOLD rc=1 elapsed=1.14s (timeout=5, cap=10) guard=job-object reason=first-trial:output-drain-timeout marker_now=False` |
| 5 | `py -3 run_race.py` | 0 | 6/6 `rc=1 elapsed≈1.10s guard=job-object marker=False` → `survived=0/6` |
| 6 | `py -3 run_window.py` | 0 | `WINDOW rc=1 elapsed=2.62s guard=job-object reason=first-trial:timeout marker=True` |
| 7 | `py -3 run_degraded.py` | 0 | `SHIPPED MINIMIZED job-object survivors=0`; `DEGRADED MINIMIZED taskkill survivors=4` |
| 8 | `py -3 -c "<cold ctypes+WinDLL+CreateJobObjectW>"` | 0 | `true_cold_binding_s=0.0040` |

## Findings

### REFUTED-1 — a failed rerun does **not** always leave the earlier pair in place

`AGENTS.md:265-266` says "`minimal.txt` and `neighbor.txt` are replaced only by a `MINIMIZED` run; a failed rerun leaves an earlier pair in place". The docstring repeats it at `tools/delta_minimize.py:40-43`. The publication order at `tools/delta_minimize.py:930-933` is: archive → `minimal.txt` → `neighbor.txt` → `report.json`. A failure on the `neighbor.txt` replace therefore leaves the **previous** `minimal.txt` already overwritten, the pair split, and the report correctly `UNKNOWN` with `artifacts={}`.

Measured (command 3):

```
PAIR run1_rc=0 verdict=MINIMIZED minimal=b'BAD\nPAIR\n'   (neighbor b'PAIR\n')
PAIR run2_rc=1 verdict=UNKNOWN reason=publish-error:PermissionError artifacts={}
PAIR pair_before_intact=False minimal_changed=True        (minimal.txt now b'BAD\n')
```

The report is honest; the **filesystem pair is not preserved**. A consumer that reads the top-level pair (the documented "pair is the finding") gets an unverified reduction under a report that claims nothing. Severity MEDIUM. The trigger is any `OSError` on the second replace (AV lock, disk full, permission change, directory) — no attacker required.

**Smallest corrective action:** make the pair commit atomic with respect to failure. Stage both files in the run archive (already done), then install them with a rollback: if the second `os.replace` raises, restore both top-level files from `runs/<run_id>/` (or from the bytes read before the swap) before publishing the `UNKNOWN` report. Equivalently, publish through a single directory swap.

### REFUTED-2 — there is no barrier between process start and job assignment

`tools/delta_minimize.py:410-418` calls `subprocess.Popen(...)` and only then `guard.attach(proc)`; `attach` (`:268-286`) creates the job and calls `AssignProcessToJobObject` (`:311-318`). No `CREATE_SUSPENDED`, no `PROC_THREAD_ATTRIBUTE_JOB_LIST` / `EXTENDED_STARTUPINFO_PRESENT`. Windows assigns only the process it is given: descendants created **before** that call are not in the job and are not killed by `TerminateJobObject` or by `KILL_ON_JOB_CLOSE`. The guarantee at `AGENTS.md:246-248` ("descendants die by handle even after the root is gone") is therefore ordering-dependent, not structural.

Measured:

```
RACE 6/6  rc=1 elapsed=1.09-1.12s guard=job-object reason=first-trial:timeout marker=False
WINDOW    rc=1 elapsed=2.62s    guard=job-object reason=first-trial:timeout marker=True
```

The natural window with a Python child is 0/6 — the cold job binding costs **4.0 ms** (command 8) and Python interpreter start-up is longer, so the child cannot spawn a grandchild in time. A copy that delays only `attach` by 0.5 s (nothing else changed) leaks a detached descendant that writes its marker after the trial returned. The hole is real and the shipped 28-case module has no arm that tests assignment ordering; every descendant in `tests/test_delta_minimize.py:46-63` is spawned by an already-running Python root, so the regression cannot see it. Severity LOW (4 ms cold / sub-ms warm; needs a fast native child or a badly loaded box), but the claim is unconditional and unmeasured.

**Smallest corrective action:** create the job before spawn, start the child suspended (`creationflags=subprocess.CREATE_SUSPENDED`), assign it, then resume its primary thread; or spawn with `PROC_THREAD_ATTRIBUTE_JOB_LIST` and `EXTENDED_STARTUPINFO_PRESENT`. Either makes assignment true before user code runs.

### CAVEAT-1 — degraded guard can produce `MINIMIZED` with surviving descendants

`terminate()` (`tools/delta_minimize.py:348-359`) treats `taskkill` rc `128` ("no such process") as success, so a dead root's surviving descendants are never detected, and nothing gates `MINIMIZED` on `guard_mode == "job-object"`. Measured with the same one-line `_win_job()` → `None` degradation the shipped test uses (`tests/test_delta_minimize.py:527-563`):

```
SHIPPED  rc=0 verdict=MINIMIZED guard=job-object survivors=0
DEGRADED rc=0 verdict=MINIMIZED guard=taskkill  survivors=4
```

This is not hidden — `tree_guard` names the mechanism (`AGENTS.md:258-259`), and the shipped mutation test deliberately asserts the escape. But `AGENTS.md:244-248` states the tree bound unconditionally, and on this host class it is false. `none` cannot produce `MINIMIZED`: spawn failure returns `spawn-error` before any verdict (`:414-415`). Severity LOW-MEDIUM, environmental.

**Smallest corrective action:** do not claim the tree bound when `tree_guard != "job-object"`; report the degraded mode as a bound caveat (or refuse `MINIMIZED` on a host where the job was required but unavailable). Keep the disclosure field.

### LATENT-1 — `CreateJobObjectW` keeps the default 32-bit restype

`tools/delta_minimize.py:228` binds `ctypes.WinDLL` with no `restype`/`argtypes`; `:296` calls `CreateJobObjectW`, whose default restype is `c_int`. On Win64 a HANDLE is pointer-width. This host returns 556 (10 bits) for both the default and `wt.HANDLE` declarations (command 1), so no failure was observed, but a handle with bit 31 set would be truncated/sign-extended and the job would be silently unusable (mode `taskkill`). Structure layouts are correct: `JOBOBJECT_BASIC_LIMIT_INFORMATION` is 64 bytes and `JOBOBJECT_EXTENDED_LIMIT_INFORMATION` 144 bytes on x64, with `c_size_t` for `SIZE_T`/`ULONG_PTR`.

**Smallest corrective action:** set `kernel32.CreateJobObjectW.restype = wt.HANDLE` (and declare argtypes for the four calls). One-line class of fix; no behaviour change on this host.

### Residual (code-inspected, low) — the link defence is check-then-use

`_assert_safe_outputs` (`:508-524`) runs once at `run()` entry (`:944-945`) and before the lock (`:948`); `_acquire_output_lock` opens `LOCK_NAME` with `os.open(..., O_CREAT)` (`:534-535`, no `O_NOFOLLOW` on Windows), and `oracle.run` writes `candidate.txt` with `write_text` (`:644`). A link planted after the check is followed. Pre-existing links **are** refused (command 2, both kinds, sentinel intact), which is the claim as written; the window requires a hostile local writer for the whole run. `report.json`/`minimal.txt`/`neighbor.txt` go through `_atomic_write_text` (`:575-590`) and are never written through a link.

## Required mutations

| control | shipped | mutant | required |
|---|---|---|---|
| job object removed (`api = None`) | `MINIMIZED`, `job-object`, 0 survivors | `MINIMIZED`, `taskkill`, **4 survivors** | RED ✅ |
| `attach` delayed 0.5 s (assignment-ordering probe) | 0/6 survivors | **marker written**, `UNKNOWN timeout` | RED ✅ |
| output latch removed (shipped test anchor) | writer 2 refuses | collision | RED per `tests/test_delta_minimize.py:566-582` (not re-run; author ran 28/28) |

## UNKNOWNs (not green)

- POSIX process-group branch (`:281-286`, `:340-347`) — unmeasured on this Windows host.
- `TerminateJobObject` pathological hang — not exercised; measured shapes return within the declared ceiling.
- Cancellation (Ctrl+C) — no handler; not exercised.
- Link planted concurrently with a run — code-inspected only.
- Effective payload injection at the lane boundary — orchestrator-held; this lane verified the captured file exists and hashes, not the injection.
- The author's 28-case module and 9-arm selftest were **not** re-run (author just ran them; no need to repeat a green). The shipped suite's 28 arms are code-read, and three of its observables are independently reproduced here.

## Worklist closure

### C-01
Mission, lane, role, route and target read from the dispatch artifacts; route equals this session's runtime identity (`opencode-go-3/deepseek-v4.1-flash`); stop condition honoured (targets read-only, verdict written before the author receipt).

### C-02
The task was read from its own artifacts: TODO r0, dispatch snapshot, the r3 review manifest, the baseline manifest and the r2 receipt. The author receipt and narrative were withheld until this verdict was written.

### C-03
Readiness basis: 12/12 declared paths exist; 5/5 target hashes MATCH; skill, TODO-r0 and snapshot digests MATCH; fleet gate AMBER with a granted light lease; no competing lane.

### C-04
Every read path was existence-checked before reading; `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` and the two manifests exist at the declared paths; the replay checker exists at `I:\!manager\tools\worklist-replay.py` (the VOD tree has no copy — recorded as friction).

### C-05
Skill `subagent-worklist` v1.1.3 sha256 `c22ba76f…79a4cd` measured at the declared path; TODO r0 `0e4d5598…4753c`; `todo.r0.md` byte-identical; dispatch snapshot `03c74d7a…41807`; an effective-payload capture file exists (`894e5d6b…0601`). Injection at the harness boundary remains orchestrator-held.

### C-06
This receipt is written at the exact declared path `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md` and nowhere else.

### C-07
No target file was modified; the five target hashes were re-derived after the probes and are unchanged; all scratch is under `G:\Temp\opencode\vodrip-r3-review-r1`; no branch, index, commit or push.

### C-08
Acceptance executed: per-claim verdicts with `path:line`, seven commands with rc and observed output, two mutations, and a measured counterexample for the pair claim.

### C-09
Falsifier attempted: the tree-guard removal, the assignment-ordering widening and the mid-publish failure all turned their controls RED; the natural race did **not** trigger (recorded, not hidden).

### C-10
Conditional control exercised: positive (lock refusal, link refusal, drain bound, `MINIMIZED`/0 survivors) and negative (degraded guard/4 survivors, publish failure/pair destroyed, widened assignment/1 survivor).

### C-11
Lane state: `returned`. Integration and closure are the orchestrator's; this receipt claims no more.

### C-12
Change log appended for every worklist edit (28 `status` rows, monotonic r1..r28, exact before/after records, no timestamps).

### C-13
No `attempted`/`in-progress`/`partial`/blank status; every required id is `done` with this receipt; no blocked row.

### C-14
Closure checked from immutable r0 against this final TODO with `worklist-replay.py --require-receipt-digests`: required set 28/28 settled, every change replayed, every done receipt bound to this file's exact bytes.

### C-15
Hand-back receipt is this file, ending in `## SELF-AUDIT` with the exact `7. gate-doubt:` field.

### R-01
Lens declared: independent second-stage evidence-only review of the r3 corrective claims, blind to the author's account until the verdict was fixed.

### R-02
Reviewer is not the author: read-only target access, zero target writes, five hashes unchanged; the author lane id is different and its receipt was withheld.

### R-03
Independent ordering respected: frozen inputs → source/test read → targeted controls → verdict → (only then) worklist closure. No author receipt, author narrative, corrective-lane directory or prior refuter was opened.

### R-04
No self-approval: nothing in the target was edited in this lane, so no lane edit is part of what is approved.

### R-05
Independent control executed in separate processes against exactly `content_manifest_sha256=b15f64fe…156420`: seven probes, two isolated copies, one external lock holder. Targets stayed read-only.

### R-06
Correlated-error risk: same CPython/`subprocess` path and the same host as the author; several probes are timing measurements. The degraded-guard and widened-window mutants are real code changes whose RED is asserted on the observable (surviving marker), not on elapsed time alone. Model diversity is absent (one model family); the mechanical controls carry the evidence.

### R-07
Verdict line present at the top with `file:line` findings and named UNKNOWNs.

### T-01
Frozen changed files hashed and compared to both manifests; r2 receipt read as the only prior verdict; the r3 author receipt withheld until this verdict was complete.

### T-02
Tree guard audited: API signatures/structure sizes, assignment timing, fallback semantics, bounded cleanup, handle width. Two concrete results (assignment ordering; degraded-guard `MINIMIZED`) and one latent declaration defect.

### T-03
Output lock, link refusal, report claims and pair preservation audited and measured: lock/link defences hold; report claims clear correctly; pair preservation fails on a mid-publish error.

### T-04
Focused CLI and mutation controls run within bounds: drain 1.14 s, race 6/6, widened copy 1/1 escape, degraded 4 survivors, pair overwrite, lock/hardlink/symlink refusals. Total wall clock well under the 75 s focused ceiling per probe and inside the light lease.

### T-05
Every r2 defect and each material r3 claim classified with evidence or `UNKNOWN`; no target edit; three corrective actions named (pair commit rollback, suspended spawn/attribute-list job, `restype`).

### T-06
This receipt is the hash-bound evidence. Worklist rows cite `receipt-r1.md#<id>@sha256:<digest>`; strict replay run with `--require-receipt-digests`.

## SELF-AUDIT

1. **Protocols missing.** Three, named: (a) POSIX process-group behaviour is unmeasured on this host; (b) `TerminateJobObject` pathological hang and Ctrl+C cancellation are unexercised; (c) effective-payload injection is orchestrator-held, so C-05 binds artifacts, not injection.
2. **Extra verification.** Beyond the brief: the cold cost of the lazy job binding (4.0 ms) to bound the assignment race; a widened-window copy to prove the missing barrier rather than assert it; a 60 s stdout holder instead of the shipped 3 s; a real mid-publish `OSError` on an existing verified pair; an external lock holder instead of a second tool invocation.
3. **New checkboxes (named, mechanical).**
   - `assignment-barrier:` a descendant spawned as the child's first action must not survive a timed-out trial; fail if its marker appears.
   - `pair-commit:` a failure on the second top-level pair write must leave both prior files byte-identical.
   - `bound-requires-guard:` a report must not claim the tree bound when `tree_guard != "job-object"`.
4. **Review by another subagent.** None in this lane — this is the review seat. The two findings most worth attacking: whether a 4 ms window is a real defect or only a theoretical one (REFUTED-2 severity), and whether a mid-publish filesystem error is in the supported contract (REFUTED-1 severity).
5. **Confidence.** High on R-1/R-3 and the two refutations (each has a command, rc and observable). Medium on REFUTED-2 severity (natural 0/6). Low on anything outside Windows.
6. **Not verified.** POSIX, cancellation, termination-hang, the author's 28-case module (not re-run), no live VOD capture.
7. gate-doubt:
   - verde-de-verdade: the r3 fixes are green because the job object really kills the detached descendant (0/6, marker absent) and the advisory lock really refuses the second writer (rc=1, no report) — both measured on the exact frozen bytes, not inferred from the author's run.
   - falta-no-gate: no shipped arm asserts that a descendant cannot be created before job assignment, none asserts that a partial pair write is rolled back, and none asserts that `MINIMIZED` is withheld when the guard degraded; the 28/28 stays green with all three holes present.
   - gate-melhor: add `assignment-barrier`, `pair-commit` and `bound-requires-guard` to `tests/test_delta_minimize.py`; the first two are RED on today's bytes, which is exactly what a gate is for.
