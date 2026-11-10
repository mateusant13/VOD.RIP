# Receipt — VOD.RIP corrective r3 (`vodrip-corrective-r3`)

**Lane:** `vodrip-corrective-r3` · role: worker · `target_access: write-capable` · `output_write: permitted`
**Mission:** TC-20261024-cross-project-debug-workflow
**Route/model/provider:** `opencode-go-3/deepseek-v4.1-flash`, declared in the TODO header and equal to this session's runtime identity.
**State claimed:** `returned`. Integration, independent verification and closure are not claimed here.
**Target revision:** `content_manifest_sha256=98b9f744a705800d44ebdee340d3de548283b27fa201a89e5d9e50ab0e0e05bf` (the frozen dispatch manifest, verified before any target read).
**Receipt path:** `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md` — the only receipt this lane writes.

Four defects were confirmed on the frozen bytes and fixed in `tools/delta_minimize.py`: a descendant survived after the
direct child exited; a stdout-holding descendant overran `--timeout` by 8.2×; a publish error left result claims on an
`UNKNOWN` report; and two writers on one output directory collided. Each has a regression control, and each control goes
**RED** when its guard is removed in an isolated copy.

## Dispatch-bound verification (run before any target read)

Every value below was measured with `Get-FileHash -Algorithm SHA256` in this session, before a target file was opened for
edit, and matched the value the brief/TODO bound to that artifact.

| artifact | bound digest | measured | result |
|---|---|---|---|
| target manifest `vodrip-corrective-r3-target-manifest.json` | `98b9f744…0e05bf` | identical | MATCH |
| r2 acceptance receipt `vodrip-review-r2/receipt.md` | `42684e16a7386540236dfc186e3471527d32d72e319230ac88b8f28c12133325` | identical | MATCH |
| required skill `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` v1.1.3 | `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd` | identical | MATCH |
| TODO r0 / TODO (`todo.md`, byte-identical at start) | `041f12c058943fcf98a170266568d26572035c3edc9fc1df6528e5570ea8971d`, 7546 B | identical | MATCH |
| `AGENTS.md` | `739f049e…0cf5d5d6` | identical | MATCH |
| `.agents/skills/bug-hunt/SKILL.md` | `fdd21acd…7c5b7b46` | identical | MATCH |
| `.agents/skills/postmortem/SKILL.md` | `97bab0c8…fa5bd842` | identical | MATCH |
| `tools/delta_minimize.py` | `7b459b6c…813920dc` | identical | MATCH |
| `tests/test_delta_minimize.py` | `0dea4b2b…d9bfff33` | identical | MATCH |

`required_ids` = the 26 rows `C-01..C-15, W-01..W-04, T-01..T-07` (`dispatch-snapshot.json: row_count 26`).
The r2 receipt also records the older manifest digest `9adc27d7…` for the pre-corrective revision; the **file** hashes in
both manifests are identical, so the difference is manifest metadata, not target bytes. Recorded, not reconciled here.

## Defects confirmed on the frozen bytes

Driven through the real CLI (`py -3 tools/delta_minimize.py …`) with a synthetic oracle; no internal function was called.
`scratch/probe_repro.py`, artifact `scratch/baseline-prefix.json`.

| defect | shape | measured on frozen bytes |
|---|---|---|
| D-1a descendant survives after a *successful* trial | root exits, descendant closes stdio, writes a marker 3 s later | `rc=0 MINIMIZED` in **0.56 s**, `marker_after=true` — a verdict was published while a process outlived it |
| D-1b timeout overrun | root exits, descendant holds stdout 8 s, `--timeout 1` | **8.24 s** return (8.2× the bound), `UNKNOWN first-trial:output-drain-timeout`, marker already written |
| D-2 inaccurate report after publication failure | `neighbor.txt` blocked by a directory | `UNKNOWN publish-error:PermissionError`, `artifacts={}` **but** `retained=["BAD","PAIR"]`, `removed=[]`, `elements_out=2`, `neighbor_elements=1` |
| D-3 same-output concurrent writers | two CLIs, one `--out-dir`, same input | identical `run_id` for both, **one** archive, top report `UNKNOWN publish-error:PermissionError`, pair present but report not `MINIMIZED` |

Cause of D-1b, read from the source rather than inferred: the drain branch called `_kill_tree(proc)` on a root that had
already exited (`taskkill /T` on a dead pid reaches nothing), then `pipe.close()`, which blocks until the blocked reader
returns — i.e. until the descendant lets go. Cause of D-1a: the healthy path never signalled anything at all, and a
descendant that closed stdio is invisible to the pipe readers.

