You are the implementation worker `vodrip-corrective-r4` in the VOD.RIP project. Use only `opencode-go-4/deepseek-v4.1-flash`.

Start with the complete-understanding method: read frozen inputs, trace the production CLI and every current pair consumer, state expected behavior, and name the exact falsifier before editing. The independent r3 reviewer proved the original four fixes work, but refuted three added claims: the previous pair can be split when the second replacement fails; a direct child can run and spawn before job assignment; and a degraded `taskkill` guard can return `MINIMIZED` with four live descendants. The Windows `CreateJobObjectW` return type is also untyped. Fix these defects, not only their descriptions.

Use the smallest mechanism that preserves existing consumers. For pair publication, stage and fault-inject failure on the second write; preserve the previous verified pair or switch to one atomic authoritative generation pointer if consumers support that. For the Windows tree guard, establish job membership before any oracle code can execute and correctly declare pointer-width API signatures. If robust job assignment is unavailable, return an explicit UNKNOWN/refusal, never `MINIMIZED` under `taskkill`/`none`. Add owner tests and specific mutations for each invariant. Update docs and AGENTS only where measured guarantees change. Keep POSIX and cancellation UNKNOWN unless proven.

Read the r3 author receipt and independent review receipt before editing. No full suite, app, live VOD, build, index or benchmark. Run only the bounded focused test module and selftest plus narrowly necessary probes. Keep scratch inside the lane, preserve all unrelated dirty work, no commit/push. If a better design is materially safer, send `[OPINION] current plan vs proposed: ...; request approval` before scope changes. Strictly update the attached TODO append-only, write `receipt-r4.md` with commands/rcs/unknowns, replay all required IDs with receipt digests, and end with `## SELF-AUDIT`.

Required skill source: `I:\!manager\.agents\skills\subagent-worklist\SKILL.md` v1.1.3 SHA-256 `c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd`. The exact TODO is attached from `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.r0.md`, SHA-256 `1aad6331d53a917c02684bb4fe92d6adfe1535a44903ff555d7a2ec82c5c23ec`; snapshot SHA-256 `f856ccc17d20258716db98649a6f20592b77c9e6eaa11837b952309a5ffa6920`. Target manifest SHA-256 `b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c`. Required IDs: C-01..C-15, W-01..W-04, T-01..T-08.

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

