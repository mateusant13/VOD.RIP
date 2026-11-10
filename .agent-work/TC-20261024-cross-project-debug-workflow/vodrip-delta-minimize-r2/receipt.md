# Receipt — VOD.RIP bounded delta reducer r2 corrective scope

**Lane:** `vodrip-delta-minimize-r2` · role: worker · target_access: write-capable · output_write: permitted
**Mission:** `TC-20261024-cross-project-debug-workflow`
**Route:** `opencode-go-3/deepseek-v4.1-flash` — the runtime identity supplied by this session and the route declared in
`todo.r0.md` and `dispatch-snapshot.json`. No other provider or model was used.
**Review sequence:** implementation follows `vodrip-review-r1` (FAIL) and `vodrip-refuter-r2` (8 UPHELD, 4 NARROWED).
This lane did not self-approve; a separate post-change review remains required.
**review:** not run in this lane (implementer seat); independent post-change review is required by the brief.

## Result

`PASS` for the bounded corrective scope: focused tests `21/21`, selftest `9/9`, synthetic probe `rc=0`, and no target
artifact outside the five owned deliverable paths was changed. The OMP-only routing findings (F-11) were not touched per
owner instruction; the narrowed F-09 assertion at `tests/test_delta_minimize.py:84` was not changed.

## Preflight (verified before reading or editing)

All five target files existed and matched `target-manifest.json` exactly; `HEAD` was
`a83554fde6dffcb85b0193a8fdd269a208bc82bb`. The lane TODO, manifest, brief and required skill digests matched
`dispatch-snapshot.json`; `todo.md` was byte-identical to `todo.r0.md` before edits.

| target | before sha256 | bytes |
|---|---|---|
| `AGENTS.md` | `425180c2659c003da6709d2be505c5a2182d4823e4ce5d878be44d9b3c0d3676` | 51618 |
| `.agents/skills/bug-hunt/SKILL.md` | `22c1935a0bcb2a0247f878f7f691b30704101a2316018f71704c15e1dd35d514` | 5272 |
| `.agents/skills/postmortem/SKILL.md` | `7e85bee9e8b73347cb2c3a864465de4fc35d6e530987681e6906edfa2c3dc4b6` | 10676 |
| `tools/delta_minimize.py` | `d373799ba9f34c36907393a238b240ab97e9b5092c52480258c6d34585ad080d` | 27983 |
| `tests/test_delta_minimize.py` | `b56f1ffd08f0996d115b8c701d877bf7b58b50ee4162c3d9824c47ab0132e514` | 7467 |

The five files were already `M`/`??` in the worktree, as in both reviews: the manifest pins the bytes, not the commit.
Unrelated dirty bytes (backend, frontend, vendor, `todo.md`, other untracked paths) were not read, written or reverted.

## Exact diffs and after hashes

Exact line diffs are delivered under
`.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-delta-minimize-r2/diff/`; the combined file is
`all.diff`. Baselines were reconstructed and hash-verified against the preflight manifest before diffing.

| file | after sha256 | bytes |
|---|---|---|
| `AGENTS.md` | `739f049ee9546f1d202e3e4564f174b294b7b71027b55d26db8656ed0cf5d5d6` | 52654 |
| `.agents/skills/bug-hunt/SKILL.md` | `fdd21acde968e1a71efbd4abf99f38f996cc74165cc4b37836954fbd7c5b7b46` | 5868 |
| `.agents/skills/postmortem/SKILL.md` | `97bab0c886cc5c0398ef00ce8647716b898b0aba0d9e0a14ada05df2fa5bd842` | 11172 |
| `tools/delta_minimize.py` | `7b459b6c424dcf70f8c8fee4f57c88352acbcb7f9e7336d9408acb8b813920dc` | 42340 |
| `tests/test_delta_minimize.py` | `0dea4b2b5cad82aadec13fd11e6fa577bfe709dfa4a714435862f3fbd9bfff33` | 15879 |

