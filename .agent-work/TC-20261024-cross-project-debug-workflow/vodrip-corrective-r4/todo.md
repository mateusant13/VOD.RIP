# Lane TODO — vodrip-corrective-r4

task: TC-20261024-cross-project-debug-workflow
lane_id: vodrip-corrective-r4
mission: Correct the three independent-review escapes in VOD.RIP r3: partial pair publication, process execution before Job Object assignment, and false MINIMIZED results after guard degradation; type Windows handles correctly.
role: worker
target_access: write-capable
output_write: permitted
route_model_provider: opencode-go-4/deepseek-v4.1-flash
review_sequence: after corrective r3 and independent r3 review; independent r4 reviewer required after author receipt
review_inputs: [vodrip-corrective-r4-target-manifest.json sha256=b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c, vodrip-corrective-r3/receipt-r3.md sha256=61dff91babb84cb619aa2de76d171a50988eb945ef25b819a5158475673cffe0, vodrip-r3-review-r1/receipt-r1.md sha256=04b444d7695c1fe1ab2d19d65568f4313e79e8387b69bfde7b6604e7a3ce8e62, vodrip-r3-review-target-manifest.json sha256=b15f64fed207085c764ed04b0829ac6c2a42be80e3eae048fe175f6157156420]
withheld_inputs: [unrelated VOD.RIP dirty paths, live VOD data, credentials, other project roots]
target: VOD.RIP bounded Delta Debugging CLI and its local instructions and focused test module.
target_revision: content_manifest_sha256=b7d8c044df66178d4af6be66257eb8c3f19dbbde7fd3474b1acd7203849b513c
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP checkout
owned_paths: [tools/delta_minimize.py, tests/test_delta_minimize.py, AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4]
owned_branch_refs: []
deliverable_paths: [tools/delta_minimize.py, tests/test_delta_minimize.py, AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/todo.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r4\todo.md
not_owned: [all other VOD.RIP paths, G:\Temp and paths outside the VOD.RIP root, git index branches commits and pushes, live VOD data and owner UI, credentials, other project roots]
read_paths: [AGENTS.md, .agents/skills/bug-hunt/SKILL.md, .agents/skills/postmortem/SKILL.md, tools/delta_minimize.py, tests/test_delta_minimize.py, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-corrective-r4-target-manifest.json, I:\!manager\.agents\skills\subagent-worklist\SKILL.md, I:\!manager\.agents\skills\complete-understanding\SKILL.md, I:\!manager\.agents\skills\diagnosing-bugs\SKILL.md, I:\!manager\.agents\skills\writing-for-agents\SKILL.md]
context: [.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4-target-manifest.json, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-r3-review-r1/receipt-r1.md, .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r3/receipt-r3.md, I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md]
relevant_skills: [subagent-worklist exact TODO and strict closure, complete-understanding trace invocation and failure mode, diagnosing-bugs falsify hard runtime defect, writing-for-agents keep measured platform claims accurate]
acceptance: First understand and inspect existing consumers of the `minimal.txt` and `neighbor.txt` pair. Fix the measured failure where the second top-level replace fails after the first one has overwritten a prior verified result; a failed publication must preserve the prior verified pair or switch to a single atomic authoritative pointer/generation if current consumers support that contract. Do not claim pair atomicity without a targeted failure-injection control. Make the Windows oracle unable to execute user code or spawn descendants before the Job Object is assigned; correct `ctypes` handle return and argument types. If the robust Windows guard cannot be created or assigned, do not return `MINIMIZED` under `taskkill` or `none`; use an explicit UNKNOWN/refusal with `tree_guard` diagnostic. Add focused owner controls and specific mutations for pair commit, assignment barrier, and degraded guard. Update docs to distinguish measured guarantees from platform unknowns. Run only `py -3 tests/test_delta_minimize.py` and `py -3 tools/delta_minimize.py --selftest` plus any narrower probe needed; no full suite build index benchmark live VOD or out-of-root scratch. Preserve unrelated dirty work and do not commit.
falsifier: Inject failure after the first pair replacement and prove the old pair remains byte-identical; remove the pre-execution job assignment barrier and require the immediate-descendant marker owner control to go RED; force `_win_job()` to return None and prove the run cannot report MINIMIZED. Restore controls and show the positive arms pass.
budget: 30 steps; completion <= 25 minutes; first output <= 90 seconds; cancellation acknowledgement <= 60 seconds; one active OpenCode worker; focused module <= 90 seconds; no full suite build index benchmark live VOD or external scratch.
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
controls: positive=the old pair remains intact on second-write failure; a child cannot run user code before robust job assignment; degraded guard returns UNKNOWN; negative=each named owner mutation turns its own control RED for the matching observable.
required_skill: I:\!manager\.agents\skills\subagent-worklist\SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-corrective-r4
required_ids: [C-01..C-15, W-01..W-04, T-01, T-02, T-03, T-04, T-05, T-06, T-07, T-08]

## Worklist
| order | id | title | status | receipt | parent_id | conditional | note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | C-01 | Mission field set confirmed | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 2 | C-02 | Task read from its own artifacts | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 3 | C-03 | Readiness basis recorded | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 4 | C-04 | Context paths verified to exist | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 5 | C-05 | Skill and TODO delivery verified | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-05@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 6 | C-06 | Deliverable written at the exact declared path | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-06@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 7 | C-07 | Write-path discipline | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-07@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 8 | C-08 | Acceptance executed | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-08@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 9 | C-09 | Falsifier attempted | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-09@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 10 | C-10 | Controls run where the claim is mechanical | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-10@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | true |  |
| 11 | C-11 | Lane state reconciled | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-11@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 12 | C-12 | Change log appended for every worklist edit | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-12@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 13 | C-13 | Done/blocked discipline | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-13@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 14 | C-14 | Closure checked against dispatch snapshot | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-14@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 15 | C-15 | Hand-back receipt written | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-15@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 16 | W-01 | Smallest change that satisfies acceptance | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 17 | W-02 | Tests or checks written or updated per project rule | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 18 | W-03 | Mutation or revert path exercised where the ticket requires it | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | true |  |
| 19 | W-04 | No second source of truth introduced | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 20 | T-01 | Read r3 and independent review evidence and trace all pair consumers and exact process invoker | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 21 | T-02 | Preserve the prior verified pair when any second-file publication step fails | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 22 | T-03 | Prevent child user code from running before robust Windows Job Object assignment | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 23 | T-04 | Correct WinAPI pointer-width signatures and fail closed on degraded tree guards | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 24 | T-05 | Add owner regression and mutation controls for pair commit assignment barrier and degraded guard | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-05@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 25 | T-06 | Update agent instructions to state only guarantees supported by measured host evidence | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-06@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 26 | T-07 | Run only the bounded focused module and selftest and check for surviving children | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-07@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |
| 27 | T-08 | Write hash-bound receipt and strictly replay all required TODO rows | done | .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-08@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091 | none | false |  |

## Change log
changes:
  - revision: r1
    item_id: C-01
    action: status
    before: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Mission field set confirmed"}'
    after: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Mission field set confirmed"}'
    before_order: 1
    after_order: 1
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r2
    item_id: C-02
    action: status
    before: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Task read from its own artifacts"}'
    after: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Task read from its own artifacts"}'
    before_order: 2
    after_order: 2
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r3
    item_id: C-03
    action: status
    before: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Readiness basis recorded"}'
    after: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Readiness basis recorded"}'
    before_order: 3
    after_order: 3
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r4
    item_id: C-04
    action: status
    before: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Context paths verified to exist"}'
    after: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Context paths verified to exist"}'
    before_order: 4
    after_order: 4
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r5
    item_id: C-05
    action: status
    before: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Skill and TODO delivery verified"}'
    after: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-05@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Skill and TODO delivery verified"}'
    before_order: 5
    after_order: 5
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r6
    item_id: C-06
    action: status
    before: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Deliverable written at the exact declared path"}'
    after: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-06@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Deliverable written at the exact declared path"}'
    before_order: 6
    after_order: 6
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r7
    item_id: C-07
    action: status
    before: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Write-path discipline"}'
    after: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-07@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Write-path discipline"}'
    before_order: 7
    after_order: 7
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r8
    item_id: C-08
    action: status
    before: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Acceptance executed"}'
    after: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-08@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Acceptance executed"}'
    before_order: 8
    after_order: 8
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r9
    item_id: C-09
    action: status
    before: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Falsifier attempted"}'
    after: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-09@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Falsifier attempted"}'
    before_order: 9
    after_order: 9
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r10
    item_id: C-10
    action: status
    before: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Controls run where the claim is mechanical"}'
    after: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-10@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Controls run where the claim is mechanical"}'
    before_order: 10
    after_order: 10
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r11
    item_id: C-11
    action: status
    before: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Lane state reconciled"}'
    after: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-11@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Lane state reconciled"}'
    before_order: 11
    after_order: 11
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r12
    item_id: C-12
    action: status
    before: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Change log appended for every worklist edit"}'
    after: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-12@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Change log appended for every worklist edit"}'
    before_order: 12
    after_order: 12
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r13
    item_id: C-13
    action: status
    before: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Done/blocked discipline"}'
    after: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-13@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Done/blocked discipline"}'
    before_order: 13
    after_order: 13
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r14
    item_id: C-14
    action: status
    before: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Closure checked against dispatch snapshot"}'
    after: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-14@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Closure checked against dispatch snapshot"}'
    before_order: 14
    after_order: 14
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r15
    item_id: C-15
    action: status
    before: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Hand-back receipt written"}'
    after: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-15@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Hand-back receipt written"}'
    before_order: 15
    after_order: 15
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r16
    item_id: W-01
    action: status
    before: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Smallest change that satisfies acceptance"}'
    after: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Smallest change that satisfies acceptance"}'
    before_order: 16
    after_order: 16
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r17
    item_id: W-02
    action: status
    before: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Tests or checks written or updated per project rule"}'
    after: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Tests or checks written or updated per project rule"}'
    before_order: 17
    after_order: 17
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r18
    item_id: W-03
    action: status
    before: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Mutation or revert path exercised where the ticket requires it"}'
    after: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Mutation or revert path exercised where the ticket requires it"}'
    before_order: 18
    after_order: 18
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r19
    item_id: W-04
    action: status
    before: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "No second source of truth introduced"}'
    after: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "No second source of truth introduced"}'
    before_order: 19
    after_order: 19
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r20
    item_id: T-01
    action: status
    before: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Read r3 and independent review evidence and trace all pair consumers and exact process invoker"}'
    after: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Read r3 and independent review evidence and trace all pair consumers and exact process invoker"}'
    before_order: 20
    after_order: 20
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r21
    item_id: T-02
    action: status
    before: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Preserve the prior verified pair when any second-file publication step fails"}'
    after: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Preserve the prior verified pair when any second-file publication step fails"}'
    before_order: 21
    after_order: 21
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r22
    item_id: T-03
    action: status
    before: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Prevent child user code from running before robust Windows Job Object assignment"}'
    after: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Prevent child user code from running before robust Windows Job Object assignment"}'
    before_order: 22
    after_order: 22
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r23
    item_id: T-04
    action: status
    before: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Correct WinAPI pointer-width signatures and fail closed on degraded tree guards"}'
    after: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Correct WinAPI pointer-width signatures and fail closed on degraded tree guards"}'
    before_order: 23
    after_order: 23
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r24
    item_id: T-05
    action: status
    before: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Add owner regression and mutation controls for pair commit assignment barrier and degraded guard"}'
    after: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-05@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Add owner regression and mutation controls for pair commit assignment barrier and degraded guard"}'
    before_order: 24
    after_order: 24
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r25
    item_id: T-06
    action: status
    before: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Update agent instructions to state only guarantees supported by measured host evidence"}'
    after: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-06@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Update agent instructions to state only guarantees supported by measured host evidence"}'
    before_order: 25
    after_order: 25
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r26
    item_id: T-07
    action: status
    before: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Run only the bounded focused module and selftest and check for surviving children"}'
    after: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-07@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Run only the bounded focused module and selftest and check for surviving children"}'
    before_order: 26
    after_order: 26
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r27
    item_id: T-08
    action: status
    before: '{"conditional": false, "id": "T-08", "note": "", "parent_id": "none", "receipt": "none", "status": "open", "title": "Write hash-bound receipt and strictly replay all required TODO rows"}'
    after: '{"conditional": false, "id": "T-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-08@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Write hash-bound receipt and strictly replay all required TODO rows"}'
    before_order: 27
    after_order: 27
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r28
    item_id: C-01
    action: status
    before: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Mission field set confirmed"}'
    after: '{"conditional": false, "id": "C-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Mission field set confirmed"}'
    before_order: 1
    after_order: 1
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r29
    item_id: C-02
    action: status
    before: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Task read from its own artifacts"}'
    after: '{"conditional": false, "id": "C-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Task read from its own artifacts"}'
    before_order: 2
    after_order: 2
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r30
    item_id: C-03
    action: status
    before: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Readiness basis recorded"}'
    after: '{"conditional": false, "id": "C-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Readiness basis recorded"}'
    before_order: 3
    after_order: 3
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r31
    item_id: C-04
    action: status
    before: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Context paths verified to exist"}'
    after: '{"conditional": false, "id": "C-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Context paths verified to exist"}'
    before_order: 4
    after_order: 4
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r32
    item_id: C-05
    action: status
    before: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-05@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Skill and TODO delivery verified"}'
    after: '{"conditional": false, "id": "C-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-05@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Skill and TODO delivery verified"}'
    before_order: 5
    after_order: 5
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r33
    item_id: C-06
    action: status
    before: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-06@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Deliverable written at the exact declared path"}'
    after: '{"conditional": false, "id": "C-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-06@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Deliverable written at the exact declared path"}'
    before_order: 6
    after_order: 6
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r34
    item_id: C-07
    action: status
    before: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-07@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Write-path discipline"}'
    after: '{"conditional": false, "id": "C-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-07@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Write-path discipline"}'
    before_order: 7
    after_order: 7
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r35
    item_id: C-08
    action: status
    before: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-08@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Acceptance executed"}'
    after: '{"conditional": false, "id": "C-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-08@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Acceptance executed"}'
    before_order: 8
    after_order: 8
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r36
    item_id: C-09
    action: status
    before: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-09@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Falsifier attempted"}'
    after: '{"conditional": false, "id": "C-09", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-09@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Falsifier attempted"}'
    before_order: 9
    after_order: 9
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r37
    item_id: C-10
    action: status
    before: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-10@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Controls run where the claim is mechanical"}'
    after: '{"conditional": true, "id": "C-10", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-10@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Controls run where the claim is mechanical"}'
    before_order: 10
    after_order: 10
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r38
    item_id: C-11
    action: status
    before: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-11@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Lane state reconciled"}'
    after: '{"conditional": false, "id": "C-11", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-11@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Lane state reconciled"}'
    before_order: 11
    after_order: 11
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r39
    item_id: C-12
    action: status
    before: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-12@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Change log appended for every worklist edit"}'
    after: '{"conditional": false, "id": "C-12", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-12@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Change log appended for every worklist edit"}'
    before_order: 12
    after_order: 12
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r40
    item_id: C-13
    action: status
    before: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-13@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Done/blocked discipline"}'
    after: '{"conditional": false, "id": "C-13", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-13@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Done/blocked discipline"}'
    before_order: 13
    after_order: 13
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r41
    item_id: C-14
    action: status
    before: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-14@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Closure checked against dispatch snapshot"}'
    after: '{"conditional": false, "id": "C-14", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-14@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Closure checked against dispatch snapshot"}'
    before_order: 14
    after_order: 14
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r42
    item_id: C-15
    action: status
    before: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-15@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Hand-back receipt written"}'
    after: '{"conditional": false, "id": "C-15", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#c-15@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Hand-back receipt written"}'
    before_order: 15
    after_order: 15
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r43
    item_id: W-01
    action: status
    before: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Smallest change that satisfies acceptance"}'
    after: '{"conditional": false, "id": "W-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Smallest change that satisfies acceptance"}'
    before_order: 16
    after_order: 16
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r44
    item_id: W-02
    action: status
    before: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Tests or checks written or updated per project rule"}'
    after: '{"conditional": false, "id": "W-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Tests or checks written or updated per project rule"}'
    before_order: 17
    after_order: 17
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r45
    item_id: W-03
    action: status
    before: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Mutation or revert path exercised where the ticket requires it"}'
    after: '{"conditional": true, "id": "W-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Mutation or revert path exercised where the ticket requires it"}'
    before_order: 18
    after_order: 18
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r46
    item_id: W-04
    action: status
    before: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "No second source of truth introduced"}'
    after: '{"conditional": false, "id": "W-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#w-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "No second source of truth introduced"}'
    before_order: 19
    after_order: 19
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r47
    item_id: T-01
    action: status
    before: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-01@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Read r3 and independent review evidence and trace all pair consumers and exact process invoker"}'
    after: '{"conditional": false, "id": "T-01", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-01@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Read r3 and independent review evidence and trace all pair consumers and exact process invoker"}'
    before_order: 20
    after_order: 20
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r48
    item_id: T-02
    action: status
    before: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-02@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Preserve the prior verified pair when any second-file publication step fails"}'
    after: '{"conditional": false, "id": "T-02", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-02@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Preserve the prior verified pair when any second-file publication step fails"}'
    before_order: 21
    after_order: 21
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r49
    item_id: T-03
    action: status
    before: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-03@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Prevent child user code from running before robust Windows Job Object assignment"}'
    after: '{"conditional": false, "id": "T-03", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-03@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Prevent child user code from running before robust Windows Job Object assignment"}'
    before_order: 22
    after_order: 22
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r50
    item_id: T-04
    action: status
    before: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-04@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Correct WinAPI pointer-width signatures and fail closed on degraded tree guards"}'
    after: '{"conditional": false, "id": "T-04", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-04@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Correct WinAPI pointer-width signatures and fail closed on degraded tree guards"}'
    before_order: 23
    after_order: 23
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r51
    item_id: T-05
    action: status
    before: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-05@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Add owner regression and mutation controls for pair commit assignment barrier and degraded guard"}'
    after: '{"conditional": false, "id": "T-05", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-05@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Add owner regression and mutation controls for pair commit assignment barrier and degraded guard"}'
    before_order: 24
    after_order: 24
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r52
    item_id: T-06
    action: status
    before: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-06@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Update agent instructions to state only guarantees supported by measured host evidence"}'
    after: '{"conditional": false, "id": "T-06", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-06@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Update agent instructions to state only guarantees supported by measured host evidence"}'
    before_order: 25
    after_order: 25
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r53
    item_id: T-07
    action: status
    before: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-07@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Run only the bounded focused module and selftest and check for surviving children"}'
    after: '{"conditional": false, "id": "T-07", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-07@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Run only the bounded focused module and selftest and check for surviving children"}'
    before_order: 26
    after_order: 26
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
  - revision: r54
    item_id: T-08
    action: status
    before: '{"conditional": false, "id": "T-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-08@sha256:4eb2d24f0b5f09f557e6f5ca6c31a012a3e33d86acfc65c4d278f1b183e7b083", "status": "done", "title": "Write hash-bound receipt and strictly replay all required TODO rows"}'
    after: '{"conditional": false, "id": "T-08", "note": "", "parent_id": "none", "receipt": ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md#t-08@sha256:d178065e3bd3e61da69e2d8a7f3b9d5ea4efb45f58423b5dff8102d8eaf1a091", "status": "done", "title": "Write hash-bound receipt and strictly replay all required TODO rows"}'
    before_order: 27
    after_order: 27
    child_ids: []
    reason: 'status: settled by receipt-r4.md'
    actor: vodrip-corrective-r4
    approval_ref: none
    evidence: .agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4/receipt-r4.md
