# VOD.RIP corrective r4 blind independent review — OpenCode Go4 / DeepSeek V4.1 Flash

The previous Go6 attempt returned a provider weekly-quota error before any review work or target edit; this lane is the allowed Go4 fallback. Required subagent-worklist skill SHA-256 $((Get-FileHash I:\!manager\.agents\skills\subagent-worklist\SKILL.md C:\Users\Administrador\.agents\skills\complete-understanding\SKILL.md C:\Users\Administrador\.agents\skills\diagnosing-bugs\SKILL.md[0] -Algorithm SHA256).Hash.ToLower()). Frozen TODO SHA-256 $((Get-FileHash C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-r4-review-r2\todo.r0.md -Algorithm SHA256).Hash.ToLower()); snapshot SHA-256 $((Get-FileHash C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-r4-review-r2\dispatch-snapshot.json -Algorithm SHA256).Hash.ToLower()). Target manifest SHA-256 $((Get-FileHash C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r4-target-manifest.json -Algorithm SHA256).Hash.ToLower()); r3 independent findings receipt SHA-256 $((Get-FileHash C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-r3-review-r1\receipt-r1.md -Algorithm SHA256).Hash.ToLower()).

## Mission

$(@{schema=manager-worklist-spec/1; lane_id=vodrip-r4-review-r2; role=reviewer; out_dir=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2; receipt=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md; header=; task_items=System.Object[]; required_extra=System.Object[]}.header.mission)

## Acceptance and limits

Independently verify all five current target hashes against the frozen manifest and audit: A) a second-pair replace failure preserves the prior verified minimal/neighbor pair and report commit semantics; B) process-tree membership is established before child user code can execute, including a 0.5s assignment-delay mutation; C) inability to create/assign the robust job guard never reports MINIMIZED and never falls back to a false success; D) WinAPI HANDLE declarations use pointer-width signatures; E) all four r2 defects remain fixed and the focused selftest/module controls can turn red for the matching defects. Read the r3 reviewer findings but withhold the r4 author receipt. Use only focused checks, mutation probes in reviewer-owned scratch, and strict worklist replay; report claim verdicts and unknowns. Do not edit target paths.

Use only reviewer-owned files under $(@{schema=manager-worklist-spec/1; lane_id=vodrip-r4-review-r2; role=reviewer; out_dir=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2; receipt=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md; header=; task_items=System.Object[]; required_extra=System.Object[]}.out_dir). The r4 author receipt stays withheld until after the independent verdict. Check the shared performance gate first and acquire one light lease for this review if available. If it refuses, continue with static review and only the smallest bounded check; do not wait for permission. Do not run a full suite, build, index, benchmark, live VOD, or broad mutation sweep. Keep one OpenCode lane active. Strictly replay the reviewer TODO before closure. Record all verdicts, falsifiers, tool results, unknowns, and required SELF-AUDIT in $(@{schema=manager-worklist-spec/1; lane_id=vodrip-r4-review-r2; role=reviewer; out_dir=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2; receipt=.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md; header=; task_items=System.Object[]; required_extra=System.Object[]}.receipt).

## Required skill: subagent-worklist

---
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


## Skill: complete-understanding

---
name: complete-understanding
description: The deep protocol for understanding a problem COMPLETELY before changing anything. Use at the start of any non-trivial task (implementation, audit, refactor, review, exploration), and whenever you catch yourself about to act on a plausible guess. It tells you what to read, in what order, how to prove you understood (restate, cite file:line, name the invoker, name your falsifier, list what you have NOT read), and how to tell "I understand" from "I have a plausible guess". Do NOT use it as a substitute for running the work or for a reviewer's independent check — it disciplines understanding, it does not replace evidence.
license: MIT
allowed-tools: read, grep, find, ls, bash
---

# complete-understanding — "I understand" is a claim, and it needs a receipt

This skill is a **step-by-step with checkboxes**, not advice. Its whole purpose is to
separate two states that feel identical from the inside:

- **"I understand the problem"** — you can name the mechanism, its invoker, and the
  observation that would prove you wrong; you can list what you have NOT read.