## What changed (`tools/delta_minimize.py`)

| mechanism | where | why it is the smallest robust form |
|---|---|---|
| `_ProcessTreeGuard` — Windows job object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, assigned right after spawn; POSIX remembered process group | `:247-366` | kills by **handle**, so descendants die whether or not the root is alive. `taskkill /T` needs a live root and is kept only as a fallback. `close()` also kills, so no path leaks a tree |
| the tree is terminated on **every** trial path, including the healthy one | `:469` (bounded paths), `:492` (root-exited) | a descendant that closed stdio cannot be seen by the readers, so "no reader is blocked" is not evidence that nothing survived |
| `_join_readers` / `_close_readers` — join each reader within `READER_JOIN_S`, close a pipe only when its reader has stopped | `:368-390` | removes the unbounded `pipe.close()` that produced the 8.2× overrun. A still-blocked reader leaks one descriptor instead of hanging the trial; closing it would risk a descriptor-reuse race |
| `CLEANUP_MARGIN_S = DRAIN_TIMEOUT_S + KILL_WAIT_S + 2 * READER_JOIN_S` (= 5 s), named | `:96-106` | the docstring's ceiling is now arithmetic, not a promise |
| `tree-kill-incomplete:<reason>` is `UNKNOWN` | `:504` | if the guard reports failure, the trial is not presented as a result |
| `_acquire_output_lock` / `_release_output_lock` — OS advisory lock (`msvcrt.locking` / `flock`) taken before anything is published | `:527-570`, `:948` | one writer per directory, refusal is immediate, and the **kernel** drops the lock if a writer dies, so a crash cannot strand the directory |
| `_clear_result_claims` — `retained`, `removed`, `elements_out`, `neighbor_elements`, `minimal_sha256`, `neighbor_sha256` null and `artifacts={}` on a non-`MINIMIZED` report | `:874-884`, called at every failure path | the report no longer asserts a reduction it never published |
| `tree_guard` report field (`job-object` / `process-group` / `taskkill` / `none` / `unset`) | `:864`, `:1010`, `:1029` | the bound's mechanism is inspectable, so a silent downgrade is visible instead of assumed |

`OutputDirBusy(OSError)` is raised before the `INCOMPLETE` skeleton is written, so a refused writer touches nothing.
`LOCK_NAME` joined the symlink/hardlink refusal list. Everything else in the tool is byte-for-byte the frozen revision.

## Before / after, same probe, same oracle

`scratch/probe_repro.py` again against the fixed bytes; artifact `scratch/baseline-postfix.json`.

| arm | frozen bytes | fixed bytes |
|---|---|---|
| orphan (root exits, descendant closes stdio) | 0.56 s, `MINIMIZED`, **marker written** | 0.59 s, `MINIMIZED`, **marker absent** |
| hold (root exits, descendant holds stdout, `--timeout 1`) | **8.24 s**, marker at return | **1.12 s**, marker absent |
| publish-fail | claims retained on `UNKNOWN` | `retained/removed/elements_out/neighbor_elements = null`, `artifacts={}` |
| concurrent (two writers, one out-dir) | same `run_id`, 1 archive, top report `UNKNOWN` | `rc 0/1`, winner `MINIMIZED`, 1 archive, top report `MINIMIZED` with the winner's `run_id`, pair present |

The refused writer exits `1` with `delta_minimize: UNKNOWN: OutputDirBusy: output-dir-in-use:<out-dir>` and publishes no
report. In the frozen build the same race produced `rc 1/1` in one trial and `rc 1/0` in another — the ordering raced,
but `run_id` equality, a single archive and a top report poisoned by the loser did not.

## Commands run (bounded; synthetic inputs only)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 tools/delta_minimize.py --selftest` (frozen bytes, post-fix) | **0** | `DELTA-MINIMIZE-SELFTEST PASS (9/9 arms)`, 3.5 s |
| 2 | `py -3 tests/test_delta_minimize.py` (final bytes) | **0** | 28/28 `ok`, `test_delta_minimize: PASS`, 61.4 s |
| 3 | `scratch/probe_job.py` | 0 | `PROBE-A PASS` — job kills the descendant, control reproduces |
| 4 | `scratch/probe_lock.py` | 0 | `PROBE-B PASS` — exclusive, non-blocking, crash-releasing |
| 5 | `scratch/probe_repro.py` (frozen) | 0 | the four baseline rows above |
| 6 | `scratch/probe_repro.py` (fixed) | 0 | the four fixed rows above |
| 7 | `scratch/probe_mutants.py` | 0 | both mutants reproduce their defect (table below) |
| 8 | `py -3 "I:\!manager\tools\performance-gate.py" status` | 0 | `AMBER`, `heavy_allowed=False`, `amber_light_allowed=True`, `commit-pct=86.4` |
| 9 | `… performance-gate.py acquire --kind light --owner vod-rip-r3 --ttl 300` | 0 | `granted … ttl=300.0s state=amber`; a later `release` returned `1 not found` — the lease had already expired, so no lease was held after the runs |

