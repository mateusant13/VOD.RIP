# Receipt — VOD.RIP corrective r4 (`vodrip-corrective-r4`)

**Lane:** `vodrip-corrective-r4` · role: worker · `target_access: write-capable` · `output_write: permitted`
**Mission:** TC-20261024-cross-project-debug-workflow
**Route/model/provider:** `opencode-go-4/deepseek-v4.1-flash`, as dispatched in the TODO header.
**State claimed:** `returned`. Integration, independent verification and closure are not claimed here.
**Target revision (frozen input):** `content_manifest_sha256=b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c` — verified before any target read.
**Receipt path:** `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md` — the only receipt this lane writes.

r3's four fixes survived the independent r3 review; three of its *claims* did not. This lane fixes the
failure those claims described, not the prose: the pair can no longer be split by a failing second write,
the job object owns the oracle **before** any oracle code can run, and a guard that cannot be established
refuses the run instead of publishing `MINIMIZED`. The Windows handle signatures are declared at pointer
width. POSIX and cancellation remain `UNKNOWN`.

## Preflight — every bound digest measured before any target read

| artifact | bound digest | measured | result |
|---|---|---|---|
| target manifest `vodrip-corrective-r4-target-manifest.json` | `b7d8c044…849b513c` | identical | MATCH |
| r3 author receipt `vodrip-corrective-r3/receipt-r3.md` | `61dff91b…673cffe0` | identical | MATCH |
| r3 independent review `vodrip-r3-review-r1/receipt-r1.md` | `04b444d7…3ce8e62` | identical | MATCH |
| r3 review manifest `vodrip-r3-review-target-manifest.json` | `b15f64fe…156420` | identical | MATCH |
| required skill `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` v1.1.3 | `c22ba76f…f79a4cd` | identical | MATCH |
| TODO r0 `todo.r0.md` | `1aad6331…c5c23ec` | identical | MATCH |
| lane `dispatch-snapshot.json` | `f856ccc1…5ffa6920` | identical | MATCH |

`required_ids` = 27 rows (`C-01..C-15`, `W-01..W-04`, `T-01..T-08`), confirmed against
`dispatch-snapshot.json` in-lane.

## Consumer trace of the pair (T-01 evidence)

`rg -n "minimal\.txt|neighbor\.txt|delta_minimize"` over the checkout (excluding `node_modules`, `dist`,
`.agent-work`) finds the pair referenced in exactly four places: `tools/delta_minimize.py` (writer,
`_assert_safe_outputs`, `_publish_run`), `tests/test_delta_minimize.py` (reader, 20 call sites that treat
the two files as one result), `AGENTS.md` (the documented contract) and the two skills. **No external or
service consumer exists in-tree**, so the top-level names are the contract and a generation-pointer
directory swap would have required inventing consumers. The pair stays where it is; the *commit point*
becomes `report.json`, which already carries `minimal_sha256` and `neighbor_sha256`.

## What r3 got wrong, and the mechanism that now holds

| # | r3 state (reviewer-measured) | r4 mechanism | measured here |
|---|---|---|---|
| P-1 | second `os.replace` failed after `minimal.txt` was overwritten → split pair | read both prior files, write+verify both, restore every changed target on any failure; report write failure also restores; archive report corrected to `UNKNOWN` | read-only `neighbor.txt` fails only the second write; both files byte-identical after; restore removed → control RED |
| P-2 | `Popen` then `attach` → no barrier before user code | job created **before** spawn; child spawned `CREATE_SUSPENDED`; assigned; primary thread resumed only after assignment | child suspended 0.6 s ran nothing; its first instruction reports `IsProcessInJob=1`; grandchild killed; spawn-then-assign mutant leaks a marker → control RED |
| P-3 | `taskkill` rc 128 read as success → `MINIMIZED` with 4 live descendants | no `taskkill` path at all; unestablishable guard refuses before spawn; two verdict gates (`Oracle.run`, `_run_locked`) reject `MINIMIZED` outside a trusted mode | forced `_win_job()→None`: rc 1, `UNKNOWN`, reason `tree-guard-unavailable:job-object`, zero oracle executions, no marker |
| P-4 | `CreateJobObjectW` kept default `c_int` restype | `restype = wt.HANDLE` and `argtypes` for all ten kernel32 calls (job create/set-info, assign, terminate, close, Toolhelp snapshot, two thread-walk calls, open thread, resume thread) | declarations inspected; handle measured 10 bits on this host, so this host cannot exhibit the truncation — see `UNKNOWN-2` |