- **"I have a plausible guess"** — a story that fits the filename and the first grep
  hit, with no falsifier attached.

Agents fail at the second while believing the first. Every rule below exists because a
measured failure produced it. The sources are named at the bottom; the substance is
adapted from the owner's own superharness corpus, not invented here.

---

## Phase 0 — Before reading anything: state the question

- [ ] **0.1** Write the problem in ONE sentence, in your own words. If you cannot, you
      do not yet know what you were asked, and no amount of reading fixes that.
- [ ] **0.2** Write the **outcome the requester wants**, not the action they named.
      ("Make the tests pass" and "the suite must not lie" are different problems.)
- [ ] **0.3** Write the **scope**: which paths/modules are in play, and which are
      explicitly out. State the boundary; you will need it in Phase 3.
- [ ] **0.4** Write **what you already believe** and mark it `BELIEF` (not fact). You
      will check each one in Phase 1. An unchecked belief carried into Phase 3 is the
      most common way a correct-looking change lands on the wrong mechanism.

> Do not skip 0.4 because it feels obvious. A belief you never wrote down is a belief
> you never tested, and you will report it as if you had.

---

## Phase 1 — Read, in this order

Order matters: each step tells you what to read next, and each step is cheap to redo.

1. **The request itself, verbatim.** Not a summary of it. If the request is a file,
   read the file.
2. **The entry point the request names.** The file/command/function the requester
   touched or pointed at.
3. **WHOLE files, not grep windows.** The owner's rule is explicit: *read whole files
   so nothing slips past.* A grep hit shows you a line; it does not show you the
   condition that guards it, the flag that inverts it, or the `catch` above it. Read
   the file end to end. Only sample when the file is genuinely huge — and when you
   sample, say so (Phase 2.5).
4. **The callers, one level out.** Grep the symbol/path you are about to change,
   **excluding the artifact's own file and its tests**. Zero hits outside its own file
   means it may be built-but-not-wired: your change delivers nothing. Cite the invoker
   as `path:line`.
5. **The tests that touch it**, if any — they are the repo's own statement of intended
   behaviour, and they are cheaper to read than to guess.
6. **The config/state that selects behaviour at runtime** — the flag, env var, or
   registry entry that decides which branch is live. Cite the KEY, not a line number,
   for files that grow.

- [ ] **1.1** I read the request verbatim, not a paraphrase.
- [ ] **1.2** I read the whole of every file in scope (or I listed which ones I only
      sampled, in Phase 2.5).
- [ ] **1.3** For anything I intend to change, I found the **invoker** and I have its
      `path:line`. If I found none, I wrote "no invoker found" and treated the change
      as possibly unreachable.
- [ ] **1.4** I did not infer config from error text. Error text describes the failure,
      not the setting; the setting is read from the file that holds it.
- [ ] **1.5** Any reading I turned into a claim carries: **scale** (units + normal
      range), **convention** (timezone, path root, flag polarity), **alternative** (one
      other interpretation of the same bytes and what rules it out), and **expiry**
      (when measured, what re-verifies it). Timestamps are UTC unless proven otherwise.
- [ ] **1.6** Absence claims state the search: the exact glob/grep, the root, and when.
      "No X exists" without the query that found nothing is not a finding.

---

## Phase 2 — The proof of understanding (the checkpoint)

You are not allowed to move to Phase 3 until every line below is filled in **in
writing**. This is the part agents skip, and it is the entire skill.

- [ ] **2.1 RESTATE.** The problem in one sentence, plus the outcome wanted. (From 0.1/0.2.)
- [ ] **2.2 MECHANISM.** Which `path:line` decides the behaviour I am about to change,
      and *why* that line decides it — the condition, the flag, the data it reads.
- [ ] **2.3 INVOKER.** What calls the thing I am changing: `path:line`. Or "none found,
      therefore unreachable / dead code".
- [ ] **2.4 FALSIFIER.** The single observation that would prove my understanding
      WRONG, named **before** I run anything, plus the command that would produce it.
      Example: *"if `grep -c 'x' f.ts` returns 0, my story about the guard is wrong."*
      If no observation could falsify it, I do not have an understanding — I have a
      tautology. Write `FALSIFIER: NONE` and the status is `PLAUSIBLE GUESS`.
