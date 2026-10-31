# Receipt — vodrip-lane-task-resolver-continuation

date: 2026-10-25
task: TC-20261025-cross-project-continuity
lane: vodrip-lane-task-resolver-continuation
role: worker
route: OpenCode Go 1 DeepSeek V4.1 Flash (first attempt answered; no fallback needed)
todo: `state/work/TC-20261025-cross-project-continuity/vodrip-lane/todo.md`
project record: `runs/TC-20261025-task-record-gate.md` (gitignored by `.gitignore:159` `runs/*.md` — it is a local evidence record, like every other `runs/TC-*.md`)

## Skill delivery — recorded, with measured digests

Both required skills were read from disk in this session and their bytes hashed;
each digest matches the value the dispatch named, so the delivery row is not taken
on trust.

| skill | version | path | measured SHA-256 | dispatch value | match |
| --- | --- | --- | --- | --- | --- |
| task-resolver | 1.3.0 | `I:\!manager\skills\task-resolver\SKILL.md` | `9220565f6e6111922fcdd6724cc7a7f3dc0c212957556f4de6b24f206dac022f` | same | yes |
| subagent-worklist | 1.1.4 | `I:\!manager\skills\subagent-worklist\SKILL.md` | `42f46db6dc138059ba8dd766906a8ea40c7f2bbb7086c574db1421e4f14f8203` | same | yes |

In-tree copy `.agents/skills/task-resolver/SKILL.md` was also hashed and is
byte-identical to the manager copy (`9220565f…022f`), so this lane did not read a
divergent duplicate.

TODO initial bytes verified against `dispatch-snapshot.json` before any edit:
`todo.md` = `todo.r0.md` = 6971 bytes, SHA-256
`305381ccaa34fd33fd1c63c29eb08e3d393df99053d05579af3328ed9256e5a3` — exactly the
snapshot's `todo.sha256` / `todo.bytes`. Re-checked by the gate's dispatch arm
(`--todo … --snapshot …` → rc 0).

## Fleet gate reading (re-run at the start of this lane, not quoted)

```
$ py -3 "I:\!manager\tools\performance-gate.py" status
performance-gate: GREEN
  reasons:
    - commit-pct=63.3 < amber 80.0
    - available-memory-pct=43.6 > amber 15.0
    - disk-latency-max=0.1ms < amber 20.0ms (sustained check over 2 samples)
  policy: heavy_allowed=True amber_light_allowed=False amber_light_ttl_max=300.0s
  leases: heavy=0/1 light=0/3
rc=0
```

One heavy lease (`673b8ed0c156484b8d67d82d9dd24484`, ttl 1800) covered the bounded
`verify.ps1` run and was released: `release --owner vod-rip` rc=0.

## What was done

The dispatch's two mechanical obligations were the gate and the slice. They turned
out to be the same instrument, because the only **mechanical** unfinished item in
`todo.md` was fleet-coordination item 4 — "record the gate reading in every task
receipt" — which `AGENTS.md` stated in prose and nothing enforced.

1. **Gate built** — `scripts/task-resolver-gate.py` (new, stdlib only). It reads
   receipts and refuses: a receipt dated on/after 2026-10-25 with no
   `performance-gate:` reading (status + date + a `key=value` metric); a
   `MECHANICAL` acceptance row naming no runnable gate file; a `MECHANICAL` row
   whose control cell names no `EXPECTED-RED` arm; an open `UNKNOWN`/`NOT RUN` row
   at closure; a `## SELF-AUDIT` without `gate-doubt:` and its two required
   sub-questions. Second arm: `--todo/--snapshot` verifies frozen TODO bytes.
2. **Gate wired** — `scripts/verify.ps1` gained **STEP 0**, which runs before the
   probe/tsc/vitest/pytest/laws. rc 1 stops the wrapper with exit 1; rc 2 is
   `NOT_MEASURED` and `-Strict` exits 3; `-SkipRecords` is `NOT_MEASURED`, never a
   pass.
3. **Controls** — `scripts/test_task_resolver_gate.py` (new), 16 arms, runnable
   directly and under pytest.
4. **Accepted TODO item** — fleet item 4 ticked with its receipt pointer, and a
   dated `2026-10-25` row appended to `todo.md`'s change log.

## Changed paths (exact)