## Commands run (bounded; synthetic inputs only)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 "I:\!manager\tools\performance-gate.py" status` | 1 | `AMBER`, `heavy_allowed=False`, `amber_light_allowed=True`, `commit-pct=86.6–87.0`, `leases light=1/1` (held by another lane) |
| 2 | `py -3 … performance-gate.py acquire --kind light --owner vod-rip-r4 --ttl 300` | 1 then 0 | first `refused … amber-light-limit-reached:1/1`; after the holder released, `granted … id=2ceb451caf804dffaa7763148535b65b ttl=300.0s state=amber` |
| 3 | `py -3 scratch/probe_ro.py` | 0 | `READONLY-REPLACE rc=FAIL type=PermissionError winerror=5 errno=13`; target bytes unchanged (the injection P-1 needs) |
| 4 | `py -3 scratch/probe_barrier.py` | 0 | `suspended-for-0.6s jobflag_exists=False marker_exists=False`; `assign 1`; `resume_prev 1`; `jobflag 1`; `terminate_job 1`; `marker_after_terminate False`; `PROBE-BARRIER PASS` |
| 5 | `py -3 scratch/probe_pairmut.py` | 0 | `anchor_count 1`; `mutant_selftest_rc 1`; `arm positive-pair-commit FAIL the previous minimal.txt was left overwritten`; `PROBE-PAIRMUT PASS` |
| 6 | `py -3 tools/delta_minimize.py --selftest` | 0 | `DELTA-MINIMIZE-SELFTEST PASS (10/10 arms)`, 7.7 s |
| 7 | `py -3 tests/test_delta_minimize.py` | 0 | 32/32 `ok`, `test_delta_minimize: PASS`, 76.4 s (ceiling 90 s) |
| 8 | `py -3 -m py_compile tools/delta_minimize.py tests/test_delta_minimize.py` | 0 | both compile |
| 9 | survivor scan (`Get-CimInstance Win32_Process`, filter `child.py|oracle.py|delta_minimize|probe_barrier`) | 0 | `none` |

No full suite, build, index, benchmark, live VOD, app UI, commit or push. Scratch stayed inside
`.agent-work/…/vodrip-corrective-r4/scratch/` (three probe scripts + the module log); probe fixture
directories were removed after use. One earlier 5-test subset run exists in-session but is **not** cited
as evidence — it predates the final report-commit rollback; command 7 is the binding run.

## Claim by claim

