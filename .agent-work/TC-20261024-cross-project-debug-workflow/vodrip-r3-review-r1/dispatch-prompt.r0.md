You are the independent reviewer for `vodrip-r3-review-r1` in the VOD.RIP checkout. Route only `opencode-go-3/deepseek-v4.1-flash`.

Review the exact current target bytes named by the reviewer manifest and compare them to the frozen pre-fix manifest and independent r2 receipt. Do not read the r3 author receipt before you have reached and written your verdict. Do not modify target files. Focus especially on: (1) Windows Job Object API declarations and handle width/signatures; (2) whether the child can execute user code and spawn descendants before assignment to the job; (3) whether `MINIMIZED` can be returned when the guard has downgraded to `taskkill` or `none`; (4) bounded return when job termination and pipe readers are stuck; (5) lock acquisition atomicity and symlink/hardlink defenses; (6) report claims and existing verified pair preservation. Treat an unmeasured branch as UNKNOWN, not green.

Read `AGENTS.md`, the baseline manifest, r2 receipt, current target manifest, source, tests, and required skills. Your first output should state the invoker, expected behavior, falsifiers and read boundary. Execute only targeted controls after checking memory; no full test suite, build, benchmark, index, live VOD, commits or pushes. The author has just run the 28-case focused module and 9-arm selftest, so independent re-execution of the full focused module is optional only if the resource check supports it; no need to rerun the 61-second module just to repeat a green. Report your own commands and results. If there is a concrete defect, classify it REFUTED and state the smallest corrective action; do not edit targets in this reviewer lane.

Required skill: `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` v1.1.3 SHA-256 `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd`. Required TODO `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/todo.md`, initial SHA-256 `0e4d559829daa2c8b0fc27b84b0f7d338ac43ec42564bf1f760d84994554753c`; dispatch snapshot SHA-256 `03c74d7ad04598ce7b7fb2c1d62f60496dd06a38083ee00aca137463ba641807`. Required ids: C-01..C-15, R-01..R-07, T-01..T-06.

--- BEGIN REQUIRED SKILL ------
name: subagent-worklist
description: Use when dispatching a worker, scout, or reviewer subagent, when a lane needs the required skill plus an editable task TODO, or when checking that a returned TODO still matches its dispatch snapshot. Covers skill-delivery proof, task-specific TODO generation, append-only edits, and closure.
license: Proprietary
version: 1.1.3
author: manager-house
---

# Subagent worklist — skill pointer + task TODO

> Two artifacts, produced and delivered by the orchestrator for every dispatch. The full orchestration contract is
> `playbooks/orchestrator-operating-model.md`; this file is the dispatch-time procedure and the TODO grammar.

This Markdown body is the canonical skill content. A harness adapter maps its metadata and delivery into that harness's
native skill mechanism while preserving the exact bytes and digest recorded for the lane.

## 1. What this is, and what it is not

- **Is**: a dispatch contract. The orchestrator hands the worker a skill it must load and quote, and a TODO it
  must work through and may edit with a written trail.
- **Is not**: proof of delivery by itself. The dispatch record must capture the effective payload at the lane
  boundary, and the receipt must identify the skill version and TODO revision/digest. Without delivery evidence,
  `C-05` remains blocked and the lane cannot close under this contract. No harness is asserted to inject either artifact.
- **Is not** a second tracker. Tickets stay with their single writer; the TODO is a per-dispatch worklist, not a
  ledger of record.

## 2. The two artifacts

| Artifact | Path | Why it is separate |
|---|---|---|
| Portable skill | `skills/subagent-worklist/SKILL.md` (this file) | the *rules* of working a TODO, identical for every task |
| Task TODO | one file per dispatch, from `TODO-template.md` | the *contents*: this task's core ids, role ids, acceptance, items, budgets and paths. The template includes worker, reviewer and scout examples in §9. |