| path | change |
| --- | --- |
| `scripts/task-resolver-gate.py` | new — the record gate |
| `scripts/test_task_resolver_gate.py` | new — 16 control arms |
| `scripts/verify.ps1` | STEP 0 wiring, `-SkipRecords` param + help, strict tail |
| `todo.md` | fleet item 4 ticked with receipt pointer; one appended change-log row |
| `runs/TC-20261025-task-record-gate.md` | new task record of record (gitignored) |
| `state/work/TC-20261025-cross-project-continuity/vodrip-lane/source-manifest.json` | new — the declared read path that was absent, now measured |
| `state/work/TC-20261025-cross-project-continuity/vodrip-lane/scratch/make_source_manifest.py` | new — the script that produced it |
| `state/work/TC-20261025-cross-project-continuity/vodrip-lane/todo.md` | append-only: worklist statuses + change log |
| `state/work/TC-20261025-cross-project-continuity/vodrip-lane/receipt.md` | this file |

Nothing else was written. The 58/60 pre-existing dirty paths were not touched:
`source-manifest.json` records 60 dirty entries at lane start and 62 now, the
difference being exactly the two new scripts (the `runs/` record is gitignored, so
it is not a dirty path). No commit, no push.

## Commands and exit codes (as run)

| # | command | rc | what it printed |
| --- | --- | --- | --- |
| 1 | `py -3 "I:\!manager\tools\performance-gate.py" status` | 0 | `performance-gate: GREEN`, commit-pct=63.3, available-memory-pct=43.6, disk-latency-max=0.1ms |
| 2 | `py -3 scripts/test_task_resolver_gate.py` | 0 | `TASK-RESOLVER-GATE CONTROLS 16/16` |
| 3 | `py -3 -m pytest scripts/test_task_resolver_gate.py -q` | 0 | `1 passed in 1.15s` |
| 4 | `py -3 scripts/task-resolver-gate.py --repo .` (baseline, no lane receipt yet) | 0 | `PASS - 5 receipt(s)`, five `LEGACY-READING` notes |
| 5 | `py -3 scripts/task-resolver-gate.py --repo .` (fixture planted) | 1 | `RED … GATE-READING-MISSING` on the fixture |
| 6 | `pwsh -NoProfile -File scripts/verify.ps1` (fixture still planted) | 1 | `STEP 0 task-record gate: RED - a receipt cannot be closed` — stopped before probe/tsc/vitest |
| 7 | `pwsh -NoProfile -File scripts/verify.ps1 -Fast -SkipProbe -SkipLaws` (fixture removed) | 0 | `STEP 0 task-record gate: PASS`, `PASS tsc exit 0 in 4.9s`, `PASS vitest exit 0 in 37.6s`, gate verdict NOT_MEASURED for the four skipped steps |
| 8 | `py -3 scripts/task-resolver-gate.py --repo .` (after writing the task record) | 1 | `RED … CONTROL-MISSING` on `TC-20261025-task-record-gate.md` rows R-5/R-6 — the gate caught its own record |
| 9 | `py -3 scripts/task-resolver-gate.py --repo .` (record fixed) | 0 | `PASS - 6 receipt(s)`, five legacy notes |
| 10 | `py -3 …/scratch/make_source_manifest.py` | 0 | `head=a83554fde6df now=62 at_start=60 at_start_no_state=59` |
| 11 | `py -3 scripts/task-resolver-gate.py --todo …/todo.r0.md --snapshot …/dispatch-snapshot.json` | 0 | `PASS`, `detail bytes=6971 sha256=305381ccaa34fd33fd1c63c29eb08e3d393df99053d05579af3328ed9256e5a3` — the real files, not a fixture |
| 12 | `pwsh -NoProfile -File scripts/verify.ps1 -SkipRecords -Fast -SkipProbe -SkipLaws -Strict` | 3 | `STEP 0 … NOT_MEASURED`, then `GATE VERDICT: NOT_MEASURED exit 3` — but the 3 came from the inner gate (probe/pytest/laws were also skipped), not from this lane's strict tail |
| 13 | `pwsh -NoProfile -File scripts/verify.ps1 -SkipRecords -Fast -SkipProbe -SkipLaws` | 0 | `STEP 0 task-record gate: NOT_MEASURED (-SkipRecords). A skipped step is not a pass.` |
| 14 | dirty-list delta vs `source-manifest.json` | 0 | `added_since_manifest: []`, `removed_since_manifest: []` — no path appeared or vanished outside this lane's write set |