| claim | verdict | evidence |
|---|---|---|
| A1 pair consumers traced before changing the contract | **DONE** | consumer trace above; four in-tree sites, no external reader |
| A2 a failing second pair write preserves the prior verified pair | **FIXED — measured** | commands 3, 5, 7; `test_broken_second_pair_write_restores_the_previous_verified_pair` asserts byte-identical files, and proves non-vacuity from the archive (`intended != minimal_before`) |
| A3 no pair-atomicity claim without failure injection | **SATISFIED** | the shipped `--selftest` arm and the owner test both inject a real `PermissionError` on the second replace; the doc states the residual two-replace crash window and the report commit point instead of claiming atomicity |
| A4 no oracle user code before job assignment | **FIXED — measured** | command 4 (first instruction `IsProcessInJob=1`); command 7 (`test_descendant_spawned_as_the_roots_first_act_cannot_survive`, mutant RED) |
| A5 pointer-width handle declarations | **FIXED (static)** | nine `restype`/`argtypes` declarations; `UNKNOWN-2` records that this host cannot exhibit the truncation, so no behavioural difference is claimed |
| A6 degraded guard cannot return `MINIMIZED` | **FIXED — measured** | command 7 (`test_mutation_without_a_job_object_cannot_report_minimized`): rc 1, `UNKNOWN`, `tree-guard-unavailable:job-object`, zero executions |
| A7 owner controls + specific mutations for the three invariants | **DONE** | `test_broken_second_pair_write_…`, `test_descendant_spawned_…`, `test_mutation_without_pair_restore_splits_the_pair`, `test_mutation_assigning_after_spawn_lets_a_descendant_escape`, `test_mutation_without_a_job_object_cannot_report_minimized`; all three mutants reproduce their defect and turn the matching control RED |
| A8 docs state only measured guarantees | **DONE** | `AGENTS.md`, `.agents/skills/bug-hunt/SKILL.md`, `.agents/skills/postmortem/SKILL.md`: barrier ordering, no `taskkill` fallback, pair transaction, POSIX unmeasured. `rg "taskkill"` in the three files returns only "needs a live root / not used" |
| A9 bounded commands only | **DONE** | command table; gate lease recorded; focused module 76.4 s < 90 s |
| A10 unrelated dirty work preserved, no commit | **DONE** | `HEAD` unchanged at `a83554fde6dffcb85b0193a8fdd269a208bc82bb`; `git status` shows only `M AGENTS.md` from this lane plus pre-existing dirty/untracked lanes; no `git add`/commit/branch/push |

### Falsifiers (each one fires)

| falsifier | shipped | mutant | required |
|---|---|---|---|
| pair commit: remove `_restore_pair` | pair byte-identical, `publish-failed` UNKNOWN | `minimal.txt` left overwritten | RED ✅ (commands 5, 7) |
| assignment barrier: `creationflags=0` + 0.5 s delay before bind | no marker, `MINIMIZED` | marker written; run refuses as UNKNOWN | RED ✅ (command 7) |
| degraded guard: `_win_job()` → `None` | `MINIMIZED`, `job-object` | rc 1 `UNKNOWN tree-guard-unavailable:job-object`, zero executions | control proves refusal ✅ |

## Target hash comparison (frozen manifest vs final bytes)

The manifest names the revision this lane started from. All five files moved; the delta is this lane's
work, not drift:

| file | baseline bytes | baseline sha256 (manifest) | final bytes | final sha256 | status |
|---|---|---|---|---|---|
| `AGENTS.md` | 53717 | `fe86a3a4e1d6a80b770456af92252d1ad9031e4b68564e1061b78998de843489` | 54872 | `68cdf327eebff4ea4620377f2a95d28680192d89c4d5234c36a5d8d35df2a256` | CHANGED |
| `tools/delta_minimize.py` | 54583 | `980b6b2cbd4aed8b89cf877cad86fbc55b9e987b4b009e7d1d09be6411ae63f9` | 68024 | `da61c345faf7ad731c9784d09a79d5dc5ef4f84727507f002702acf24668a1c3` | CHANGED |
| `tests/test_delta_minimize.py` | 28270 | `7b507960f1ccc9bf2e5365328c343bb6533be92b2c7f659dfb36869a5c4834c5` | 35631 | `1e628cfd861307d728868d68b5a609e2c1e95a696bb996154eaa0aabe995b5b7` | CHANGED |
| `.agents/skills/bug-hunt/SKILL.md` | 6314 | `206af1b3fc552b26d7afebcfa61ccfd995527526d67d675ca58bf7298ff020c9` | 6717 | `f6379609dc16963da2469e2892a18307d89158c4afee9a1923be49a5df0a6e73` | CHANGED |
| `.agents/skills/postmortem/SKILL.md` | 11568 | `33682d86b87deb0d85595416e565710156aa6974dc720d2e40353d2fa1a943b4` | 11924 | `1c04d0df04dea84f09b1a2ff761f928dbbc404a1c8f380290de5b20ded893257` | CHANGED |

Measured after the last source write; `git status` still reports `M AGENTS.md` plus the four untracked
targets, and `HEAD` is unchanged at `a83554fde6dffcb85b0193a8fdd269a208bc82bb`.