Deliver the skill through the harness's strongest applicable skill mechanism; if none exists, attach its text or
provide a verified readable artifact. Check the assembled prompt before launch and capture the effective payload at
the lane boundary as evidence of what was delivered. A path or assembled prompt alone does not prove delivery. If the
harness cannot expose delivery evidence, `C-05` remains blocked and this dispatch cannot close under the contract.
Write the TODO at a real path before dispatch, record its exact initial bytes, revision, digest and initial required-id
snapshot in the existing task record, and reference those values in the prompt. Freeze exact skill bytes and SHA-256
there too; a content edit requires a new skill version and digest.

## 3. How the orchestrator produces the task-specific TODO at dispatch

1. **Copy** `skills/subagent-worklist/TODO-template.md` to the task's work directory, e.g.
   `state/work/<TC-id>/todo.md`. The copy's header is filled first; nothing else changes yet.
2. **Fill the header**: task/ticket and mission ids, lane id, role/lens, target access, output-write permission, exact model/provider/route,
   target and immutable target revision, canonical workspace-root identity, TODO path, owned paths and branch refs, exact deliverable paths,
   read/forbidden paths, existing context, review sequence/inputs/withheld inputs,
   relevant skills (0-5; explain an empty list), acceptance,
   falsifier, positive/negative controls, step/completion/first-output/cancellation budgets, required-skill delivery method, immutable
   dispatch-snapshot reference, receipt path.
3. **Materialize the worklist.** The instantiated TODO has a `## Worklist` table with columns `order | id | title |
   status | receipt | conditional | note`, and one row per `C-01..C-15`, every item in exactly one assigned role
   block (`W-*` worker, `R-*` reviewer, `N-*` integrator, `S-*` scout), every derived required `T-*`, and optional `O-*` rows.
   Every row begins with `status: open` and `receipt: none`; `conditional` is copied from its item definition and cannot
   be changed by the lane. Follow it immediately with `## Change log`, initialized as `changes: []`; the log never
   becomes part of the replayed worklist.
4. **Keep every core id.** `C-01` … `C-15` are copied verbatim, plus exactly one block for the lane's role (`W-*` worker,
   `R-*` reviewer, `N-*` integrator, `S-*` scout) from `TODO-template.md` §3. A scout keeps all fifteen core ids and adds
   `S-01..S-04`; two role blocks in one lane is a malformed TODO. Together they encode the non-negotiables: mission and
   leaf read, readiness basis, delivery evidence plus the loaded skill path/version/digest receipt, confinement to owned paths, deliverable at the exact
   path, acceptance executed, falsifier attempted, honest state, return receipt, done/blocked discipline, closure
   self-check, SELF-AUDIT.
5. **Derive task items** — one line per concrete step, each with its own id (`T-01` …), each ending in an artifact, a
   command, or a decision. Derive them from the target, the acceptance and the falsifier; do not invent steps the
   brief does not support.
6. **Add optional items** as `O-*` when they help — useful, skippable without acceptance. Do not pad: an item with no
   observable end state is noise in the closure check.
7. **State the required set**: all `C-01..C-15`, exactly one role block (`W-*`, `R-*`, `N-*` or `S-*`), and every required `T-*` in the final replay.
   The snapshot's `required_ids` records the initial set; each logged `T-*` addition is required immediately. `O-*` is
   optional. Core and role ids cannot be waived. A `T-*` waiver needs orchestrator approval recorded in the task record.
8. **Write it, then reference it.** The prompt carries the skill delivery method, TODO path, initial revision and
   digest, required id list, acceptance and falsifier. Verify the assembled prompt, then capture the effective payload
   at the lane boundary; pre-launch assembly alone is not proof of receipt.
9. **Re-check before dispatch**: the harness can capture effective delivered payload; otherwise return `ADAPTER-MISSING` before spawn. Every path in the TODO exists (or is explicitly created by the lane), the owned
   file paths and branch refs are disjoint from every other ready lane, and the TODO, receipt, deliverable and scratch paths are inside
   `owned_paths`. Every branch/ref mutation is in `owned_branch_refs`. `target_access` describes permission to read/write the target; it does not grant or deny writes to
   the lane's separate owned outputs. Every dispatched lane must have `output_write: permitted` for its TODO and receipt.