| diff | sha256 | bytes |
|---|---|---|
| `diff/all.diff` | `ff4bfd1517d41ad8914f4ab8944de548ccad1138708f26729d1b85739edb4bfa` | 43455 |
| `diff/tools__delta_minimize.py.diff` | `1e2e37ccedf1a60ddf6052313f61cd0bbad23a29af62cf6b9c39b499ed3a9d62` | 26905 |
| `diff/tests__test_delta_minimize.py.diff` | `72a6fab4a98e8f34a617107e4a7c4974985b1e1fe1c670913430f3c10f21d295` | 9535 |
| `diff/AGENTS.md.diff` | `7cc40eedbf893b302129c4202e01d523c9a5dce374ba2450cffc07e01a224a21` | 2380 |
| `diff/.agents__skills__bug-hunt__SKILL.md.diff` | `41a0210360ee93e62ec88aa51213cb3d59248b04f261edab2ecf1d33a71735f5` | 2040 |
| `diff/.agents__skills__postmortem__SKILL.md.diff` | `19d3160bad3f40192dd0b20b8bd3bfc03fb131a9059a889ba9adc91197bda1f0` | 2595 |

Baseline reconstruction digests: tool `d373799b…ad080d`, tests `b56f1ffd…32e514`, `AGENTS.md` `425180c2…c0d3676`,
bug-hunt `22c1935a…d35d514`, postmortem `7e85bee9…c3dc4b6` — all match the manifest, so the diffs are against the
frozen bytes, not a guess.

## Findings and fixes

### F-01 — real wall-clock cap for the whole process tree

`tools/delta_minimize.py` no longer uses `subprocess.run(..., timeout=)`. It starts the oracle with pipes and reader
threads, polls a monotonic deadline, and on timeout kills the tree (`taskkill /F /T /PID` on Windows; a new POSIX
process group is signaled on POSIX), waits a bounded `KILL_WAIT_S`, closes both pipes and joins readers with a bound.
A trial with no output before `min(--timeout, --first-output-timeout)` is killed as `first-output-timeout`; a root that
exits while a descendant still holds the pipe is bounded by `DRAIN_TIMEOUT_S` and classified
`output-drain-timeout` (UNKNOWN). `--first-output-timeout` defaults to 10 s and is validated finite and > 0.

Measured (synthetic probe, `--timeout 0.6`, oracle spawns a stdout-inheriting grandchild that sleeps 10 s):
`F01_TREE rc=1 elapsed_s=1.22 reason=first-trial:timeout`. Silence probe (`--timeout 20 --first-output-timeout 0.5`):
`F01_SILENCE rc=1 elapsed_s=1.12 reason=first-trial:first-output-timeout`. The old shape measured 18.2 s at
`--timeout 1` in the first review.

### F-02 — a failed rerun cannot present a stale MINIMIZED report

`report.json` is written atomically at run start with `verdict=INCOMPLETE` and again at the end with the real verdict;
the top-level report is the commit point and is written last. Measured: first run `rc=0 MINIMIZED`, second run into the
same out-dir with a missing input `rc=1`, top-level report
`verdict=UNKNOWN reason=input-error:FileNotFoundError`; the prior pair was still present. Covered by
`test_failed_rerun_does_not_present_stale_minimized_report`.

### F-03 — a failed rerun cannot delete the previous verified pair

The start-of-run unlink of `minimal.txt`/`neighbor.txt` is gone. The pair is replaced only by a `MINIMIZED` run; a
non-MINIMIZED run reports `artifacts: {}` and leaves the pair untouched. Measured:
`F03_PRESERVE minimal_same=True neighbor_same=True` after a failing rerun. Covered by
`test_failed_rerun_preserves_the_previous_verified_pair`.

Publication contract: every completed run is archived under `runs/<run_id>/` (directory written to `.tmp-*`, then
`os.replace`d as a directory), then the top-level pair is atomically replaced on success, then the top-level report is
atomically replaced. Two identical successful runs produce distinct run ids and both archives survive:
`test_minimized_runs_are_versioned_and_prior_archive_survives`.

### F-04 — `--fail-rc 0` is USAGE, not a false NO-REPRO

`main()` and `run()` reject a non-positive `--fail-rc`; the argument is validated before any run. Measured:
`F04_FAILRC0 rc=3`, no report JSON. Covered by `test_fail_rc_zero_is_usage`. `--timeout` and
`--first-output-timeout` additionally reject non-finite and non-positive values.

### F-05 — `removed` is a multiset delta

`multiset_delta()` consumes one matching kept copy per input element. Measured on `BAD`, `BAD`, `PAIR`:
`F05_MULTISET rc=0 in=3 out=2 removed=['BAD'] in_minus_out=1`. Covered by `test_removed_is_a_multiset_delta`.

