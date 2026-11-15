# Lane TODO — VOD.RIP bounded delta reducer blind review

task: TC-20261024-cross-project-debug-workflow
mission: Independent post-fix acceptance review of the VOD.RIP Delta Debugging reducer and agent workflow wiring.
lane_id: vodrip-review-r2
role: reviewer (post-fix acceptance)
target_access: read-only
output_write: permitted
route_model_provider: opencode-go-3/deepseek-v4.1-flash
review_sequence: post-fix acceptance after two sequential pre-fix reviews; author receipt withheld
review_inputs: [VOD target content manifest]
withheld_inputs: [author receipt, author narrative, prior reviews, credentials, provider configuration]
target: VOD.RIP delta_minimize reducer and local bug-hunt/postmortem wiring
target_revision: content_manifest_sha256=9adc27d764ce0d176cd42867b947f8fbc4104b9fd7dbdec213429ed4a4a2fea0
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP on volume C
owned_paths:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r2
owned_branch_refs: []
deliverable_paths: [C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r2\receipt.md]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r2\todo.md
not_owned: [all VOD source and tests, all other project roots, credentials, provider configuration]
read_paths:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r1\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-refuter-r2\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r1\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-refuter-r2\receipt.md
  - I:\!manager\tools\worklist-replay.py
  - I:\!manager\.agents\skills\bug-hunt\SKILL.md
context:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
relevant_skills:
  - subagent-worklist — keep reviewer scope blind and receipt-bound
  - diagnosing-bugs — challenge the actual predicate and its failure modes
  - writing-for-agents — assess harness-native skill triggers and discoverability
acceptance: review receipt independently verifies the post-fix behavior, exact path:line evidence, commands/output/rc, a falsifier attempt, targeted mutation sensitivity, and explicit UNKNOWNs.
falsifier: mutate process-tree kill and fail-match on isolated copies; both focused controls must go RED, and a timed-out child must never write its delayed marker.
budget: 35 steps; completion <= 25 minutes; first output <= 90 seconds; cancellation acknowledgement <= 60 seconds
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r2\receipt.md
controls: positive=known failure minimizes and neighbor passes; negative=tree-timeout child cannot write after return, reused out-dir cannot expose stale success, hardlink/symlink sentinels stay intact, fail-match mutations go RED; reviewer must not modify target.
required_skill: skills/subagent-worklist/SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-review-r2
required_ids: [C-01..C-15, R-01..R-07, T-01..T-05]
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
| 23 | T-01 | Re-derive F-01..F-09 from frozen code and pre-fix evidence; classify each post-fix claim | open | none | none | false | |
| 24 | T-02 | Challenge process-tree timeout with delayed marker; mutate tree-kill and require the test to go RED | open | none | none | false | |
| 25 | T-03 | Challenge stale rerun, prior artifact preservation, versioned archive, hashes, and duplicate arithmetic | open | none | none | false | |
| 26 | T-04 | Challenge hardlink and symlink refusal, no-overwrite, selftest cleanup, and --fail-rc semantics | open | none | none | false | |
| 27 | T-05 | Check positive fail-match mutation, skill/AGENTS claims, focused controls, and report UNKNOWNs | open | none | none | false | |

## Change log
changes: []

