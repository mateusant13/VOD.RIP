# Lane TODO — VOD.RIP bounded delta reducer

task: TC-20261024-cross-project-debug-workflow
mission: Repair the reviewed VOD.RIP delta minimizer contract and tests before it is adopted for active bug hunts.
lane_id: vodrip-delta-minimize-r2
role: worker
target_access: write-capable
output_write: permitted
route_model_provider: opencode-go-3/deepseek-v4.1-flash
review_sequence: implementation follows blind review r1 and independent refutation r2; separate post-change reviews required
review_inputs: [vodrip-review-r1 receipt, vodrip-refuter-r2 receipt, frozen target manifest]
withheld_inputs: [credentials, provider configuration, unrelated project work]
target: VOD.RIP tools and postmortem/bug-hunt workflow
target_revision: content_manifest_sha256=7d82c64eca5a74ae9400bd2f36a7e2eaa2729a692aa2edbc64e26a2c0e27c3d9
workspace_root_id: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP on volume C
owned_paths:
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r1\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-refuter-r2\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r2\target-manifest.json
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-review-r1\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-refuter-r2\receipt.md
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r2\target-manifest.json
  - C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r2

owned_branch_refs: []
deliverable_paths: [C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\AGENTS.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\bug-hunt\SKILL.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agents\skills\postmortem\SKILL.md, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tools\delta_minimize.py, C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\tests\test_delta_minimize.py]
todo_path: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r2\todo.md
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
acceptance: every upheld F-01..F-08 has a focused regression control; positive fail-match is mutation-tested; focused tests pass; output publication cannot report stale success or destroy a prior verified pair; timeout hard-bounds the whole child tree; docs claim only proven behavior.
falsifier: the child-tree timeout probe must return within timeout plus fixed margin; a reused out-dir with a failed input must not expose an old success as current; each minimized report arithmetic/hash must match the exact raw input/artifacts; failing mutations must turn a focused control red.
budget: 35 steps; completion <= 25 minutes; first output <= 90 seconds; cancellation acknowledgement <= 60 seconds
receipt: C:\Users\Administrador\Desktop\Nova pasta (3)\TESTE\VOD.RIP\.agent-work\TC-20261024-cross-project-debug-workflow\vodrip-delta-minimize-r2\receipt.md
controls: positive=verified failing pair minimizes and passing neighbor is one item smaller; negative=fail-match mutation, stale-run mismatch, fail-rc zero, path link, and timeout tree all fail closed; rollback=restore only owned target files from this manifest.
required_skill: skills/subagent-worklist/SKILL.md v1.1.3
required_skill_sha256: c22ba76fb9e6339ba50578cf58c3167ad19e49475b6abee7e6e264195f79a4cd
dispatch_snapshot_ref: state/cards/TC-20261024-cross-project-debug-workflow.md#dispatch-vodrip-delta-minimize-r2; snapshot is adjacent dispatch-snapshot.json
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
| 20 | T-01 | Reproduce and classify F-01..F-09 from both independent review receipts against frozen hashes | open | none | none | false | |
| 21 | T-02 | Fix wall-clock process-tree timeout and prove the child/grandchild cannot wedge the caller | open | none | none | false | |
| 22 | T-03 | Make multi-run artifact publication atomic and unambiguous while preserving prior verified output | open | none | none | false | |
| 23 | T-04 | Correct fail-rc, duplicate removal arithmetic, and raw input digest; add positive fail-match mutation control | open | none | none | false | |
| 24 | T-05 | Prevent temp leak and hardlink/symlink writes; correct AGENTS and both skills to claim only verified contracts | open | none | none | false | |
## Change log
changes: []