### F-06 — `input_sha256` is the raw input file digest

`run()` hashes `input_path.read_bytes()` before line normalisation; the report now says
`input_sha256_source: "raw-file-bytes"`. Measured with `b"n1\nBAD\nPAIR"` (no trailing newline):
`report=580fcc9c…07380 file=580fcc9c…07380 equal=True`. Covered by `test_input_sha256_is_the_raw_file_digest`.

### F-07 — selftest leaves no temp directory

`selftest()` wraps `_selftest_root()` in `try/finally` and `shutil.rmtree(root, ignore_errors=True)`. Measured:
`F07_LEAK rc=0 leaked=0`; covered by `test_selftest_leaves_no_temp_directory`.

### F-08 — pre-existing symlink/hardlink is refused, never followed

`_assert_safe_outputs()` refuses an out-dir that is a symlink and any managed path (`candidate.txt`, `minimal.txt`,
`neighbor.txt`, `report.json`) that is a symlink or a regular file with `st_nlink > 1`; writes use mkstemp +
`os.replace`, so a replacement never writes through a link. Measured with a hardlinked `candidate.txt`:
`F08_LINK rc=1 sentinel_after='keep\n'`, stderr `UNKNOWN: UnsafeOutputPath: hardlink:candidate.txt`. Covered by
`test_preexisting_hardlink_is_refused_not_followed`.

### F-09 (narrowed) — positive fail-match control and its mutation

