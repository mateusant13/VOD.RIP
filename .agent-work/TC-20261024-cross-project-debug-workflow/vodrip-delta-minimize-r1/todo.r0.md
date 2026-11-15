# Lane TODO — VOD.RIP bounded delta reducer

task: TC-20261024-cross-project-debug-workflow
mission: Add a bounded failure minimizer to VOD.RIP and wire it into active bug investigation without creating a second tracker.
lane_id: vodrip-delta-minimize-r1
role: worker
target_access: write-capable
output_write: permitted
route_model_provider: opencode-go-4/deepseek-v4.1-flash
review_sequence: n/a
review_inputs: []
withheld_inputs: [credentials, provider configuration, unrelated project work]
target: VOD.RIP tools and postmortem/bug-hunt workflow
target_revision: HEAD plus file hashes in I:\!manager\state\work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r1\baseline.json
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP on volume C
owned_paths:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r1

owned_branch_refs: []
deliverable_paths: [C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r1\todo.md
not_owned: [all other VOD.RIP source paths, other project roots, credentials, provider configuration]
read_paths:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools
  - I:\!manager\.agents\skills\bug-hunt\SKILL.md
  - I:\!manager\skills\subagent-worklist\SKILL.md
context:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - I:\!manager\.agents\skills\bug-hunt\SKILL.md
relevant_skills:
  - subagent-worklist — preserve the immutable r0 and append-only worker TODO
  - bug-hunt — use bounded reproduction minimization differential replay and focused mutation for active defects
  - postmortem — adapt only after containment and keep corrective actions in existing records
acceptance: python tools/delta_minimize.py --selftest exits 0 and prints DELTA-MINIMIZE-SELFTEST PASS; the local workflow points to this production-ready tool.
falsifier: mutate the predicate or exceed the declared timeout/trial budget and require a red or UNKNOWN result rather than false PASS.
budget: 35 steps; completion <= 25 minutes; first output <= 90 seconds; cancellation acknowledgement <= 60 seconds
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r1\receipt.md
controls: positive=minimal failing input plus passing neighbor retained; negative=predicate-removal fails and timeout is UNKNOWN; rollback=remove only new reducer and reverse local skill/AGENTS hunks.
required_skill: skills/subagent-worklist/SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-delta-minimize-r1; snapshot is adjacent dispatch-snapshot.json
required_ids: [C-01..C-15, W-01..W-04, T-01..T-05]
## Worklist
| order | id | title | status | receipt | parent_id | conditional | note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | C-01 | Mission field set confirmed | open | none | none | false | |
| 2 | C-02 | Task read from its own artifacts | open | none | none | false | |
| 3 | C-03 | Readiness basis recorded | open | none | none | false | |
| 4 | C-04 | Context paths verified to exist | open | none | none | false | |
| 5 | C-05 | Skill and TODO delivery verified | open | none | none | false | |
| 6 | C-06 | Deliverable written at the exact declared path | open | none | none | false | |
| 7 | C-07 | Write-path discipline | open | none | none | false | |
| 8 | C-08 | Acceptance executed | open | none | none | false | |
| 9 | C-09 | Falsifier attempted | open | none | none | false | |
| 10 | C-10 | Controls run where the claim is mechanical | open | none | none | true | |
| 11 | C-11 | Lane state reconciled | open | none | none | false | |
| 12 | C-12 | Change log appended for every worklist edit | open | none | none | false | |
| 13 | C-13 | Done/blocked discipline | open | none | none | false | |
| 14 | C-14 | Closure checked against dispatch snapshot | open | none | none | false | |
| 15 | C-15 | Hand-back receipt written | open | none | none | false | |
| 16 | W-01 | Smallest change satisfies acceptance | open | none | none | false | |
| 17 | W-02 | Focused controls can go RED | open | none | none | false | |
| 18 | W-03 | Required mutation or revert path exercised | open | none | none | true | |
| 19 | W-04 | Existing sources of truth are reused | open | none | none | false | |
| 20 | T-01 | Inspect the VOD postmortem skill and search tools for an existing reducer before editing | open | none | none | false | |
| 21 | T-02 | Implement a bounded Delta Debug reducer with explicit PASS FAIL and UNKNOWN outcomes | open | none | none | false | |
| 22 | T-03 | Add positive negative and timeout selftests that preserve a failing input and passing neighbor | open | none | none | false | |
| 23 | T-04 | Route active VOD defects through the reducer and shared bug-hunt skill in the local adapter and AGENTS | open | none | none | false | |
| 24 | T-05 | Run only focused selftests and record files commands and limits in the lane receipt | open | none | none | false | |
## Change log
changes: []