### 3a. The `C-15` SELF-AUDIT block, written verbatim

`C-15` ends every receipt with `## SELF-AUDIT` (uppercase, as written). Item 7 is a **field name**, not a
prose heading, and `scripts/self-audit-lint.sh` is its only adjudicator. Write these four lines exactly:

```
7. gate-doubt:
   - verde-de-verdade: <why this green is green>
   - falta-no-gate: <a scenario a future change crosses>
   - gate-melhor: <a mechanical improvement>
```

The field name has two accepted spellings, both from `GATE_RE` (`scripts/self-audit-lint.sh:173`): a line
containing `gate-doubt:` (so `**gate-doubt:**` also passes), or `**gate-doubt**` with the closing `**`
IMMEDIATELY after the word, spaces allowed. Any other character between the word and the closing pair is
refused `GATE-DOUBT-MISSING` even when every sub-question is answered below it — the measured trap is
`7. **Gate-doubt.**`, a terminal period INSIDE the bold, which matches neither spelling. `verde-de-verdade:`
and `falta-no-gate:` are both required by the linter (one alone reads `GATE-DOUBT-SHALLOW`);
`gate-melhor:` is required by the house SELF-AUDIT map although the linter does not test it. Do not
paraphrase or reformat these lines.

## 4. Prompt block (compact)

```
role: worker | reviewer (<lens>) | integrator | scout
lane_id: <orchestrator-assigned>   mission/ticket: <ids>
target_access: read-only | write-capable   output_write: permitted   route/model/provider: <assigned>
target: <exact path / entry point>   target_revision: <immutable base/integrated revision>
workspace_root_id: <canonical root + mount identity>
todo_path: <path>   owned_paths: <path>, <path>   owned_branch_refs: <ref>, <ref>
deliverable_paths: <exact paths>   not_owned: <path>, <path>
read_paths: <path>, <path>   context: <existing artifact paths>   review_sequence: <event id or n/a>
review_inputs: <artifact refs + digests>   withheld_inputs: <refs intentionally withheld>
required skill: skills/subagent-worklist/SKILL.md v<version>  sha256: <exact-byte digest>  (delivered via <mechanism>)
task todo: <path/to/todo.md>   revision: r0   digest: <sha256>   required ids: C-01..C-15, <role ids>, <initial T-ids>
relevant skills: <0-5 names with reasons, not the catalogue; explain []>
acceptance: <command / check that must pass>   falsifier: <check that must fail if wrong>
controls: <positive> / <negative>   budget: <steps/completion>   first output <ceiling>   cancel ack <ceiling>
receipt: <path>   state to claim: spawned -> returned only
```

For the blind reviewer, `read_paths`/`review_inputs` are limited to: task/mission ids, requested outcome and scope,
frozen acceptance and falsifier, success measure where relevant, controls, exact target path and revision, reviewer
scope, and reviewer budget/skills. Exclude the worker's TODO/status, author narrative, implementation receipt, branch
summary, and all other reviews. The orchestrator creates this sanitized brief; `C-02` for this lane checks only those
enumerated fields. The refuter and red-team receive only the additional prior-review artifacts listed in their own
`review_inputs`.

## 5. Delivery and proof of load

A worker that did not receive the skill and initial TODO snapshot is not following the dispatch contract. The
dispatcher records the assembled payload before launch, then the effective delivered payload at the lane boundary as
evidence; it also records immutable r0 TODO bytes, revision/digest, exact skill bytes/digest and the initial required-id
snapshot in the existing task record. The receipt names the skill path/version/digest and TODO path/revision/digest it
read. The orchestrator independently
compares the returned final TODO and its append-only change log with the dispatch snapshot.

- Missing effective-payload evidence, digest mismatch, or missing receipt reference -> **`UNKNOWN`**. Record a
  dispatch-contract miss; `C-05` stays blocked and the lane cannot close under this contract. Re-dispatch; do not score
  the work as failed or passed.