No full suite, build, index, benchmark, live VOD, app UI, commit or push was run.

## Final target hashes (exact bytes this receipt describes)

| file | sha256 | bytes |
|---|---|---|
| `tools/delta_minimize.py` | `980b6b2cbd4aed8b89cf877cad86fbc55b9e987b4b009e7d1d09be6411ae63f9` | 54583 |
| `tests/test_delta_minimize.py` | `7b507960f1ccc9bf2e5365328c343bb6533be92b2c7f659dfb36869a5c4834c5` | 28270 |
| `AGENTS.md` | `fe86a3a4e1d6a80b770456af92252d1ad9031e4b68564e1061b78998de843489` | 53717 |
| `.agents/skills/bug-hunt/SKILL.md` | `206af1b3fc552b26d7afebcfa61ccfd995527526d67d675ca58bf7298ff020c9` | 6314 |
| `.agents/skills/postmortem/SKILL.md` | `33682d86b87deb0d85595416e565710156aa6974dc720d2e40353d2fa1a943b4` | 11568 |

`tools/delta_minimize.py` and `tests/test_delta_minimize.py` were hashed before and after the control runs and were
identical, so the 28/28 and 9/9 above describe these exact bytes. `git status --porcelain` shows this lane's writes as
exactly `M AGENTS.md` + `?? tools/delta_minimize.py`, `?? tests/test_delta_minimize.py`,
`?? .agents/skills/bug-hunt/SKILL.md`, `?? .agents/skills/postmortem/SKILL.md`, `?? .agent-work/`. The other 52 dirty
entries (backend, src, vendor, docs, scripts) were already dirty and are untouched. `HEAD` stayed
`a83554fde6dffcb85b0193a8fdd269a208bc82bb`; no `git add`, commit, branch or push.

## Mutations — the falsifier, run in isolated copies

Each mutant is the fixed file with **one** anchor replaced (`_mutant` refuses an ambiguous anchor). The owner control is
the same function the shipped regression uses, so "RED" means the regression itself failed, not a bespoke assertion.

| mutant | anchor replaced | isolated copy measured | owner control |
|---|---|---|---|
| tree guard removed (`api = _win_job()` → `api = None`, so the mode degrades to `taskkill`) | `_create_job` | `tree_guard="taskkill"`, `rc=0 MINIMIZED`, **marker written 3 s later** | `test_descendant_that_closes_stdio_does_not_outlive_the_trial` → **RED** |
| output latch removed (`msvcrt.locking`/`flock` block → `pass`) | `_acquire_output_lock` | `rc 0/1`, same `run_id` both writers, **one** archive, top report `UNKNOWN publish-error:PermissionError` (the loser overwrote the winner) | `test_concurrent_writers_on_one_out_dir_cannot_collide` → **RED** |

Restored bytes: the working tree was never mutated — mutants are written under a temp directory, and the final hashes
above are the frozen-plus-fix bytes that passed 28/28. The two mutation arms are permanent tests, so the RED is
reproducible by `py -3 tests/test_delta_minimize.py` alone.

## Child-process cleanup evidence

After every control (each mutation campaign, each probe) the process table was scanned:

```
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'"
  | Where-Object { $_.CommandLine -match 'child\.py|oracle\.py|delta_minimize|marker-(hold|orphan|tree)' }
=> none: 0 matching python processes        (76 python processes exist on the box, none ours)
```

Temp fixtures created by **this lane's probes** in the system temp root (`G:\Temp`: 2×`probe-job-*`, 2×`probe-lock-*`,
1×`dbg-*`) were removed; a re-scan shows none of them remain, and no `delta-min-selftest-*` directory was created by any
run in this lane. See the deviation in `## Unknowns`.

## Worklist closure

Every required id below is `done` and cites this file. The change log records one `status` row per id.