- [ ] **2.5 NOT-READ / NOT-RUN.** An explicit list of what I have NOT read, NOT run,
      NOT verified. Empty is allowed only if it is *true* and I say why.
- [ ] **2.6 DISTINGUISH.** I state which of these two I am in, using the exact words:
      - **I UNDERSTAND** — 2.2, 2.3, 2.4 and 2.5 are all filled and non-vacuous.
      - **I HAVE A PLAUSIBLE GUESS** — any of them is missing, hand-waved, or would
        not change my behaviour if it were false.
      A plausible guess is not forbidden. **Acting on it while calling it understanding
      is.** If I am in the second state, the next action is more reading (Phase 1), or
      a request for the missing information — not an edit.

### The test that separates the two states

Ask: *"what would I see if I am wrong?"*

- If you can answer with a command and an expected output → **I UNDERSTAND**.
- If the only answer is "it wouldn't work" or "it would error" → **PLAUSIBLE GUESS**.

A second, harsher test: **can a different instrument than mine disagree with me?**
If the only thing that can confirm your story is your own re-reading of your own
notes, you are `UNPROVEN`, and `UNPROVEN` never counts as approval.

---

## Phase 3 — Act, minimally

- [ ] **3.1** State the **blast radius**: everything that could be affected by the
      change — callers, data, config, other agents, the shared doc set. If you cannot
      name it, you have not finished Phase 1.
- [ ] **3.2** State the **dry run**: how the change can be exercised without committing
      to it (a read-only run, a `--check`, a probe, a diff-only pass). Dry-run and
      blast-radius are the default on every code change, not a courtesy.
- [ ] **3.3** Make the **smallest change** that satisfies the problem. One step at a
      time. If two links interact, enable ONE, verify, then the next — two at once
      produces an effect neither explains.
- [ ] **3.4** Verify after every edit: grep/read back the result at the boundary, not
      in the middle. A success message, an exit code, or an mtime is mid-path; the
      boundary is what the requester actually consumes.
- [ ] **3.5** Prefer an existing mechanism over a new one. Adapting a working artefact
      beats authoring from zero — the owner's standing rule.
- [ ] **3.6** If you noticed a defect while reading: fix it same-turn only if it is
      small, safe, and inside your blast radius. Otherwise name it `path:line` as an
      unresolved item. A defect you noticed and did not mention is a process failure.

---

## Phase 4 — Report

- [ ] **4.1** Every claim carries its receipt: the exact command and its observed
      output, pasted. A claim without a receipt is a lie even when it happens to be
      true.
- [ ] **4.2** Evidence is a claim until you OPEN it. If you are promoting someone
      else's `file:line` into your report, open the file first. A perfectly formatted
      citation can point at the wrong section.
- [ ] **4.3** One number, one source: every quantity carries a method and a date.
- [ ] **4.4** No false greens. Never write "done", "fixed", "passes", or "green"
      without the command and its output directly above it. If the only instrument
      available is your own, the verdict is `UNVERIFIED`.
- [ ] **4.5** Distinguish the three states explicitly: **WORKING** / **FAILED** /
      **UNKNOWN**. Do not collapse UNKNOWN into either neighbour.
- [ ] **4.6** Report the Phase 2 checkpoint (restate, mechanism, invoker, falsifier,
      not-read) in the output. The reader must be able to re-derive your understanding
      without re-reading your files.
- [ ] **4.7** Paste your ticked checklist. An unticked box is reported as `UNVERIFIED`
      or as `SKIPPED + why` — never silently omitted.

---

## Anti-patterns (all measured; each one is a Phase-2 omission)

1. **Plausible guess reported as understanding.** The story fits the filename and the
   first grep hit. No mechanism line, no invoker, no falsifier.
2. **Grep-window reading.** You read the 20 lines around the hit and missed the flag
   that inverts them, the `catch` that swallows the error, or the second call site.
3. **Absence read as absence-of-everything.** "No job in the table" is not "the lane is
   dead"; "no caller found" is not "nothing calls it". State the query and the root, and
   remember the instrument may be designed not to show what you asked about.