- A lane's claim that it read an artifact is not independent proof; the orchestrator checks the saved dispatch record.

## 6. Editing the TODO

After dispatch, header fields are locked. The agent may **add, split, rename, reorder, refine, update status**, and
request a task-item waiver; it may not quietly delete one. Propose a header change to the orchestrator, which must issue
a new snapshot if accepted.

Every item change appends one row to the instantiated TODO's `## Change log` section and keeps prior rows. The row shape is the template's §5. Use a
monotonic revision sequence; do not record wall-clock timestamps:

```yaml
- {revision: r1, item_id: <ID>, action: add|split|rename|reorder|refine|status|waiver-request|applicability-request|drop-optional,
   before: <exact prior serialized item record, all fields|none>, after: <exact new serialized item record, all fields|none>,
   before_order: <integer|none>, after_order: <integer|none>, child_ids: [<split children or []>],
   reason: <what changes and why>, actor: <lane id>, approval_ref: <task-record event ref|none>, evidence: <path|none>}
```

- **Core and role ids are immutable and non-waivable.** A `waiver-request` row records a `T-*` proposal with identical
  before/after item values; it does not change the item or required set. The orchestrator records the request and its
  later approval/decline as ordered task-record events outside the lane's write set and receipt. Only after approval
  may the lane append a `status` row that marks the old `T-*` as `waived` with an approval reference binding the exact
  request event, later approval event, lane revision and item id. A replacement is a separate `add` under a new id.
  Never recycle an id; an approver name is not an approval record. `drop-optional` applies only to optional `O-*`.
- An `applicability-request` is the same two-step sequence for `conditional: true`; it asks to set `not-applicable` and
  changes no status until the orchestrator approves it in a later task-record event.
- A **split** may apply only to `T-*`. The log records `child_ids`; every child has `parent_id` set to the parent.
  Keep the parent id required; mark it done only with a receipt covering all settled children. Never split, replace or
  renumber a core or role id.
- A `status` row records exact changes to status, receipt or note. `conditional` and `parent_id` are immutable.
  `done` requires a receipt; `not-applicable` requires `conditional: true`, evidence and the approved applicability
  event; `waived` requires the approved
  two-step request. A **rename or reorder** is free, but logged — the log is what makes the final list auditable against the dispatched
  list.
- A completed item cites its receipt (`receipt: <path>#<anchor>@sha256:<64 lowercase hex>`, §6a). An unfinished item stays `blocked` (with the
  blocker named) or `open` — never blank, never deleted.

### 6a. Receipt refs — a real heading anchor and the exact bytes

A `done` receipt ref has one of three shapes:

```
<path>
<path>#<anchor>
<path>[#<anchor>]@sha256:<64 lowercase hex>
```

- **The anchor must name a real ATX heading in the report.** `## C-06` yields `c-06`: lowercase, punctuation dropped,
  whitespace runs collapsed to `-`, trailing closing hashes ignored, heading level irrelevant. Matching is exact against
  that anchor set — never a substring of the body, never a prefix of a longer heading. Two headings producing the same
  anchor are ambiguous and refused. A setext heading, a percent-encoded fragment and a renderer-prefixed fragment are
  unsupported forms: the replay stops without a verdict instead of calling them missing.
- **The digest binds the bytes you cited.** `@sha256:` plus exactly 64 lowercase hex characters, last in the ref; the
  value is the SHA-256 of the receipt file's exact bytes. A changed byte is a mismatch, not evidence. The house form is
  lowercase; the parser also accepts uppercase, never a short or malformed token.
- **Write the digest last.** Finish the report body, then compute the digest of its final bytes, then write the `done`
  rows that cite it, then run the strict replay. Editing the report afterwards invalidates every digest in it: recompute
  and update every citing row in the same pass.
- **Strict closure is a declared switch.** Under `--require-receipt-digests` an unbound `done` receipt is refused as
  `RECEIPT_DIGEST_MISSING`; without that flag an older returned TODO still replays. The lane states which mode produced
  its evidence.

### 6b. Serializing change-log values