### C-01
Mission, lane, role, route, target and boundary read from `brief.md`, `todo.r0.md`, the target manifest and
`dispatch-snapshot.json`; the route equals this session's runtime identity. Stop condition (four defects observable and
bounded, focused controls green, no commit) met; rollback is `git checkout`/delete of the five owned files.

### C-02
The task was read from its own artifacts only: `brief.md`, `todo.r0.md`, `vodrip-corrective-r3-target-manifest.json`,
`dispatch-snapshot.json`, and the r2 receipt named as an input. No other lane's narrative was used to derive the fix.

### C-03
Readiness basis: 9/9 bound digests MATCH (table above), the required skill digest MATCH, `todo.md` byte-identical to
`todo.r0.md` at start, no other lane claimed these five files, and both mechanisms the fix depends on were **proven on
this host** before the edit (`PROBE-A`, `PROBE-B`) rather than assumed.

### C-04
Every declared path was existence-checked before reading. All 5 target files, the manifest, the r2 receipt, the skill,
and the scratch directory exist. The card anchor `state/cards/…md#dispatch-vodrip-corrective-r3` was not opened by this
lane (it is outside the read set); the snapshot file in-lane was used instead.

### C-05
Skill `skills/subagent-worklist/SKILL.md` v1.1.3 sha256 `c22ba76f…9f79a4cd` (verified against the dispatch value), TODO
r0 `041f12c0…ea8971d` at 7546 bytes. Effective-payload injection is orchestrator-held; this lane verified artifact
digests, not injection — the same limit r2 recorded as R-7.

### C-06
All five deliverables exist at exactly their declared paths (hash table above), plus this receipt and the updated TODO at
the declared lane paths.

### C-07
Writes were confined to `owned_paths`: the five targets, the TODO, this receipt and the lane `scratch/`. `git status`
confirms no other path changed. No branch/ref mutation, no commit, no new tracker or ledger. Foreign dirty work (52
entries) untouched. One deviation, disclosed: probe fixtures were first created under `G:\Temp` by `tempfile.mkdtemp`
before being removed — see `## Unknowns`.

### C-08
Acceptance executed: `py -3 tests/test_delta_minimize.py` → **rc 0**, 28/28 `ok`, 61.4 s; `py -3
tools/delta_minimize.py --selftest` → **rc 0**, `9/9 arms`, 3.5 s; plus the before/after probe. Commands, rcs and
outputs are in `## Commands run`; the raw logs are `scratch/tests-final.txt`.

### C-09
Falsifier attempted and it fired: two isolated mutants, each removing exactly one guard, and in both cases the **owner
regression** went RED (`## Mutations`). The direct measurement that would have refuted the fix — a stdout-holding
descendant still returning beyond `timeout + margin` — was looked for and did not occur (1.12 s at `--timeout 1`).

### C-10
Positive control: the four repaired shapes behave (0.59 s, 1.12 s, null claims, single writer). Negative control: both
mutants are refused by their owner test. No task-record applicability decision was needed because both conditional items
(C-10, W-03) had mechanical work.

### C-11
Lane state reconciled: `returned`. `todo.md` 26/26 rows `done`; `todo.r0.md` left pristine at `041f12c0…ea8971d`. Next
ladder state requested from the orchestrator is independent verification; this lane claims no integration or closure.

### C-12
Change log appended r1..r26, one `status` row per required id, exact before/after item records, explicit order values,
monotonic revisions and no wall-clock values. No item was deleted, split, renamed or reordered.

### C-13
No `attempted`, `in-progress`, `partial`, `mostly` or blank status is used. Every required id is `done` with a
receipt; there is no blocked row. Nothing is reported as settled that was not measured.

### C-14
Closure checked against `dispatch-snapshot.json`: `required_ids` 26/26 present exactly once, `todo_r0` digest MATCH, no
unlogged change, no waiver or `not-applicable` used. The official replay is run against these final bytes and its verdict
is appended below rather than asserted here.

### C-15
This file is the hand-back receipt, at the declared path, ending in `## SELF-AUDIT`.

### W-01
Smallest change that satisfies acceptance: one guard class, one reader-cleanup helper pair, one lock pair, one
claims-clearing helper, one report field. The diff was read before publishing; no drive-by edit, and the unrelated
pipeline (`minimize`, `Oracle.run` status ordering, `_publish_run` archive semantics) is unchanged.

