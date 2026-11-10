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