A change-log row is one YAML flow map. A value containing `,`, `:`, `#`, `{`, `}`, `[` or `]` — or starting/ending with a
space — must be single-quoted, with an inner `'` written as `''`. `before`/`after` item records are quoted JSON strings or
inline flow maps, never bare prose.

```yaml
reason: 'split acceptance into rc and token, see T-04'
```

The unquoted counterpart is not "close enough": `reason: split acceptance into rc and token, see T-04` splits into an
entry with no key, so the row no longer parses as the twelve declared fields and replay stops without a verdict. The
comma is the delimiter measured to break this parser today; the other delimiters are tolerated unquoted here, which is
exactly why they are quoted — the log must not depend on that tolerance, and a stricter YAML reader treats `#` as a
comment and can read `{`/`[` as a nested collection. `none`, booleans and integers stay unquoted; a plain word or a
hyphenated path needs no quotes.

## 7. Status vocabulary

Use the exact item-status schema in `TODO-template.md` §6. A `done` status needs a receipt; `blocked` is terminal for
this dispatch, not a claim that the task is resolved. `not-applicable` requires the row's `conditional: true` and an
orchestrator decision in the task record. Only `T-*` can become `waived`, through the logged two-step request in §6.
There is no `attempted`, `in-progress`, `partial` or `mostly` status.

## 8. Closure check

Closure is a read, not a memory: load the **dispatch snapshot** from the existing task record and the final TODO.
Required = all `C-01..C-15` + exactly one assigned role block + every required `T-*` in the final replay. Initial
`required_ids` in r0 is a baseline, not a ceiling: logged additions are required; `O-*` is optional. Replay exact
before/after item changes from immutable r0 bytes and compare the complete result with the final TODO, including status,
receipt, note, immutable conditional flag, parent link and order. Refuse if an id
is missing, duplicated, `UNKNOWN`, `open`, `doing` or `blocked`; a `waived` task id counts as settled only when its
approval reference resolves to its matching request and a later approval event for that lane revision/item id. A
conditional `not-applicable` counts as settled only for a row marked `conditional: true` and with evidence plus the
matching later task-record approval. Every `done` receipt
must exist and identify the evidence relevant to that item; in strict mode it must also resolve its `#anchor` against one
ATX heading and bind the report's exact bytes with `@sha256:<64 lowercase hex>` (§6a). A change-log scalar carrying an
unquoted comma does not parse (§6b), so the run stops with no verdict — never a quiet reinterpretation of the row. The
replay starts from worklist rows; appending rows to the
change log is not recursively replayed.
Count rows by status and ID class; assert unique IDs and that the summed counts equal the parsed Worklist row count.

### 8a. The replay checker — dispatch mode, strict closure, and its limit

The house checker is live at `tools/worklist-replay.py`. Its `--help` is the contract; these are the two
supported invocations.

**Before dispatch** — judge the header and path declarations of the TODO you just wrote:

```
python tools/worklist-replay.py --validate-header --todo <path/to/todo.md> --repo-root <workspace-root>
```

**Before closure** — replay immutable r0 bytes to the returned TODO, binding every `done` receipt to the
exact bytes it cites:

```
python tools/worklist-replay.py --r0 <path/to/todo.r0.md> --final <path/to/todo.md> \
  --require-receipt-digests --repo-root <workspace-root>
```

Exit codes carry the verdict, never a cause: `0` PASS, `1` RED (a verdict about the TODO), `2` NO-VERDICT
(an input or instrument could not speak — not green, never reported as a pass), `3` USAGE. A `1` names its
`code=` (for example `REVISION_SEQUENCE`, `RECEIPT_DIGEST_MISSING`, `R0_NOT_PRISTINE`); a `2` names the
input it could not read. Quote the line and the rc in the closure receipt.

`python tools/worklist-close.py <card> --r0 <r0.md> --final <todo.md> [--events <events.json>] --repo <repo>`
is the full card-admission wrapper: it runs the same replay, then the conditional RSI gates and the advisory
preflight, then exactly one admission call. Use the wrapper when the unit of closure is a task card.