4. **Metadata as content.** `stat` mtime answers "when was it touched", never "what
   changed" and never "is it alive". Use content comparison for content, and a live
   roster/transcript for liveness.
5. **Built is not wired.** The file exists, is tested, and is merged — and nothing calls
   it. Reachability is a separate claim requiring an invoker `path:line` and a sha.
6. **Acknowledged is not activated.** A successful operation ("executed") is not an
   effective one ("the effect happened"). Name the activation path end to end, and
   observe on the same surface the requester touches.
7. **Single-arm proof.** A positive control alone is `UNPROVEN`. You also need the
   negative arm: the same shape with the change ABSENT, behaving differently.
8. **The author's instrument.** If only you can confirm your own change, the verdict
   is `UNPROVEN`, not "passed". 75.3% of self-tests in the source house could not
   falsify their author's assumption.
9. **Declared number with no judge.** A budget/threshold written down that nothing
   compares against measurement is worse than no number: it looks like rigour.
10. **Silent unticked box.** Skipping a checklist item without saying so is the
    failure this whole skill exists to catch.

---

## Sources (the superharness corpus this is adapted from)

Substance adapted, not copied wholesale. Each rule above traces to one of these:

| File | What was taken |
|---|---|
| `G:/superharness/.agents/skills/read-before-concluding/SKILL.md` | scale/convention/alternative/expiry on every reading; absence claims state path+root; content beats metadata; never infer config from error text; UTC; stale-snapshot expiry. -> Phase 1.4-1.6, anti-patterns 3-4 |
| `G:/superharness/.agents/skills/wiring-audit/SKILL.md` | exists is not runs; grep callers excluding the artifact's own file; cite the invoker `file:line`; stamp the sha; check the loader path; the WIRED/UNWIRED/UNVERIFIABLE ladder. -> Phase 1.3, 2.3, anti-pattern 5 |
| `G:/superharness/.agents/skills/activation-proof/SKILL.md` | executed is not effective; name the activation path and the surface the owner touches; name the falsifier BEFORE running; one link at a time; positive+negative arm; the author's instrument is not proof; `UNPROVEN` is never approval. -> Phase 3.3-3.4, anti-patterns 6-8 |
| `G:/superharness/.agents/skills/lane-liveness-census/SKILL.md` | the three-instrument order before a dead/stalled verdict; an instrument that is designed not to show something is not evidence of absence; default NOT-FINISHED until proven; ask the subject as the cheapest ground truth. -> Phase 1.6, anti-pattern 3 |
| `G:/superharness/.agents/skills/guard-authoring/SKILL.md` | the phase ladder itself: decide, understand, prove both directions, minimal change, use cases, edge cases, independent review, close declaring the time; declared-vs-measured budgets; the three-door closure (NAO-ENTREGUE / ENTREGUE-NAO-WIRED / WIRED-NAO-PROVADO / OK). -> the Phase 0-4 shape, anti-patterns 7, 9 |
| `G:/superharness/AGENTS.md` | essentials-plus-indexes (why this protocol is a skill and only a checklist is auto-loaded); evidence is a claim until you open it; one number one source; verify after every edit; surface-never-suppress; hunt-don't-fix-on-sight; git log is source of truth. -> Phase 3.6, 4.2-4.5 |

**Overlap, stated so this skill does not duplicate:** it does not repeat the guard
runbook, does not re-teach reachability (that is `wiring-audit`), does not re-teach
reading an instrument's output (`read-before-concluding`), and does not replace an
independent reviewer. What is *here* is the order of the decisions and the checkpoint
that decides when understanding is real.


## Skill: diagnosing-bugs

---
name: diagnosing-bugs
description: Diagnosis loop for hard bugs and performance regressions. Use when the user says "diagnose"/"debug this", or reports something broken/throwing/failing/slow.
---

# Diagnosing Bugs

A discipline for hard bugs. Skip phases only when explicitly justified.

When exploring the codebase, read `GLOSSARY.md` (if it exists) to get a clear mental model of the relevant modules, and check ADRs in the area you're touching.

## Redact

