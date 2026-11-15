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
| 16 | W-01 | Smallest change that satisfies acceptance | open | none | none | false |  |
| 17 | W-02 | Tests or checks written or updated per project rule | open | none | none | false |  |
| 18 | W-03 | Mutation or revert path exercised where the ticket requires it | open | none | none | true |  |
| 19 | W-04 | No second source of truth introduced | open | none | none | false |  |
| 20 | T-01 | Read r3 and independent review evidence and trace all pair consumers and exact process invoker | open | none | none | false |  |
| 21 | T-02 | Preserve the prior verified pair when any second-file publication step fails | open | none | none | false |  |
| 22 | T-03 | Prevent child user code from running before robust Windows Job Object assignment | open | none | none | false |  |
| 23 | T-04 | Correct WinAPI pointer-width signatures and fail closed on degraded tree guards | open | none | none | false |  |
| 24 | T-05 | Add owner regression and mutation controls for pair commit assignment barrier and degraded guard | open | none | none | false |  |
| 25 | T-06 | Update agent instructions to state only guarantees supported by measured host evidence | open | none | none | false |  |
| 26 | T-07 | Run only the bounded focused module and selftest and check for surviving children | open | none | none | false |  |
| 27 | T-08 | Write hash-bound receipt and strictly replay all required TODO rows | open | none | none | false |  |

## Change log
changes: []