**Limit.** The replay proves only the recorded worklist transitions and their receipt bindings: that every
required id is present and settled, that each change-log row applies in order to the prior record, and that
each `done` receipt matches the bytes it names. It proves nothing about functional behaviour, and it is not
card admission — a PASS is compatible with code that does not work. Write "replay PASS" in the receipt,
never "the work is correct".

## 9. Failure modes this exists for

| Symptom | What actually happened | Fix |
|---|---|---|
| "Lane reported progress, no artifact" | nobody checked the deliverable path | `W-01` + `C-06` (artifact path) + `C-08` (acceptance), plus the seat check |
| "TODO shrank between dispatch and closure" | items removed without a log row | §6 append-only log; closure compares required ids |
| "Everything green, then it broke" | author's own check counted as verification | `integrated` vs `independently verified`; reviewer never approves own edits |
| "It was attempted" | attempt recorded as resolution | status vocabulary §7 — `attempted` does not exist |
| "The repair made the target worse" | a rejected spelling was written straight to the file | `CHK-L3`: lint a scratch candidate first, and write the target only after it reads `rc=0` |
| "It loaded the skill" | no dispatch payload evidence or snapshot replay | §5: absent proof is `UNKNOWN` |
| "The receipt was bound, then fixed a typo" | the digest was written before the report was final | §6a: final bytes, then digest, then the rows that cite it, then strict replay |
| "Scout returned a story, no citations" | no `path:line` evidence, so no implementer can start | `S-02` + `S-04`: the receipt names the search root, the evidence and the unresolved question |

## 10. Non-goals

This skill does not decompose work (that is the fan-out shape test in `scripts/orchestrator-protocol.md`), does not
write briefs (brief/path/seat rules in `orchestrator-protocol.md`), does not review, and does not close cards
(the project's closure control does). It produces and audits the two artifacts that make a dispatch checkable.

--- END REQUIRED SKILL ---

--- BEGIN REVIEWER TODO r0 ---
# Lane TODO — vodrip-r3-review-r1

task: TC-20261024-cross-project-debug-workflow
lane_id: vodrip-r3-review-r1
mission: Independently refute or accept the VOD.RIP corrective r3 process-tree termination timeout bound report claims and same-output writer exclusion.
role: reviewer
target_access: read-only
output_write: permitted
route_model_provider: opencode-go-3/deepseek-v4.1-flash
review_sequence: independent second-stage review after r2 findings and corrective r3 author lane
review_inputs: [vodrip-r3-review-target-manifest.json sha256=b15f64fed207085c764ed04b0829ac6c2a42be80e3eae048fe175f6157156420, vodrip-review-r2/receipt.md sha256=42684e16a7386540236dfc186e3471527d32d72e319230ac88b8f28c12133325, vodrip-corrective-r3-target-manifest.json sha256=98b9f744a705800d44ebdee340d3de548283b27fa201a89e5d9e50ab0e0e05bf]
withheld_inputs: [r3 author receipt before verdict, unrelated dirty paths, other project roots]
target: Review reducer code tests and instructions against the four r2 defects and declared acceptance.
target_revision: content_manifest_sha256=b15f64fed207085c764ed04b0829ac6c2a42be80e3eae048fe175f6157156420
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP target checkout
owned_paths: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1]
owned_branch_refs: []
deliverable_paths: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/todo.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-r3-review-r1\todo.md
not_owned: [all VOD.RIP target files, all unrelated dirty files, git index branches commits and pushes, live VOD data, credentials, other project roots]
read_paths: [AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, tools/delta_minimize.py, tests/test_delta_minimize.py, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3-target-manifest.json, I:\!manager\.agents\skills\subagent-worklist\SKILL.md, I:\!manager\.agents\skills\complete-understanding\SKILL.md, I:\!manager\.agents\skills\diagnosing-bugs\SKILL.md]
context: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3-target-manifest.json, I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md]
relevant_skills: [subagent-worklist strict reviewer TODO and closure, complete-understanding identify invoker and falsifier, diagnosing-bugs reproduce class and test falsifiers]
acceptance: Write an independent verdict per r2 defect and each material r3 claim. Inspect Windows Job Object API signatures and association timing including whether user code can spawn before assignment; determine whether degraded taskkill fallback can truthfully produce MINIMIZED; review handle cleanup and bounded return; inspect lock acquisition refusal and safety; verify non-MINIMIZED claims clear; validate owner tests and both specific mutations. Run only focused relevant checks. No full suite build index benchmark or live VOD. Report unknowns explicitly and do not edit targets.
falsifier: In a disposable copy remove job-object assignment and require the same owner delayed-marker check to go RED; remove output lock and require the same owner concurrent-writer check to go RED. If the current regression misses realistic early-spawn or degraded-host escape classify that claim as refuted or unresolved.
budget: 25 steps; completion <= 20 minutes; first output <= 90 seconds; cancellation <= 60 seconds; only one OpenCode lane active; focused module <= 75 seconds; no full suite build index benchmark or live VOD.
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md
controls: positive=run focused acceptance on exact frozen bytes and compare every r2 failure mode; negative=owner mutation controls identify the corresponding defect; reviewer does not approve its own implementation.
required_skill: I:\!manager\.agents\skills\subagent-worklist\SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-r3-review-r1
required_ids: [C-01..C-15, R-01..R-07, T-01, T-02, T-03, T-04, T-05, T-06]