This skill has you show commands, outputs and captured artifacts. **Redact every secret first**: write `<REDACTED>` in its place. Build loops against env vars, so the credential stays in the environment rather than in what you show. Captured artifacts carry auth headers: quote only the lines that carry the signal.

If the redacted output is not enough to diagnose the bug, say so and ask the user.

## Phase 1: Build a feedback loop

**This is the skill.** Everything else is mechanical. If you have a **tight** pass/fail signal for the bug (one that goes red on _this_ bug), you will find the cause; bisection, hypothesis-testing, and instrumentation all just consume it. If you don't have one, no amount of staring at code will save you.

Spend disproportionate effort here. **Be aggressive. Be creative. Refuse to give up.**

### Ways to construct one, in roughly this order

1. **Failing test** at whatever seam reaches the bug: unit, integration, e2e.
2. **Curl / HTTP script** against a running dev server.
3. **CLI invocation** with a fixture input, diffing stdout against a known-good snapshot.
4. **Headless browser script** (Playwright / Puppeteer) that drives the UI and asserts on DOM/console/network.
5. **Replay a captured trace.** Save a real network request / payload / event log to disk; replay it through the code path in isolation.
6. **Throwaway harness.** Spin up a minimal subset of the system (one service, mocked deps) that exercises the bug code path with a single function call.
7. **Property / fuzz loop.** If the bug is "sometimes wrong output", run 1000 random inputs and look for the failure mode.
8. **Bisection harness.** If the bug appeared between two known states (commit, dataset, version), automate "boot at state X, check, repeat" so you can `git bisect run` it.
9. **Differential loop.** Run the same input through old-version vs new-version (or two configs) and diff outputs.
10. **HITL bash script.** Last resort. If a human must click, drive _them_ with `scripts/hitl-loop.template.sh` so the loop is still structured. Captured output feeds back to you.

Build the right feedback loop, and the bug is 90% fixed.

### Tighten the loop

Treat the loop as a product. Once you have _a_ loop, **tighten** it:

- Can I make it faster? (Cache setup, skip unrelated init, narrow the test scope.)
- Can I make the signal sharper? (Assert on the specific symptom, not "didn't crash".)
- Can I make it more deterministic? (Pin time, seed RNG, isolate filesystem, freeze network.)

A 30-second flaky loop is barely better than no loop; a 2-second deterministic one is tight, a debugging superpower.

### Non-deterministic bugs

The goal is not a clean repro but a **higher reproduction rate**. Loop the trigger 100×, parallelise, add stress, narrow timing windows, inject sleeps. A 50%-flake bug is debuggable; 1% is not, so keep raising the rate until it's debuggable.

### When you genuinely cannot build a loop

Stop and say so explicitly. List what you tried. Ask the user for: (a) access to whatever environment reproduces it, (b) a redacted captured artifact (HAR file, log dump, core dump, screen recording with timestamps), or (c) permission to add temporary production instrumentation. Do **not** proceed to hypothesise without a loop.

### Completion criterion: a tight loop that goes red

Phase 1 is done when the loop is **tight** and **red-capable**: you can name **one command** (a script path, a test invocation, a curl) that you have **already run at least once** (show the invocation and its output, redacted), and that is:

- [ ] **Red-capable**: it drives the actual bug code path and asserts the **user's exact symptom**, so it can go red on this bug and green once fixed. Not "runs without erroring"; it must be able to _catch this specific bug_.
- [ ] **Deterministic**: same verdict every run (flaky bugs: a pinned, high reproduction rate, per above).
- [ ] **Fast**: seconds, not minutes.
- [ ] **Agent-runnable**: you can run it unattended; a human in the loop only via `scripts/hitl-loop.template.sh`.

If you catch yourself reading code to build a theory before this command exists, **stop: jumping straight to a hypothesis is the exact failure this skill prevents.** No red-capable command, no Phase 2.

## Phase 2: Reproduce + minimise

Run the loop. Watch it go red as the bug appears.

Confirm:

- [ ] The loop produces the failure mode the **user** described, not a different failure that happens to be nearby. Wrong bug = wrong fix.
- [ ] The failure is reproducible across multiple runs (or, for non-deterministic bugs, reproducible at a high enough rate to debug against).
- [ ] You have captured the exact symptom (error message, wrong output, slow timing) so later phases can verify the fix actually addresses it.