Added a matching-signature arm to the selftest (`positive-signature-match`, `rc=0 MINIMIZED`) and to the focused tests
(`test_positive_fail_match_signature_is_minimized`). Added `test_disable_fail_match_mutation_turns_positive_control_red`:
it copies the tool, changes the match guard to `if self.fail_match:` (the refuter's mutation), and requires that the
positive scenario no longer returns MINIMIZED. Measured on the shipped tool:
`F09_POSITIVE rc=0 verdict=MINIMIZED retained=['BAD']`; mutated copy:
`F09_MUTATION rc=1 verdict=UNKNOWN`. The refuted assertion at `tests/test_delta_minimize.py:84` was not edited.

## Documentation alignment

`AGENTS.md`, `.agents/skills/bug-hunt/SKILL.md`, and `.agents/skills/postmortem/SKILL.md` now state:

- the ceiling is `max_trials * (--timeout + fixed kill/drain margin)`, not `max_trials * --timeout`;
- the kill is a process-tree kill, measured on Windows with `taskkill /T`; the POSIX branch is explicitly unmeasured;
- silence before `min(--timeout, --first-output-timeout)` is a timeout;
- `report.json` is authoritative and atomically replaced (`INCOMPLETE` at start);
- the pair is valid only for a `MINIMIZED` report, is replaced only on success, and is archived under
  `runs/<run_id>/`;
- symlink/hardlink output paths are refused.

No claim of a full-tree bound on POSIX, of a published real-VOD result, or of a complete suite is made.

## Commands actually run (synthetic inputs only)

| # | command | rc | observed |
|---|---|---|---|
| 1 | `py -3 tests/test_delta_minimize.py` (`PYTHONDONTWRITEBYTECODE=1`) | **0** | 21 `ok` arms, `test_delta_minimize: PASS` (two runs: 19.72 s, 23.32 s) |
| 2 | `py -3 tools/delta_minimize.py --selftest` | **0** | `DELTA-MINIMIZE-SELFTEST PASS (9/9 arms)` (two runs: 4.18 s, 5.20 s) |
| 3 | `py -3 G:\Temp\opencode\vodrip-r2-probe.py` | **0** | F-01…F-09 lines quoted above, 8.45 s |
| 4 | `py -3 -m py_compile tools/delta_minimize.py tests/test_delta_minimize.py` | **0** | no output |
| 5 | `py -3 tools/delta_minimize.py --help` | **0** | new bounds and `--first-output-timeout` documented |

No full suite, build, index, benchmark or live VOD run was executed.

## Official TODO replay

After the receipt body and the append-only TODO were frozen, the strict replay was executed:

```
py -3 I:\!manager\tools\worklist-replay.py \
  --r0 <lane>\todo.r0.md --final <lane>\todo.md \
  --require-receipt-digests --repo-root <VOD.RIP>
rc=0
VERDICT: PASS code=PASS rows=24 required=24 settled=24 counts=done:24,not-applicable:0,waived:0,blocked:0,open:0,doing:0 digests=24/24
```

`--validate-header` also returned `rc=0`, `VERDICT: PASS code=PASS mode=header paths=19`.

## Acceptance and falsifier

- Positive control: a verified failing pair minimizes and its passing neighbour is one element smaller — shipped
  `test_positive_pair_is_reduced_and_a_passing_neighbour_is_kept`, `rc=0`.
- Negative controls: timeout tree, first-output silence, stale-run mismatch, `--fail-rc 0`, hardlink path, and the
  disabled fail-match mutation all fail closed (rc 1/1/1/3/1/1 respectively).
- Falsifier attempted: the child-tree probe returned in 1.22 s at `--timeout 0.6` (bound + fixed margin); a reused
  out-dir with a failed input reports `UNKNOWN`, not `MINIMIZED`; the multiset arithmetic holds; the raw digest equals
  the file digest; the fail-match mutation turns the positive arm red.
- Not attempted: a live VOD repro, a full suite, a POSIX run, a cancellation/SIGINT probe, concurrent writers to one
  out-dir. Those are residual UNKNOWNs, not PASSes.

## Residual UNKNOWNs

1. **U-01 POSIX tree kill.** The POSIX branch (`start_new_session=True` + `os.killpg`) is code, not measured here; only
   Windows was exercised.
2. **U-02 Real VOD capture.** No live VOD data was used (forbidden by the brief); all oracles are synthetic.
3. **U-03 Default first-output ceiling.** The 10 s default is documented but the probe used `0.5`; a legitimate oracle
   that is silent for more than 10 s will now be killed as UNKNOWN.
4. **U-04 Cancellation.** The `INCOMPLETE` start report is the intended crash/cancel witness, but no SIGINT/Ctrl+C
   injection was run.
5. **U-05 Concurrent writers.** Two processes publishing into one out-dir are not serialized; the archive id suffix
   reduces collision but does not prove concurrent safety.
6. **U-06 Fully detached grandchildren.** The tree test covers a stdout-inheriting child; a grandchild that detaches
   from the process tree is outside the measured kill path.
7. **U-07 Effective dispatch payload.** As in both reviews, the harness-injected payload is orchestrator-held; the
   four frozen artifact digests and the skill digest were verified.

## C-01

Mission, lane, role and route were read from the dispatch artifacts; the route equals the runtime identity above.

## C-02

`brief.md`, `todo.r0.md`, `target-manifest.json`, and both review receipts were read as the task's own artifacts; all
snapshot-bound digests were verified.

## C-03

Readiness basis: 11/11 declared paths exist, 5/5 target hashes match, `HEAD` matches, 4/4 snapshot digests match, skill
digest matches.

## C-04

Every declared path was `Test-Path`-checked before any read; the five targets and both receipts are present.

## C-05

`subagent-worklist` v1.1.3 sha256 `c22ba76f…9f79a4cd` at both declared paths; the four frozen snapshot digests match.
The effective-payload half is orchestrator-held (U-07).

## C-06

This receipt is written at the exact declared `receipt.md` path; the exact diffs are in the owned lane `diff/` directory.

## C-07

Writes were confined to the five owned targets, the owned lane directory, and `G:\Temp\opencode` scratch. Unrelated
dirty bytes were untouched; the only generated pycache files were backed up and removed.

## C-08

Acceptance executed: focused tests, selftest, synthetic probe, `py_compile`, `--help`, before/after hashes, and explicit
UNKNOWNs.

## C-09

Falsifier attempted: tree timeout, stale-run, duplicate arithmetic, raw digest, hardlink, and fail-match mutation all
measured; each result is quoted above.

## C-10

Conditional and exercised: positive and negative controls in the focused tests and selftest; the fail-match mutation is
the required focused mutation.

## C-11

Lane state reconciled: `todo.md` was updated append-only from `todo.r0.md`; `todo.r0.md` remains pristine at
`54544a0d…2694`. Every required id is settled with this receipt.

## C-12

The append-only change log records one `status` row per item, with exact before/after item records and orders.

## C-13

No `attempted`, `in-progress`, `partial` or blank status was used. No item was deleted or renumbered.

## C-14

Closure is checked against the lane `dispatch-snapshot.json`: `required_ids` 24/24 and `todo_r0_sha256` match; the
strict replay ran after this receipt's final bytes were frozen and returned PASS (quoted above).

## C-15

Hand-back receipt is this file, ending in `## SELF-AUDIT`.

## W-01

Smallest change: the reducer gained a bounded process-tree runner, atomic/versioned publication, raw-byte digest,
multiset delta, argument validation, link refusal, and selftest cleanup; no unrelated reducer logic was rewritten.

## W-02

Focused controls can go RED: the mutation test disables fail-match and requires the positive arm to stop returning
MINIMIZED; the probe measured the pre-fix defect shape (tree elapsed 1.22 s at 0.6 s vs 18.2 s before).

## W-03

Required mutation was exercised: the fail-match mutation is a real one-line change in a scratch copy, and the positive
control refuses it (`rc=1 UNKNOWN`).

## W-04

Existing sources of truth reused: the frozen manifest, both review receipts, the lane snapshot, the existing reducer
contract, and the existing test/selftest entry points.

## T-01

F-01..F-09 were reproduced/classified from both review receipts against the frozen hashes; F-10..F-12 were not edited
(OMP-only routing / narrowed docs findings, outside this corrective scope).

## T-02

Wall-clock tree bound fixed and proven: Windows tree kill plus bounded drain; 1.22 s at `--timeout 0.6`, 1.12 s at
`--first-output-timeout 0.5`.

## T-03

Publication made atomic and versioned: start `INCOMPLETE`, archive `runs/<run_id>/`, pair only on success, top-level
report last, prior pairs and archives preserved.

## T-04

Fail-rc, multiset removal, raw input digest fixed; positive fail-match arm and its mutation control added.

## T-05

Selftest leak fixed; pre-existing symlink/hardlink refused; `AGENTS.md` and both skills corrected to claim only measured
bounds and artifact guarantees.

## Friction (one per turn)

The strongest evidence path was blocked by the files being untracked: `target_head` does not contain them, so the
pre-edit bytes had to be reconstructed from the reviewer's mutated copy and hash-verified against the manifest before an
exact diff existed. A lane that pins a commit while its target is uncommitted cannot produce a replayable diff without
that side-channel.

## SELF-AUDIT

1. **Protocols missing.** POSIX kill, SIGINT/cancellation, concurrent publishers, and a live VOD repro were not
   exercised. The `dispatch_snapshot_ref` anchor itself was not re-litigated; the lane-local snapshot was the binding
   artifact, as in both reviews.
2. **Extra verification.** Reconstructed the three pre-edit documentation baselines and the tool baseline, verified all
   five against the manifest before diffing; hashed every delivered diff; verified no new pycache remained.
3. **New checkboxes (named, mechanical).**
   - `bounded-by-form-tree:` a reducer timeout test must use an oracle that spawns a stdout-inheriting child and assert
     elapsed ≤ timeout + fixed margin.
   - `artifact-freshness:` after any non-zero run in a reused out-dir, `report.json` must not read `MINIMIZED`.
   - `signature-positive-arm:` at least one arm must supply a `--fail-match` that matches and still expect MINIMIZED.
   - `publish-versioned:` two successful runs into one out-dir must leave two `runs/<id>/` archives with distinct ids.
4. **Review by another subagent.** None in this lane — this is the implementation seat. The verdict is a single pass
   and must be independently reviewed before closure; the highest-value target is the POSIX/cleanup path.
5. **Confidence.** High on the measured Windows behaviour, the focused tests, the selftest, the mutation, and the raw
   digest. Medium on the first-output default's practical cost; low on POSIX and concurrent publishing.
6. **Not verified.** U-01..U-07; no full suite/build/index/benchmark/live VOD; no real capture.
7. gate-doubt:
   - verde-de-verdade: the 21/21 and 9/9 greens are green because the shipped Windows code is exercised by a real
     subprocess tree and the positive fail-match arm; the mutation run proves the positive arm can go red.
   - falta-no-gate: no arm exercises a cancelling parent, a concurrent second publisher, or the POSIX branch, so a
     regression there would not turn anything red.
   - gate-melhor: add a `cancellation-ack` arm that sends SIGINT/Ctrl+C to the reducer and asserts the start
     `INCOMPLETE` report plus no `MINIMIZED` verdict, and a POSIX CI arm for the process-group kill.