## Worklist
| order | id | title | status | receipt | parent_id | conditional | note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | C-01 | Mission field set confirmed | open | none | none | false |  |
| 2 | C-02 | Task read from its own artifacts | open | none | none | false |  |
| 3 | C-03 | Readiness basis recorded | open | none | none | false |  |
| 4 | C-04 | Context paths verified to exist | open | none | none | false |  |
| 5 | C-05 | Skill and TODO delivery verified | open | none | none | false |  |
| 6 | C-06 | Deliverable written at the exact declared path | open | none | none | false |  |
| 7 | C-07 | Write-path discipline | open | none | none | false |  |
| 8 | C-08 | Acceptance executed | open | none | none | false |  |
| 9 | C-09 | Falsifier attempted | open | none | none | false |  |
| 10 | C-10 | Controls run where the claim is mechanical | open | none | none | true |  |
| 11 | C-11 | Lane state reconciled | open | none | none | false |  |
| 12 | C-12 | Change log appended for every worklist edit | open | none | none | false |  |
| 13 | C-13 | Done/blocked discipline | open | none | none | false |  |
| 14 | C-14 | Closure checked against dispatch snapshot | open | none | none | false |  |
| 15 | C-15 | Hand-back receipt written | open | none | none | false |  |
| 16 | R-01 | Lens declared | open | none | none | false |  |
| 17 | R-02 | Reviewer is not the author | open | none | none | false |  |
| 18 | R-03 | Independent ordering respected | open | none | none | false |  |
| 19 | R-04 | No self-approval | open | none | none | false |  |
| 20 | R-05 | Independent control executed or result stays `UNKNOWN` | open | none | none | false |  |
| 21 | R-06 | Correlated-error risk stated | open | none | none | false |  |
| 22 | R-07 | Verdict line present | open | none | none | false |  |
| 23 | T-01 | Read and hash frozen changed files and r2 independent receipt while withholding the r3 author receipt | open | none | none | false |  |
| 24 | T-02 | Audit tree guard Windows API signatures startup race fallback and bounded cleanup | open | none | none | false |  |
| 25 | T-03 | Audit output lock refusal report claims and prior pair preservation | open | none | none | false |  |
| 26 | T-04 | Run or independently reproduce focused CLI and mutation controls within resource bounds | open | none | none | false |  |
| 27 | T-05 | Refute or accept every r2 defect and report remaining unknowns without target edits | open | none | none | false |  |
| 28 | T-06 | Write hash-bound independent receipt and strictly replay every reviewer TODO row | open | none | none | false |  |

## Change log
changes: []

--- END REVIEWER TODO ---

