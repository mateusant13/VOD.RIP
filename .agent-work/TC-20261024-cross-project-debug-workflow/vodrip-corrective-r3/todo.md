# Lane TODO — vodrip-corrective-r3

task: TC-20261024-cross-project-debug-workflow
lane_id: vodrip-corrective-r3
mission: Fix VOD.RIP delta reducer process-tree leaks, timeout overrun and concurrent publication after independent post-fix review found surviving descendants and same-output races.
role: worker
target_access: write-capable
output_write: permitted
route_model_provider: opencode-go-3/deepseek-v4.1-flash
review_sequence: after dispatch-vodrip-review-r2 strict PASS
review_inputs: [C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r3-target-manifest.json sha256=98b9f744a705800d44ebdee340d3de548283b27fa201a89e5d9e50ab0e0e05bf, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md sha256=42684e16a7386540236dfc186e3471527d32d72e319230ac88b8f28c12133325]
withheld_inputs: [unrelated user data, credentials, other project roots]
target: tools/delta_minimize.py and tests/test_delta_minimize.py; update only VOD.RIP AGENTS and local bug-hunt/postmortem wording affected by the corrected mechanism
target_revision: content_manifest_sha256=98b9f744a705800d44ebdee340d3de548283b27fa201a89e5d9e50ab0e0e05bf
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP on volume C
owned_paths: [tools/delta_minimize.py, tests/test_delta_minimize.py, AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3]
owned_branch_refs: []
deliverable_paths: [tools/delta_minimize.py, tests/test_delta_minimize.py, AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/todo.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r3\todo.md
not_owned: [all other VOD.RIP paths, other project roots, G:\Temp and any path outside VOD.RIP, live VOD data and owner UI, git index, branches, commits, pushes, credentials]
read_paths: [AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, tools/delta_minimize.py, tests/test_delta_minimize.py, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md, I:\!manager\.agents\skills\subagent-worklist\SKILL.md, I:\!manager\.agents\skills\complete-understanding\SKILL.md, I:\!manager\.agents\skills\writing-for-agents\SKILL.md]
context: [C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r3-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md, I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md]
relevant_skills: [subagent-worklist: required editable TODO exact skill delivery and strict replay, complete-understanding: identify process invoker and falsifiers before changing tree-kill semantics, diagnosing-bugs: active process-leak and timeout defect, writing-for-agents: update only affected agent instructions]
acceptance: Add regression controls for root-exits-first descendants, stdout-held descendants, and concurrent writers to the same output directory; prove guards with focused mutations; run only tests/test_delta_minimize.py and --selftest plus bounded synthetic probes; update docs to state only measured guarantees; preserve prior verified pairs and unrelated dirty paths.
falsifier: Remove or bypass process-tree termination or output-directory exclusion in an isolated copy; the corresponding regression must go RED and a delayed descendant marker must never appear after a pristine run returns.
budget: 40 steps; completion <= 25 minutes; first output <= 90 seconds; cancellation acknowledgement <= 60 seconds; one OpenCode worker/reviewer at a time; no full suite, build, index, benchmark, or live VOD.
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md
controls: positive=each reproduced process-tree/concurrency shape is bounded and leaves one truthful report; negative=focused mutation disabling each guard makes its owner test RED; owner authorized these bounded checks in this conversation despite unrelated global continuation gates.
required_skill: skills/subagent-worklist/SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-corrective-r3
required_ids: [C-01..C-15, W-01..W-04, T-01, T-02, T-03, T-04, T-05, T-06, T-07]

## Worklist
| order | id | title | status | receipt | parent_id | conditional | note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | C-01 | Mission field set confirmed | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 2 | C-02 | Task read from its own artifacts | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 3 | C-03 | Readiness basis recorded | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 4 | C-04 | Context paths verified to exist | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 5 | C-05 | Skill and TODO delivery verified | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-05@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 6 | C-06 | Deliverable written at the exact declared path | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-06@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 7 | C-07 | Write-path discipline | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-07@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 8 | C-08 | Acceptance executed | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-08@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 9 | C-09 | Falsifier attempted | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-09@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 10 | C-10 | Controls run where the claim is mechanical | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-10@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | true |  |
| 11 | C-11 | Lane state reconciled | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-11@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 12 | C-12 | Change log appended for every worklist edit | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-12@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 13 | C-13 | Done/blocked discipline | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-13@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 14 | C-14 | Closure checked against dispatch snapshot | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-14@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 15 | C-15 | Hand-back receipt written | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-15@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 16 | W-01 | Smallest change that satisfies acceptance | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 17 | W-02 | Tests or checks written or updated per project rule | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 18 | W-03 | Mutation or revert path exercised where the ticket requires it | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | true |  |
| 19 | W-04 | No second source of truth introduced | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 20 | T-01 | Read the frozen VOD target, bug-hunt contract and r2 independent acceptance findings before editing | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 21 | T-02 | Bound and terminate descendants when the direct child exits or retains stdout | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 22 | T-03 | Prevent concurrent writers from colliding on one output directory and run id | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 23 | T-04 | Keep report fields truthful when publication fails and preserve earlier verified artifacts | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 24 | T-05 | Add focused regression tests and mutations that go RED when process-tree or output guards are removed | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-05@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 25 | T-06 | Update only VOD agent instructions that claim a mechanism or bound changed by this fix | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-06@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |
| 26 | T-07 | Run bounded focused controls, check for surviving child processes, and write a hash-bound receipt with unknowns | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-07@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0 | none | false |  |

## Change log
changes:
  - revision: r1
    item_id: C-01
    action: status
    before: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Mission field set confirmed"}'
    after: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Mission field set confirmed"}'
    before_order: 1
    after_order: 1
    child_ids: []
    reason: 'closed against the receipt; see its C-01 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r2
    item_id: C-02
    action: status
    before: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Task read from its own artifacts"}'
    after: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Task read from its own artifacts"}'
    before_order: 2
    after_order: 2
    child_ids: []
    reason: 'closed against the receipt; see its C-02 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r3
    item_id: C-03
    action: status
    before: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Readiness basis recorded"}'
    after: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Readiness basis recorded"}'
    before_order: 3
    after_order: 3
    child_ids: []
    reason: 'closed against the receipt; see its C-03 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r4
    item_id: C-04
    action: status
    before: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Context paths verified to exist"}'
    after: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Context paths verified to exist"}'
    before_order: 4
    after_order: 4
    child_ids: []
    reason: 'closed against the receipt; see its C-04 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r5
    item_id: C-05
    action: status
    before: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Skill and TODO delivery verified"}'
    after: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-05@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Skill and TODO delivery verified"}'
    before_order: 5
    after_order: 5
    child_ids: []
    reason: 'closed against the receipt; see its C-05 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r6
    item_id: C-06
    action: status
    before: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Deliverable written at the exact declared path"}'
    after: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-06@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Deliverable written at the exact declared path"}'
    before_order: 6
    after_order: 6
    child_ids: []
    reason: 'closed against the receipt; see its C-06 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r7
    item_id: C-07
    action: status
    before: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Write-path discipline"}'
    after: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-07@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Write-path discipline"}'
    before_order: 7
    after_order: 7
    child_ids: []
    reason: 'closed against the receipt; see its C-07 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r8
    item_id: C-08
    action: status
    before: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Acceptance executed"}'
    after: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-08@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Acceptance executed"}'
    before_order: 8
    after_order: 8
    child_ids: []
    reason: 'closed against the receipt; see its C-08 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r9
    item_id: C-09
    action: status
    before: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Falsifier attempted"}'
    after: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-09@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Falsifier attempted"}'
    before_order: 9
    after_order: 9
    child_ids: []
    reason: 'closed against the receipt; see its C-09 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r10
    item_id: C-10
    action: status
    before: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Controls run where the claim is mechanical"}'
    after: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-10@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Controls run where the claim is mechanical"}'
    before_order: 10
    after_order: 10
    child_ids: []
    reason: 'closed against the receipt; see its C-10 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r11
    item_id: C-11
    action: status
    before: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Lane state reconciled"}'
    after: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-11@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Lane state reconciled"}'
    before_order: 11
    after_order: 11
    child_ids: []
    reason: 'closed against the receipt; see its C-11 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r12
    item_id: C-12
    action: status
    before: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Change log appended for every worklist edit"}'
    after: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-12@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Change log appended for every worklist edit"}'
    before_order: 12
    after_order: 12
    child_ids: []
    reason: 'closed against the receipt; see its C-12 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r13
    item_id: C-13
    action: status
    before: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Done/blocked discipline"}'
    after: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-13@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Done/blocked discipline"}'
    before_order: 13
    after_order: 13
    child_ids: []
    reason: 'closed against the receipt; see its C-13 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r14
    item_id: C-14
    action: status
    before: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Closure checked against dispatch snapshot"}'
    after: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-14@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Closure checked against dispatch snapshot"}'
    before_order: 14
    after_order: 14
    child_ids: []
    reason: 'closed against the receipt; see its C-14 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r15
    item_id: C-15
    action: status
    before: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Hand-back receipt written"}'
    after: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#c-15@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Hand-back receipt written"}'
    before_order: 15
    after_order: 15
    child_ids: []
    reason: 'closed against the receipt; see its C-15 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r16
    item_id: W-01
    action: status
    before: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Smallest change that satisfies acceptance"}'
    after: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Smallest change that satisfies acceptance"}'
    before_order: 16
    after_order: 16
    child_ids: []
    reason: 'closed against the receipt; see its W-01 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r17
    item_id: W-02
    action: status
    before: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Tests or checks written or updated per project rule"}'
    after: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Tests or checks written or updated per project rule"}'
    before_order: 17
    after_order: 17
    child_ids: []
    reason: 'closed against the receipt; see its W-02 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r18
    item_id: W-03
    action: status
    before: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Mutation or revert path exercised where the ticket requires it"}'
    after: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Mutation or revert path exercised where the ticket requires it"}'
    before_order: 18
    after_order: 18
    child_ids: []
    reason: 'closed against the receipt; see its W-03 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r19
    item_id: W-04
    action: status
    before: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "No second source of truth introduced"}'
    after: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#w-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "No second source of truth introduced"}'
    before_order: 19
    after_order: 19
    child_ids: []
    reason: 'closed against the receipt; see its W-04 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r20
    item_id: T-01
    action: status
    before: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Read the frozen VOD target, bug-hunt contract and r2 independent acceptance findings before editing"}'
    after: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-01@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Read the frozen VOD target, bug-hunt contract and r2 independent acceptance findings before editing"}'
    before_order: 20
    after_order: 20
    child_ids: []
    reason: 'closed against the receipt; see its T-01 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r21
    item_id: T-02
    action: status
    before: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Bound and terminate descendants when the direct child exits or retains stdout"}'
    after: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-02@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Bound and terminate descendants when the direct child exits or retains stdout"}'
    before_order: 21
    after_order: 21
    child_ids: []
    reason: 'closed against the receipt; see its T-02 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r22
    item_id: T-03
    action: status
    before: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Prevent concurrent writers from colliding on one output directory and run id"}'
    after: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-03@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Prevent concurrent writers from colliding on one output directory and run id"}'
    before_order: 22
    after_order: 22
    child_ids: []
    reason: 'closed against the receipt; see its T-03 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r23
    item_id: T-04
    action: status
    before: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Keep report fields truthful when publication fails and preserve earlier verified artifacts"}'
    after: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-04@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Keep report fields truthful when publication fails and preserve earlier verified artifacts"}'
    before_order: 23
    after_order: 23
    child_ids: []
    reason: 'closed against the receipt; see its T-04 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r24
    item_id: T-05
    action: status
    before: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Add focused regression tests and mutations that go RED when process-tree or output guards are removed"}'
    after: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-05@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Add focused regression tests and mutations that go RED when process-tree or output guards are removed"}'
    before_order: 24
    after_order: 24
    child_ids: []
    reason: 'closed against the receipt; see its T-05 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r25
    item_id: T-06
    action: status
    before: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Update only VOD agent instructions that claim a mechanism or bound changed by this fix"}'
    after: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-06@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Update only VOD agent instructions that claim a mechanism or bound changed by this fix"}'
    before_order: 25
    after_order: 25
    child_ids: []
    reason: 'closed against the receipt; see its T-06 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'
  - revision: r26
    item_id: T-07
    action: status
    before: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Run bounded focused controls, check for surviving child processes, and write a hash-bound receipt with unknowns"}'
    after: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md#t-07@sha256:61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0", "status": "done", "title": "Run bounded focused controls, check for surviving child processes, and write a hash-bound receipt with unknowns"}'
    before_order: 26
    after_order: 26
    child_ids: []
    reason: 'closed against the receipt; see its T-07 section'
    actor: vodrip-corrective-r3
    approval_ref: none
    evidence: '.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md'