Command 8 is the useful one: the checker refused the record that introduced it,
at the assertion it names, and the fix was to the record — not to the checker.

## Observed results

- The 16 control arms: P1 positive; N1–N4, N6, N7, N9, N10 negative; N5 the dated
  rule (2026-10-24 legacy vs 2026-10-25 refused); N8 `--allow-open` restoration;
  U1 usage rc 3; D1 dispatch-snapshot positive → one-byte drift → exact restore;
  M1 artifact mutation caught, exact-byte revert green; M2 guard-branch deletion
  turns N3 green (the branch is load-bearing); Z1 the gate file is byte-identical
  after its own controls.
- The wrapper's exit code is bound to STEP 0 in both directions (rows 6 and 7).
- The tree typechecks and the whole frontend suite passes on the current dirty
  tree (`tsc` 4.9s, `vitest` 37.6s) — a by-product, not a claim about the app.

## Unverified / open

- **The reading's truth is not gated.** A receipt that copies a plausible
  `performance-gate: GREEN` line without re-running the gate passes. The gate
  bounds presence, date and metric shape only; closing it needs a signed reading
  from the gate itself (not attempted).
- **The dispatch header's dirty-path count does not reconcile.** Header says 58;
  measured 60 at lane start, 59 with the dispatch-created `?? state/` excluded.
  The one-path difference is unexplained here and is not claimed to be benign. The
  header's list hash also differs and is not claimed to match (its serialization
  is unknown to this lane). Recorded in `source-manifest.json`.
- **`source-manifest.json` was absent at dispatch** even though the header listed
  it as a read path and `context` item. This lane created it from a measurement
  rather than inheriting the numbers.
- **No live-app claim.** The API was down throughout (`127.0.0.1:7897` connection
  refused), so `-SkipProbe` made the probe `NOT_MEASURED`; pytest and the law
  suite were also skipped in the wiring run (`-Fast`, `-SkipLaws`). No claim is
  made about the running app, the backend suite, or the laws from this lane.
- **Corpus blind spot.** A receipt written outside `state/work/*/*/receipt.md` and
  `runs/TC-*.md` / `runs/PM-*.md` is never opened — unchecked, not failed.
- **The strict tail in `scripts/verify.ps1` is NOT RUN as its own mechanism.** The
  branch that turns a `NOT_MEASURED` record step into exit 3 can only fire when
  every other step is measured and passing; the live probe cannot pass while the
  API is down, so `-Strict` always exits 3 from the inner gate first (command 12).
  What IS proven is the observable half: `-SkipRecords` prints `NOT_MEASURED …
  A skipped step is not a pass` and the step is never counted green (command 13).
  The tail itself remains unexercised.
- **Backlog staleness observed, not acted on.** WS-5 tasks 1–2 of `todo.md` are
  already implemented in `src/channelUtils.ts` (`isSyntheticArchiveId` hoisted to
  the top of `buildVodUrl` at line 579, synthetic rows filtered at line 571), so
  `todo.md` overstates that backlog. Not changed here — it is another lane's item.

## Next action

Owner/next lane: (1) decide whether the gate's reading requirement should also
cover `runs/DIAG-*.md` capsules and any new receipt root, and (2) if the truth of
a reading matters, have `performance-gate.py` emit a machine-readable reading the
receipt cites by digest. Both are stated in `runs/TC-20261025-task-record-gate.md`
under `## Open`. Nothing here is committed; the commit is the owner's call.

## Acceptance

