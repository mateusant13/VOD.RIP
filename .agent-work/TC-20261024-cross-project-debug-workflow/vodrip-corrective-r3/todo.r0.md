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
| 20 | T-01 | Read the frozen VOD target, bug-hunt contract and r2 independent acceptance findings before editing | open | none | none | false |  |
| 21 | T-02 | Bound and terminate descendants when the direct child exits or retains stdout | open | none | none | false |  |
| 22 | T-03 | Prevent concurrent writers from colliding on one output directory and run id | open | none | none | false |  |
| 23 | T-04 | Keep report fields truthful when publication fails and preserve earlier verified artifacts | open | none | none | false |  |
| 24 | T-05 | Add focused regression tests and mutations that go RED when process-tree or output guards are removed | open | none | none | false |  |
| 25 | T-06 | Update only VOD agent instructions that claim a mechanism or bound changed by this fix | open | none | none | false |  |
| 26 | T-07 | Run bounded focused controls, check for surviving child processes, and write a hash-bound receipt with unknowns | open | none | none | false |  |

## Change log
changes: []