### W-02
Tests written per project rule and red-capable: four owner controls (descendant survivor, stdout-held bound, truthful
publish-error, single writer), two mutation arms, and a `tree_guard` mechanism assertion. The older
`test_timeout_bounds_the_whole_child_tree` was upgraded with a delayed-marker assertion, because its previous RED came
from an incidental `pipe.close()` stall rather than from the guarantee under test — the exact gate-doubt r2 logged.

### W-03
Mutation/revert exercised as the ticket requires: both guards were removed in isolated copies and both owner controls
went RED, then the pristine bytes were shown GREEN in the same suite run (`## Mutations`).

### W-04
No second source of truth: the report is still the single authoritative artifact, the archive stays under
`runs/<run_id>/`, and `tree_guard` is a derived field on the existing report rather than a new ledger. No new tracker or
backlog.

### T-01
Read before editing: `tools/delta_minimize.py` (1067 lines, whole), `tests/test_delta_minimize.py` (374 lines, whole),
the frozen brief, `dispatch-snapshot.json`, the target manifest, the r2 acceptance receipt, and the repo's `bug-hunt`
adapter skill. The r2 findings were treated as inputs; each of D-1a/D-1b/D-2/D-3 was re-derived from the source and
re-measured here before any change.

### T-02
Descendants are bounded whether or not the root is alive: a job object with kill-on-close owns the tree on Windows
(`:247-366`), the tree is terminated on **every** trial path (`:469`, `:492`), and reader cleanup is bounded so a
stdout-holding descendant cannot stretch the trial (`:368-390`). Measured: 8.24 s → 1.12 s, and a 3 s-marker descendant
no longer survives a `MINIMIZED` run.

### T-03
One output directory is one writer: an OS advisory lock taken before the first publication (`:527-570`, `:948`), refused
deterministically as `output-dir-in-use` (rc 1, no report written by the refused writer), and released by the kernel if a
writer dies. Measured: two writers → `rc 0/1`, one archive, top report `MINIMIZED` with the winner's `run_id`.

### T-04
Report truthfulness and prior-pair preservation: `_clear_result_claims` (`:874-884`) removes every result claim on a
non-`MINIMIZED` report, and the earlier verified pair and archive behaviour is unchanged (`minimal.txt`/`neighbor.txt`
are still replaced only on `MINIMIZED`, archives still versioned). Measured: publish error now yields
`retained=null, removed=null, elements_out=null, artifacts={}`.

### T-05
Regressions and mutations added and run: `test_descendant_that_closes_stdio_does_not_outlive_the_trial`,
`test_stdout_holding_descendant_cannot_exceed_the_declared_bound`, `test_report_claims_no_result_when_publication_fails`,
`test_concurrent_writers_on_one_out_dir_cannot_collide`, `test_tree_guard_names_the_mechanism_that_bounded_the_tree`, and
the two mutation arms. 28/28 pass; both mutants make their owner control RED.

### T-06
Only the doc claims that changed were edited: `AGENTS.md` (tree bound, the 5 s ceiling, `tree_guard`, single writer,
null result claims), `.agents/skills/bug-hunt/SKILL.md` (same bound and the single writer) and
`.agents/skills/postmortem/SKILL.md` (same). No other doc was touched; no doc now advertises `taskkill /T` as the
mechanism that bounds the tree.

### T-07
Bounded focused controls run (8 commands, table above), the process table checked for survivors after each control, and
this receipt written with a final SHA-256 bound in the TODO. No full suite, build, index, benchmark, live VOD or UI.

## Unknowns and what I did not do

- **POSIX is unmeasured.** The process-group branch and `flock` latch are present and reasoned about, but this is a
  Windows host; neither was executed. The mutation arm for the tree guard returns early on non-Windows rather than
  claiming a pass.
- **A degraded host is visible, not refused.** If `CreateJobObject`/`AssignProcessToJobObject` fails elsewhere, the guard
  falls back to `taskkill` and the report says `tree_guard="taskkill"`; the tool does **not** fail closed on that mode,
  so on such a host the root-exits-first bound is weaker than the doc claims. I chose visibility over a per-trial
  `UNKNOWN` because a silent UNKNOWN on every successful root-exit would make the tool useless on that host. This is the
  one place where "honest" and "safe" pull apart, and it is stated rather than hidden.
- **Cancellation is unchanged.** There is still no signal handler/`atexit` around `Popen`; a Ctrl+C can leave the oracle
  tree alive. The latch is released by the kernel and the report stays `INCOMPLETE`, so publication stays honest, but the
  surviving-tree case after Ctrl+C was not exercised.
- **Behaviour change worth knowing:** the tree is now terminated even after a clean root exit, so an oracle that
  deliberately leaves a background daemon will have it killed. That is the guarantee being sold; it is not a regression.