| id | class | claim | gate | control | verdict |
| --- | --- | --- | --- | --- | --- |
| A-1 | MECHANICAL | the TODO this lane edited was the frozen one (bytes and digest match the dispatch snapshot) | `py -3 scripts/task-resolver-gate.py --todo state/work/TC-20261025-cross-project-continuity/vodrip-lane/todo.r0.md --snapshot state/work/TC-20261025-cross-project-continuity/vodrip-lane/dispatch-snapshot.json` | arm D1 appends one byte to the TODO -> EXPECTED-RED `code=TODO-SNAPSHOT-MISMATCH`, exact restore -> rc 0 | PASS |
| A-2 | MECHANICAL | every mechanical predicate of the new gate holds, and its refusals are attributable to the assertion they name | `py -3 scripts/test_task_resolver_gate.py` | arms N1–N4/N6/N7/N9/N10 -> EXPECTED-RED at `GATE-NOT-EXECUTABLE`, `CONTROL-MISSING`, `GATE-READING-MISSING`, `GATE-READING-NO-METRICS`, `ROW-OPEN`, `GATE-DOUBT-MISSING`, `GATE-DOUBT-SHALLOW`; arm M2 removes the CONTROL-MISSING branch and the mutant answers rc 0 | PASS |
| A-3 | MECHANICAL | the gate is invoked by the project's one gate and its verdict binds the wrapper's exit code | `pwsh -NoProfile -File scripts/verify.ps1` | plant a 2026-10-25 receipt with no reading -> EXPECTED-RED exit 1 at `STEP 0`, before probe/tsc/vitest; remove it -> `STEP 0 PASS` and rc 0 | PASS |
| A-4 | MECHANICAL | the corpus, including this receipt and the task record, satisfies the new rules | `py -3 scripts/task-resolver-gate.py --repo .` | strip the reading from a copy of a receipt -> EXPECTED-RED `code=GATE-READING-MISSING`; the record itself went EXPECTED-RED `code=CONTROL-MISSING` on first run and was fixed | PASS |
| A-5 | MECHANICAL | the accepted TODO item (fleet item 4) now has an enforcing instrument and a project-native record | `py -3 scripts/task-resolver-gate.py --repo .` | delete the `performance-gate:` block from `runs/TC-20261025-task-record-gate.md` -> EXPECTED-RED `code=GATE-READING-MISSING` (same predicate as row A-4's control) | PASS |
| A-6 | JUDGMENT | the gate's claim stops at presence/date/shape; it never asserts a reading is true | `runs/TC-20261025-task-record-gate.md` row R-8 + the gate docstring `SCOPE, NAMED NOT SILENT` | a receipt quoting `GREEN` while `performance-gate.py status` says RED passes this gate — so the bound must stay stated | PASS |
| A-7 | JUDGMENT | no second backlog was created; the work continues `todo.md`'s own item 4 | `todo.md` fleet-coordination list + the appended `2026-10-25` change-log row | a new tracker file, or a duplicated item, would refute it | PASS |
| A-8 | JUDGMENT | unrelated dirty paths were preserved | `state/work/TC-20261025-cross-project-continuity/vodrip-lane/source-manifest.json` (60 at start, 62 now, delta = the two new scripts) | a modified path outside the Changed-paths table refutes it | PASS |

## SELF-AUDIT

1. **Skill delivery:** both skills read from disk and hashed; both digests equal the
   dispatch values; the in-tree task-resolver copy is byte-identical to the manager
   copy.
2. **TODO discipline:** r0 bytes verified before the first edit; every worklist
   change is an appended `## Change log` row; no item deleted, no id recycled.
3. **Gate before product edits:** the gate, its controls and its wiring all landed
   before `todo.md` was touched; command 8 shows the checker refusing a real
   record, which is the only evidence that matters for a checker.
4. **Honest state:** four steps of the wrapper were `NOT_MEASURED` in the wiring
   run and are named as such; the API was down; nothing is claimed about the app.
5. **No commit, no push:** the tree is left dirty by instruction.
6. **Blast radius:** two new scripts, one wiring block, one ticked checkbox, one
   appended log row, one gitignored record, one measured manifest.
7. gate-doubt:
   - verde-de-verdade: the green is green because the real wrapper was executed
     twice over the same corpus — once with a planted bad receipt (exit 1 at
     STEP 0, no heavy step reached) and once without it (STEP 0 PASS, tsc and
     vitest PASS) — and because the gate refused its own author's record at
     `CONTROL-MISSING` before being satisfied.
   - falta-no-gate: a receipt that copies a plausible `performance-gate: GREEN`
     line without re-running the gate passes, and a receipt written to a corpus
     root the glob does not match is never opened at all.
   - gate-melhor: make `performance-gate.py` emit a machine-readable reading file
     and have the receipt cite it by digest, so presence becomes provenance.
