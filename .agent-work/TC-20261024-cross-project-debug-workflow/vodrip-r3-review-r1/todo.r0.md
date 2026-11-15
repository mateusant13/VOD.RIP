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