### Minimise

Once it's red, shrink the repro to the **smallest scenario that still goes red**. Cut inputs, callers, config, data, and steps **one at a time**, re-running the loop after each cut, and keep only what's load-bearing for the failure.

Why bother: a minimal repro shrinks the hypothesis space in Phase 3 (fewer moving parts left to suspect) and becomes the clean regression test in Phase 5.

Done when **every remaining element is load-bearing**: removing any one of them makes the loop go green.

Do not proceed until you have reproduced **and** minimised.

## Phase 3: Hypothesise

Generate **3–5 ranked hypotheses** before testing any of them. Single-hypothesis generation anchors on the first plausible idea.

Each hypothesis must be **falsifiable**: state the prediction it makes.

> Format: "If <X> is the cause, then <changing Y> will make the bug disappear / <changing Z> will make it worse."

If you cannot state the prediction, the hypothesis is a vibe: discard or sharpen it.

**Show the ranked list to the user before testing.** They often have domain knowledge that re-ranks instantly ("we just deployed a change to #3"), or know hypotheses they've already ruled out. Cheap checkpoint, big time saver. Don't block on it; proceed with your ranking if the user is AFK.

## Phase 4: Instrument

Each probe must map to a specific prediction from Phase 3. **Change one variable at a time.**

Tool preference:

1. **Debugger / REPL inspection** if the env supports it. One breakpoint beats ten logs.
2. **Targeted logs** at the boundaries that distinguish hypotheses.
3. Never "log everything and grep".

**Tag every debug log** with a unique prefix, e.g. `[DEBUG-a4f2]`. Cleanup at the end becomes a single grep. Untagged logs survive; tagged logs die.

**Perf branch.** For performance regressions, logs are usually wrong. Instead: establish a baseline measurement (timing harness, `performance.now()`, profiler, query plan), then bisect. Measure first, fix second.

## Phase 5: Fix + regression test

Write the regression test **before the fix**, but only if there is a **correct seam** for it.