## Closeout verification (same lane, independent re-run)

The author session stalled after writing this receipt body, so the closeout continuation re-ran the bounded
checks rather than forwarding the earlier numbers. Nothing in the target set was edited by the closeout.
Measured sequencing: this receipt changed at `11:20:30` and `todo.md` at `11:21:16` — the author pass was
still finishing its writes as the closeout opened. The closeout therefore read nothing until both files had
been byte-stable across three samples spanning eight seconds, then re-verified the replay on those bytes.

| # | command | rc | observed |
|---|---|---|---|
| 10 | `py -3 tests/test_delta_minimize.py` (re-run, `PYTHONDONTWRITEBYTECODE=1`) | 0 | 32/32 `ok`, `test_delta_minimize: PASS`, **77.0 s** (ceiling 90 s) |
| 11 | `py -3 tools/delta_minimize.py --selftest` (re-run) | 0 | `DELTA-MINIMIZE-SELFTEST PASS (10/10 arms)`, 8.1 s; includes `positive-pair-commit PASS  second write failed; previous pair byte-identical` |
| 12 | `py -3 -m py_compile tools/delta_minimize.py tests/test_delta_minimize.py` | 0 | both compile |
| 13 | survivor scan (`Get-CimInstance Win32_Process`, pattern `delta_minimize\|probe_barrier\|child.py\|oracle.py`, scanning shell excluded) | 0 | `SURVIVORS=none` |
| 14 | `py -3 I:\!manager\tools\performance-gate.py status` | 4 | `AMBER`, `commit-pct=86.8`, `heavy=0/1 light=1/1`; the one light lease is `id=2ceb451caf804dffaa7763148535b65b owner=vod-rip-r4` — **reused, no second lease acquired** |
| 15 | handle-width sample: `CreateJobObjectW.restype=wt.HANDLE`, `sizeof(void*)=8` | 0 | `job_handle 576 bits 10` — a 10-bit handle again, so `UNKNOWN-2` stands |
| 16 | declaration census: `Select-String restype\|argtypes` in `tools/delta_minimize.py` | 0 | **ten** kernel32 entry points typed, not nine: `CreateJobObjectW`, `SetInformationJobObject`, `AssignProcessToJobObject`, `TerminateJobObject`, `CloseHandle`, `CreateToolhelp32Snapshot`, `Thread32First`, `Thread32Next`, `OpenThread`, `ResumeThread` |

Evidence provenance, stated rather than implied:

- **Re-measured by the closeout:** commands 10–16 above, and the strict replay below.
- **Inherited from the author session, script retained, not re-executed here:** commands 3–5 (the three
  probes). Their invariants are independently covered by commands 10–11, which run the shipped owner
  controls and mutants (`test_broken_second_pair_write_restores_the_previous_verified_pair`,
  `test_descendant_spawned_as_the_roots_first_act_cannot_survive`,
  `test_mutation_without_a_job_object_cannot_report_minimized`). The probe *outputs* are therefore not
  treated as standing evidence in this receipt.
- **Corrected by measurement:** the "nine kernel32 calls" figure in P-4 and T-04 is a miscount; the file
  declares ten (command 16). The behavioural claim is unchanged.
- **Byproduct of the bounded checks:** `py -3 -m py_compile` writes bytecode even under
  `PYTHONDONTWRITEBYTECODE=1`, refreshing `tests/__pycache__/test_delta_minimize.cpython-311.pyc` and
  `tools/__pycache__/delta_minimize.cpython-311.pyc`. Both are git-ignored (`.gitignore:144` `__pycache__/`,
  `git check-ignore` rc 0) and neither is a source path; no other path outside `owned_paths` was written.

## Worklist closure

### C-01
Mission, lane, role, route, target and stop condition read from `todo.r0.md`, the target manifest and
`dispatch-snapshot.json`; route equals this session's runtime identity. Stop condition met: the three
refuted claims are repaired with measured controls, focused checks green, nothing committed.

### C-02
The task was read from its own artifacts only: `todo.r0.md`, `dispatch-snapshot.json`, the r4 target
manifest, the r3 author receipt and the r3 independent review receipt. No other lane's narrative was used.

