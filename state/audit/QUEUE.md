# Audit queue — open records only

window: since watermark 2026-10-26T17:47:24 | documents scanned this run: 2 | open: {'P0': 0, 'P1': 13, 'P2': 21} | archived: 4

| severity | id | new | author | first seen | item | text |
|---|---|---|---|---|---|---|
| P1 | 05e324178ca68e44 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 7 | Blast radius: two gitignored tmp/ scripts, one closure file's C5 evidence line and C4 label, two TODO rows, this section |
| P1 | 631cbcf59fc08102 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 6 | No commit, no push. |
| P1 | ff6c6173a4273943 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 1 | Skill delivery: task-resolver v1.3.0 9220565f…022f and subagent-worklist v1.1.4 42f46db6…8203 re-hashed from disk in thi |
| P1 | e33700d7877f72ff |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 3 | The claim was not weakened: the 96-probe live record stays in the closure file; the evidence line moved from "it answere |
| P1 | 2bf9e6a0d85a9432 |  | unknown | runs/TC-20261025-closure-gate-cache-binding.md | 3 | Not claimed: that the manager's fix is complete for every runtime; that any other lane's cache is green; that the live a |
| P1 | 231ea432e59dca81 |  | unknown | runs/TC-20261025-closure-gate-cache-binding.md | 1 | gate-doubt: - verde-de-verdade: green because the two generations were measured by the same harness on the same day, arm |
| P1 | cc864448d604f503 |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 3 | Honesty: the green is a gate green, not a claim that any lane's numbers are true; R-8 states that limit instead of hidin |
| P1 | 83da55d615a1511d |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 1 | Scope: two new scripts, one wiring change in scripts/verify.ps1, one todo.md item marked with its receipt. No second bac |
| P1 | 5d572551a85fc99a |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 7 | gate-doubt: - verde-de-verdade: the green is green because the real wrapper was run twice against the same corpus — once |
| P1 | 265f64bef41b2862 |  | unknown | runs/TC-20261026-dev-boot-gate.md | 3 | 5xx provenance is decided by content-type. FastAPI always sets application/json, and Vite's error page sets text/plain,  |
| P1 | 1c4595834438e8ed |  | unknown | runs/TC-20261026-dev-boot-gate.md | None | Full-path repro (real API + browser): the real API on this box is currently thrashing, not booting - measured commit-pct |
| P1 | 66320d2f0b784073 |  | unknown | runs/TC-20261026-dev-boot-gate.md | None | Live-load ≤ 3s worker: opencode-go-1 and opencode-go-2 rejected with "API key has expired"; the opencode-go-3 lane (deep |
| P1 | 3fedcc00b6e11577 |  | unknown | runs/TC-20261026-dev-boot-gate.md | None | runs/TC-20261025-task-record-gate.md P0 f21223a39ee1d890 (surfaced by audit-sweep --sweep on this tree): "the corpus glo |
| P2 | c02a2a8a5f395d81 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 4 | Expected-red is real: arm 18 imports a mutated copy and measures 20 verdicts for one episode; arm 20 re-hashes the real  |
| P2 | fb3687b07083067e |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 2 | Failure confirmed before code: the red was reproduced from the gate's own output, and its cause (tcp_connect=False on :7 |
| P2 | d6b9b898b8de3200 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 5 | No second backlog: work continued in this record plus the existing lane TODO (T-06, O-01); todo.r0.md and its 24 replaye |
| P2 | 77ebcd5cbed4b6c2 |  | unknown | runs/TC-20261024-vodrip-closure-audit.md | 8 | gate-doubt: - verde-de-verdade: the green is green because the full gate was executed uncached (25.3 s, all 15 claims RE |
| P2 | 639e08c9e88faad4 |  | unknown | runs/TC-20261025-closure-gate-cache-binding.md | 2 | Deviation disclosed: arm G's first attempt was wrong (seeded from an rc:1 cache) and is recorded in ## CACHE/PRICE where |
| P2 | 2595f8a404781f2c |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 5 | Blast radius: read-only checks; the one write outside scripts/ is a todo.md line and an appended change-log row. |
| P2 | 38297bb9173eabc7 |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 2 | Evidence: every verdict above names a command and the rc it printed; the fixture receipt used for the wiring arm was del |
| P2 | 032b3813ab072c0f |  | vod-rip lane `vodrip-lane-task-resolver-continuation` (TC-20261025-cross-project-continuity) | runs/TC-20261025-task-record-gate.md | 4 | Reversibility: rollback is a file deletion plus one block removal, and the pre-change behaviour is recorded as the basel |
| P2 | 1c0e710b2d7878d5 |  | unknown | runs/TC-20261026-dev-boot-gate.md | 4 | A pinned test expectation was changed (500 -> detail). Deliberate and documented in the test, but it is a behavioural ch |
| P2 | 68a10416561b80aa |  | unknown | runs/TC-20261026-dev-boot-gate.md | 2 | The hold is bounded at 30s, unmeasured against a genuinely slow boot. If FastAPI ever needs longer, the first paint wait |
| P2 | 84e3f40896b9f257 |  | unknown | runs/TC-20261026-dev-boot-gate.md | 5 | apply() guard for vite build / vite preview is typechecked only. Neither command was run (gate RED, and a build writes ~ |
| P2 | e634550b8e1d1427 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | -- |
| P2 | 34cd2c93e9d46280 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | Confidence: high on §1, §2, §3 (each has a falsifier and a measured RED). High on the cause in §4 (CPU-per-wall-time cor |
| P2 | ffcdd3d3fd95fce4 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | Extra verification added: the elevation arm was proven RED before GREEN (task deleted → exit 3, process alive); the star |
| P2 | 07713c5f473fa2ed |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | New checkboxes: done_when #1 (vitest src/liveAtStart.test.tsx) GREEN, #2 (verify-live-preview-3s.mjs) RED, #3 (verify-ag |
| P2 | a8490c854b6d6988 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | Protocols missing: no postmortem written; this is an open defect, not a contained one. tools/delta_minimize.py not appli |
| P2 | f1310a5f6d95c01e |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | Review by another subagent: none this turn (the go-6 worker died on the locked checkout and its result was never receive |
| P2 | 4d433f569287885b |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | What moves it: instrumenting the API per-thread (py-spy) during a burst, or disabling the warm wave entirely for one run |
| P2 | 3d1090979e43f482 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | What was NOT verified: the VOD arm, true cold boot, and any fix for §4 — none exists yet. |
| P2 | aa6065d458b9f2a7 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | falta-no-gate: the VOD preview arm has no reachable tile; cold boot has no gate at all. |
| P2 | a91c41ba28002274 |  | unknown | runs/TC-20261026-live-at-start-and-agent-elevation.md | None | gate-melhor: verify-live-preview-3s.mjs should assert first frame painted (not only readyState), and must run at least o |