A correct seam is one where the test exercises the **real bug pattern** as it occurs at the call site. If the only available seam is too shallow (single-caller test when the bug needs multiple callers, unit test that can't replicate the chain that triggered the bug), a regression test there gives false confidence.

**If no correct seam exists, that itself is the finding.** Note it. The codebase architecture is preventing the bug from being locked down. Flag this for the next phase.

If a correct seam exists:

1. Turn the minimised repro into a failing test at that seam.
2. Watch it fail. If you forced the red by mutating code or a fixture, `diff` against a pristine copy to prove the mutation landed before you trust it.
3. Apply the fix.
4. Watch it pass.
5. Re-run the Phase 1 feedback loop against the original (un-minimised) scenario.

## Phase 6: Cleanup

Required before declaring done:

- [ ] Original repro no longer reproduces (re-run the Phase 1 loop)
- [ ] Regression test passes (or absence of seam is documented)
- [ ] All `[DEBUG-...]` instrumentation removed (`grep` the prefix)
- [ ] Throwaway prototypes deleted (or moved to a clearly-marked debug location)
- [ ] The hypothesis that turned out correct is stated in the commit / PR message, so the next debugger learns


--- FROZEN REVIEWER TODO r0 (verbatim) ---

# Lane TODO — vodrip-r4-review-r2

task: TC-20261024-cross-project-debug-workflow
lane_id: vodrip-r4-review-r2
mission: Independently audit and try to refute VOD.RIP corrective r4 claims about transactional pair preservation, process-tree assignment before user code, degraded guard refusal, and pointer-width WinAPI declarations.
role: reviewer
target_access: read-only
output_write: permitted
route_model_provider: opencode-go-4/deepseek-v4.1-flash
review_sequence: Go4 fallback after Go6 returned weekly quota before response; blind review after r4 author closeout and r3 reviewer findings; r4 author receipt withheld
review_inputs: [vodrip-corrective-r4-target-manifest.json sha256=b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c, vodrip-r3-review-r1/receipt-r1.md sha256=04b444d7695c1fe1ab2d19d65568f4313e79e8387b69bfde7b6604e7a3ce8e62, vodrip-corrective-r4/todo.r0.md sha256=1aad6331d53a917c02684bb4fe92d6adfe1535a44903ff555d7a2ec82c5c23ec]
withheld_inputs: [vodrip-corrective-r4/receipt-r4.md until the blind verdict is written, unrelated dirty paths, other project roots]
target: Review the exact r4 source/test/instruction files against the r3 independent findings and frozen acceptance; do not edit target files.
target_revision: content_manifest_sha256=b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP target checkout
owned_paths: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2]
owned_branch_refs: []
deliverable_paths: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/todo.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-r4-review-r2\todo.md
not_owned: [all VOD.RIP target source/tests/AGENTS/skills, all unrelated dirty files, git index branches commits and pushes, live VOD data, credentials, other project roots]
read_paths: [AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, tools/delta_minimize.py, tests/test_delta_minimize.py, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.r0.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md, I:\!manager\.agents\skills\subagent-worklist\SKILL.md, I:\!manager\.agents\skills\complete-understanding\SKILL.md, I:\!manager\.agents\skills\diagnosing-bugs\SKILL.md]
context: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.r0.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md, I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md]
relevant_skills: [subagent-worklist strict reviewer TODO and closure, complete-understanding identify invoker and falsifier, diagnosing-bugs reproduce defect classes and falsify fixes]
acceptance: Independently verify all five current target hashes against the frozen manifest and audit: A) a second-pair replace failure preserves the prior verified minimal/neighbor pair and report commit semantics; B) process-tree membership is established before child user code can execute, including a 0.5s assignment-delay mutation; C) inability to create/assign the robust job guard never reports MINIMIZED and never falls back to a false success; D) WinAPI HANDLE declarations use pointer-width signatures; E) all four r2 defects remain fixed and the focused selftest/module controls can turn red for the matching defects. Read the r3 reviewer findings but withhold the r4 author receipt. Use only focused checks, mutation probes in reviewer-owned scratch, and strict worklist replay; report claim verdicts and unknowns. Do not edit target paths.
falsifier: In disposable copies, remove transactional restore and require the pair preservation control RED; remove pre-execution job assignment and require first-instruction descendant marker control RED; force job creation/assignment failure and require UNKNOWN/refusal rather than MINIMIZED; alter HANDLE type/signature and require declaration/control check RED. A natural 0/6 race is not proof; use a deterministic startup barrier.
budget: 20 minutes; first output <= 90 seconds; cancellation <= 60 seconds; one OpenCode lane active; focused module <= 90 seconds; no full suite, build, index, benchmark, live VOD, or broad mutation sweep.
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r4-review-r2/receipt-r2.md
controls: positive=focused exact-target acceptance plus independent command/probe evidence; negative=each listed targeted mutation makes the corresponding control fail; author does not approve own implementation.
required_skill: I:\!manager\.agents\skills\subagent-worklist\SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-r4-review-r2
required_ids: [C-01..C-15, R-01..R-07, T-01, T-02, T-03, T-04, T-05, T-06, T-07, T-08]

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
| 23 | T-01 | Hash target paths against the frozen r4 manifest and read the r3 reviewer receipt while withholding r4 author receipt | open | none | none | false |  |
| 24 | T-02 | Audit failed second pair replace rollback report commit point and archive consistency | open | none | none | false |  |
| 25 | T-03 | Audit process membership-before-user-code with deterministic first-instruction and delayed-assignment controls | open | none | none | false |  |
| 26 | T-04 | Audit job creation/assignment failure and verify no degraded success or surviving descendants | open | none | none | false |  |
| 27 | T-05 | Verify pointer-width WinAPI declarations and bounded handle/job cleanup | open | none | none | false |  |
| 28 | T-06 | Recheck original r2 defect fixes with only focused module and selftest | open | none | none | false |  |
| 29 | T-07 | Run targeted independent falsifiers and report remaining host-bound unknowns | open | none | none | false |  |
| 30 | T-08 | Write blind independent receipt and strictly replay every reviewer TODO row | open | none | none | false |  |

## Change log
changes: []