- **`proc._handle`** (CPython private attribute) is used to assign the child to the job. On a non-CPython runtime this
  raises and the guard degrades to `taskkill`; not exercised.
- **Not verified:** no live VOD capture, no full suite, no build/index/benchmark, no app UI. Nothing here says the reducer
  works on a real capture.
- **Scratch deviation (disclosed, corrected).** The brief said keep scratch under the lane directory and never write to
  `G:\Temp`. This lane's probe scripts used `tempfile.mkdtemp()`, which resolves to the system temp root `G:\Temp`; five
  directories were created there before I noticed and were then removed. All lane outputs (probes, logs, JSON artifacts)
  are in `.agent-work/…/vodrip-corrective-r3/scratch/`.
- **Pre-existing leftovers, not mine, not deleted:** 14 `G:\Temp\delta-min-selftest-*` directories dated 2026-10-24
  09:18–09:43 (before this lane) and `G:\Temp\dbg-0et9qkws` (2026-09-26). No new `delta-min-selftest-*` was created by
  any run in this lane, so the shipped selftest did not leak here; the older batch is outside my owned paths and its
  producer is `UNKNOWN`.

## SELF-AUDIT

1. **Protocols missing.** Three, named: (a) effective-payload injection at the lane boundary is orchestrator-held, so
   C-05 is satisfied at artifact-digest level only; (b) POSIX and cancellation paths are reasoned about but not
   exercised; (c) the task-record event store was not written to, so the waiver/applicability replay paths were not
   exercised (and were not needed).
2. **Extra verification.** Beyond the brief: two mechanism probes proving the job object and the advisory lock on this
   host *before* building on them; a full before/after repro of all four defects with one probe script; a mutant-behaviour
   probe used to attribute each RED to the removed guard rather than to any AssertionError; and a process-table scan after
   every control.
3. **New checkboxes (named, mechanical).**
   - `descendant-gone:` after any trial returns, no descendant of the oracle may still be alive to write a delayed
     marker — asserted by the `orphan` and `tree` arms, and it is the assertion the tree-guard mutant flips.
   - `drain-bound:` a trial whose root exits while a descendant holds stdout returns within `timeout + 5 s` — asserted at
     `--timeout 1` (measured 1.12 s; the frozen build took 8.24 s).
   - `unknown-no-result:` every non-`MINIMIZED` report has `retained`, `removed`, `elements_out`, `neighbor_elements`,
     `minimal_sha256`, `neighbor_sha256` null and `artifacts == {}`.
   - `single-writer:` two writers on one out-dir → exactly one publishes, the other exits 1 with `output-dir-in-use`,
     one archive, top report still `MINIMIZED` with the winner's `run_id`.
   - `guard-visible:` `report.tree_guard` names the mechanism that bounded the tree.
4. **Review by another subagent.** None in this lane. The two claims most worth attacking: (i) that terminating the tree
   after a *clean* root exit is always safe for a legitimate oracle — a repro that intentionally daemonizes would now be
   killed, and I have not searched the repo's own repros for that pattern; (ii) that `taskkill`-mode visibility (rather
   than fail-closed) is the right call on a degraded host.
5. **Confidence.** High on the four measured repairs and on both mutations, each with a command, rc, elapsed time and an
   artifact. High that the 28/28 and 9/9 describe these exact bytes (hashed before and after). Medium on the
   `taskkill`-degraded path (reasoned, not exercised). Low on anything POSIX.
6. **Not verified.** POSIX guard, cancellation, degraded-host fallback, `proc._handle` on other runtimes, live VOD. The
   official strict replay verdict is produced after these bytes are frozen and is recorded in the TODO/return message,
   not asserted here.
7. gate-doubt:
   - verde-de-verdade: the 28/28 and 9/9 are green because the mechanisms really answer them — I proved the job object
     and the advisory lock in isolation first, and then showed the same controls go RED when each guard is removed, so the
     green is not a suite that cannot fail.
   - falta-no-gate: nothing yet asserts that a *clean* root exit leaves no descendant when the oracle ignores SIGTERM or
     respawns, and nothing asserts the latch under three or more contenders or across a crashed-but-restarted writer; the
     two-contender and single-descendant shapes are the only ones mechanically covered.
   - gate-melhor: promote `descendant-gone` and `single-writer` into `--selftest` arms as well, so the shipped self-check
     (which doc-driven agents run first) fails when either guard regresses, not only the test file.