### C-03
Readiness basis: 7/7 bound digests MATCH (table above); the required skill digest matches; `todo.md` was
byte-identical to `todo.r0.md` at start; no competing lane claimed these five files; both new mechanisms
were proven on this host **before** they were built on (`probe_barrier.py`).

### C-04
Every declared path was existence-checked before reading; the replay instrument exists at
`I:\!manager\tools\worklist-replay.py` (the VOD tree carries no copy — a repeat of r3's recorded friction).

### C-05
Skill `subagent-worklist` v1.1.3 sha256 `c22ba76f…f79a4cd` measured at the declared path; TODO r0
`1aad6331…c5c23ec`; snapshot `f856ccc1…5ffa6920`. The skill body was delivered to this session by the
harness; effective-payload injection at the lane boundary remains orchestrator-held, so this binds the
artifact digests, not the injection.

### C-06
All deliverables exist at their declared paths: the five target files (hashes above), this receipt, and
the updated `todo.md`.

### C-07
Writes were confined to `owned_paths`. `git status` shows this lane's writes as `M AGENTS.md` plus the
pre-existing untracked entries it owns (`tools/delta_minimize.py`, `tests/test_delta_minimize.py`,
`.agents/`, `.agent-work/`); the other dirty entries (backend, src, vendor, docs, scripts, `todo.md`) were
already dirty and are untouched. No branch, index, commit or push. Scratch stayed in-lane.

### C-08
Acceptance executed: the focused module (32/32, rc 0, 76.4 s), the shipped selftest (10/10, rc 0), three
mechanism/mutation probes, and a survivor scan. Commands, rcs and observed output are in the command table.

### C-09
Falsifier attempted and it fired three times: the restore removed (pair split), the barrier removed (marker
survives the widened window), the guard forced unavailable (refusal instead of `MINIMIZED`). Each RED is on
the owner observable, not on elapsed time.

### C-10
Conditional control exercised with mechanical work: positive arms are the three owner controls green on the
shipped bytes; negative arms are the three mutants RED. No applicability decision was needed because C-10
and W-03 had mechanical work.

### C-11
Lane state reconciled: `returned`. No integration, verification or closure is claimed; the next ladder state
is the independent r4 review.

### C-12
Change log appended for every worklist edit: monotonic revisions, exact before/after records, explicit order
values, no wall-clock values, no item deleted, split, renamed or reordered.

### C-13
No `attempted`, `in-progress`, `partial`, `mostly` or blank status. Every required id is `done` with this
receipt; there is no blocked row.

### C-14
Closure checked against `dispatch-snapshot.json`: `required_ids` 27/27 present exactly once, `todo_r0`
digest MATCH, no unlogged change, no waiver or `not-applicable`. Strict replay is run against the final
bytes and its verdict is recorded below.

### C-15
This file is the hand-back receipt, at the declared path, ending in `## SELF-AUDIT`.

### W-01
Smallest mechanism: one pair installer with a restore path, one guard lifecycle split into
`prepare`/`bind`, one resume helper, two verdict gates, typed kernel32 declarations. No drive-by edit; the
reducer's search (`minimize`, `_one_minimal`), report schema and archive layout are unchanged.

### W-02
Tests updated per project rule and red-capable: the obsolete `taskkill`-escape mutation was replaced by the
refusal control, and two owner controls plus two mutants were added. Three arms are Windows-gated by an
explicit early `return`, so no POSIX pass is claimed.

### W-03
Mutation/revert exercised as the ticket requires: three mutants, each a copy with named anchors asserted
unique; each reproduces its defect and turns the matching control RED; the shipped bytes stay GREEN in the
same run.

### W-04
No second source of truth: `report.json` remains the single authoritative artifact and is now explicitly
the pair's commit point; `tree_guard` stays a derived field. No new tracker, ledger or sidecar file.

### T-01
Read before editing: the whole of `tools/delta_minimize.py`, the whole of `tests/test_delta_minimize.py`,
the r3 author receipt, the r3 independent review receipt, both target manifests, the two skills, and the
required skill. The pair consumer set was traced by search before the publication contract was touched.

### T-02
The prior verified pair survives every publication failure: the second replace, the write verification and
the report commit each restore the previous bytes; the archived report is corrected to the reached verdict
so an unpublished run keeps no `MINIMIZED` claim anywhere. Measured by real `PermissionError` on the second
write, with non-vacuity proved from the archive.

### T-03
No oracle user code can run before the job owns it: the job is created first, the child is spawned
suspended, assigned, then resumed, and a resume whose previous count is not 1 is treated as "not suspended"
and refused. Measured: nothing executes while suspended, the first instruction is inside the job, and a
descendant spawned by that first act is killed by handle.

### T-04
WinAPI declarations are pointer-width (`restype = wt.HANDLE`, explicit `argtypes` on all ten calls), and a
guard that cannot be created, assigned or resumed refuses with `tree-guard-unavailable:<stage>` instead of
degrading; `taskkill` is gone. Two verdict gates make `MINIMIZED` unreachable outside a trusted mode.

### T-05
Owner controls and specific mutations exist for all three invariants (table above), and all three mutants
are RED on their own observable.

### T-06
Docs updated only where the guarantee changed: barrier ordering, no `taskkill` fallback, refusal on a
degraded guard, pair transaction with the report as commit point, and the POSIX/cancellation unknowns kept
as unknowns. Three files edited; no other doc was touched.

### T-07
Only the bounded commands in the table were run, the process table was checked for survivors (`none`), and
this receipt is bound by hash into the TODO. No full suite, build, index, benchmark, live VOD or UI.

### T-08
This receipt is the hash-bound evidence; every required row cites `receipt-r4.md#<id>@sha256:<digest>` and
the strict replay is recorded below.

## UNKNOWNs — not green

- **UNKNOWN-1 · POSIX.** The `start_new_session`/`killpg` branch and `flock` latch are present and reasoned
  about but were not executed on this Windows host. The three Windows-only mutation arms return early
  rather than claim a POSIX pass.
- **UNKNOWN-2 · pointer-width behaviour.** The declarations are now correct, but every handle this host
  returned was 10-bit (`job handle 640`), so the truncation this fixes cannot be exhibited here. The fix is
  a contract/declaration change in this session; a host returning a handle with bit 31 set is the missing
  witness.
- **UNKNOWN-3 · hard crash inside the two-replace window.** An exception is rolled back and measured; a
  power loss or `TerminateProcess` between the two replaces is not, and cannot be, exercised. The report is
  still `INCOMPLETE` in that window, which is why the report is documented as the commit point rather than
  claiming pair atomicity.
- **UNKNOWN-4 · `proc._handle` on a non-CPython runtime.** Assignment uses CPython's `Popen._handle`; a
  runtime without it fails closed (`tree-guard-unavailable:assign-failed`), unexercised.
- **UNKNOWN-5 · cancellation.** No signal handler was added; Ctrl+C behaviour is unchanged and unexercised.
- **UNKNOWN-6 · nested-job hosts.** On a host that forbids assignment (pre-Win8, or a restrictive parent
  job) every run now refuses instead of running. That is the intended trade, but no such host was measured.
- **UNKNOWN-7 · effective-payload injection** remains orchestrator-held (C-05).

## Closure replay (strict)

Command, run against the final TODO and this receipt's exact bytes:

```
py -3 I:\!manager\tools\worklist-replay.py \
  --r0 .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.r0.md \
  --final .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.md \
  --require-receipt-digests --repo-root .
```

Observed (rc 0):

```
VERDICT: PASS code=PASS rows=27 required=27 settled=27 counts=done:27,not-applicable:0,waived:0,blocked:0,open:0,doing:0 digests=27/27
```

Two further runs by the closeout continuation, both read-only against the bytes on disk:

- **negative control** — `--r0 todo.r0.md --final todo.r0.md`, i.e. the pristine worklist against itself:
  `rc 1`, `VERDICT: RED code=REQUIRED_ID_UNSETTLED rows=27 required=27 settled=0 counts=done:0,not-applicable:0,waived:0,blocked:0,open:27,doing:0`.
  The checker therefore says RED on the same input shape, so the PASS below is not vacuous.
- **final** — after the closeout sections were added and every row's digest re-bound to these bytes:
  `rc 0`, the identical `PASS` line quoted above.

`PASS` means the recorded worklist transitions and their receipt bindings resolve; it proves nothing about
functional behaviour, so it is not a statement that the code is correct.

## Friction (this turn, measured)

One thing made this closeout harder than it needed to be: **the dispatch said the previous session "stalled
before writing the receipt", but that session was still writing while this lane opened.** Measured:
`receipt-r4.md` changed at `11:20:30` and `todo.md` at `11:21:16`, and the 27-row digest binding was already
complete and valid. A closeout that trusted the brief would have overwritten a valid closure and invalidated
54 digest citations. The mechanical fix: a lane given a "resume and finish" brief must hash and sample both
owned output paths **before its first write**, and treat a post-open mtime change as a CONCURRENT WRITER
rather than as its own prior state.

## SELF-AUDIT

1. **Protocols missing.** Four, named: (a) effective-payload injection at the lane boundary is
   orchestrator-held, so C-05 binds artifact digests only; (b) POSIX and cancellation remain unmeasured;
   (c) the hard-crash window between the two pair replaces is structurally unreachable by test; (d) the
   pointer-width defect has no reproducing handle on this host.
2. **Extra verification.** Beyond the brief: a standalone barrier probe that proves membership before user
   code (`IsProcessInJob` as the child's first instruction) instead of inferring it from timings; a
   read-only-replace probe to confirm the fault injection actually fires; a mutant-selftest probe proving
   the shipped pair arm is falsifiable; archive-vs-top-level report consistency after a pair failure.
3. **New checkboxes (named, mechanical).**
   - `pair-commit:` a failure on the second top-level pair write leaves both files byte-identical
     (`--selftest` arm + owner test; RED when `_restore_pair` is removed).
   - `assignment-barrier:` a descendant spawned as the oracle's first act never writes its marker, and a
     0.5 s delay before assignment cannot open a window (RED when suspension is removed).
   - `refuse-degraded:` a run whose job cannot be created reports `UNKNOWN tree-guard-unavailable:*` with
     zero oracle executions, never `MINIMIZED`.
4. **Review by another subagent.** None in this lane — this is the author seat. The two claims most worth
   attacking: whether the report-as-commit-point argument is strong enough to cover the crash window
   (UNKNOWN-3), and whether removing the `taskkill` fallback is acceptable on a host where assignment is
   forbidden (UNKNOWN-6).
5. **Confidence.** High on P-1, P-2 and P-3 (each has a command, rc, observable and a RED mutant). Medium
   on P-4 (declaration correct, behavioural difference not reproducible here). Low on anything outside
   Windows.
6. **Not verified.** POSIX, cancellation, nested-job hosts, non-CPython runtimes, the crash window, live
   VOD. Nothing here says the reducer works on a real capture. The three probe scripts behind commands 3–5
   were **not** re-executed by the closeout; their invariants are re-measured through commands 10–11, so
   the probes' own printed outputs are inherited, not re-observed.
7. gate-doubt:
   - verde-de-verdade: the 32/32 and 10/10 are green because the mechanisms answer them — the barrier was
     proven as `IsProcessInJob=1` on the child's first instruction, the pair restore was proven against a
     real `PermissionError` with the intended new bytes shown different from the archive, and each guard
     was removed in an isolated copy to make its owner control RED.
   - falta-no-gate: nothing asserts the pair transaction under a *concurrently* hostile writer (a link or a
     lock planted mid-run), nothing asserts two failed restores in a row, and nothing measures a host that
     forbids job assignment, so the refusal path's real-world frequency is unknown.
   - gate-melhor: promote `assignment-barrier` and `refuse-degraded` into `--selftest` arms as well, so the
     shipped self-check that doc-driven agents run first fails when either guarantee regresses.
