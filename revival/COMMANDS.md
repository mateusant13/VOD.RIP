# Verified Command Sheet — VOD.RIP

Every line below was run on this box; the time is the observed cost, not a hope. The rule that
matters: one heavy command at a time fleet-wide — a chained `a; b` is ONE acquisition of
`scripts/heavy-lock.mjs`, and an unlocked pytest/tsc/build run is the defect the lock exists for.

## Server (the owner's surface: http://localhost:7897)

- `server_start`: `node scripts/serve-built.mjs --port 7897 --log backend/logs/api-seat.log` — 2-4 s to health; supervised, 5 restarts per 10 min, every supervisor line appended to the same log.
- `server_health`: `curl -s -o /dev/null -w "%{http_code} %{time_total}\n" http://localhost:7897/api/health` — 200 in 2-15 ms on `localhost` AND `[::1]`.
- `budget_rail`: `py -3 scripts/budget-probe.py` — 0.2-0.4 s, no backend import: health on both loopbacks, playlist/segment/stale p95 from `state/preview-timing.jsonl`, ledger heartbeat age, and the count of synthetic (non-8-hex-session) rows it skipped.

## Gates

- `revival_gate`: `py -3 scripts/revival-gate.py --repo . --json` — every rail required; rc 0 green · 2 a required rail REFUSED · 3 a required rail CANNOT-RUN or an unknown `--require` name.
- `revival_gate_ci`: `py -3 scripts/revival-gate.py --repo . --json --require budgets:basic,feature_map,angles` — the CI require-list. `budgets:subsystem` (gitignored runtime data) and `loop_friction` (structurally OPEN) are NOT required; every rail still runs and a non-required red rail prints `NOT-APPLICABLE` without changing rc.
- `angles_gate`: `py -3 scripts/angles-harness.py --file harness/angulos.tsv --budget 240 --json` — 336 rows, rc 0 when no row is FAIL; the rail runs it with `--budget 240` under its own 300 s child ceiling (the full table takes ~240 s, and without the budget the rail could only ever report a timeout). `py -3 scripts/angles_gate.py` judges the table itself (PASS 49 / hole 287 / malformed 0).
- `budget_gate`: `py -3 harness/rails/benchmark_history.py run --repo . --label gate --tier basic --gate` — ~2 s, 2 rows, PASS on 2026-11-26. `--tier subsystem --gate` is a runtime-only arm: it reads `state/preview-timing.jsonl`, which is gitignored, so a fresh runner can only return CANNOT-MEASURE; it is not in the CI require-list.
- `budget_history`: same vendored script with `--label wave-<n>` and no `--gate` appends to `benchmarks/history.jsonl` (append-only; `compare --from-label baseline --to-label after` diffs).
- `feature_gate`: `py -3 harness/rails/feature_map_sync.py --repo . --gate` — 1.6 s, PASS, 15 features. It compares against the tracked baseline `features/features.json`; adding a route without regenerating that file is the drift arm (rc 1).
- `friction_gate`: `py -3 harness/rails/loop_friction_audit.py measure --repo . --gate` — rc 1 here: 5 OPEN frictions including `friction.inner_test_loop`, which is unconditional. Deliberately NOT in the CI require-list.
- `codeintel_health`: `codeintel health . --panorama --json` — EXTERNAL binary, not vendored: 0.3 s / balance 55 on this box, CANNOT-RUN on a fresh runner.
- `codeintel_trace`: `codeintel trace run --json -- <target>` — EXTERNAL; needs `codeintel index . --mode full` first (1 202 files; the index build loads the embedding model, so run it alone).
- `journeys_gate`: `py -3 scripts/metric-gate.py --base-url http://localhost:7897` — replays `scripts/metric-journeys.tsv`; rc 0 clean, 2 breach, 3 no-sample/unreachable. CI adds `--journeys-tier ci --level-seconds 60 --min-samples 5 --allow-load` (lane W3's flag).

## Inner loop

- `fast_test`: `node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest backend/tests/<file>.py -q` — one FILE, not a suite; the lock prints `queued behind pid N` / `released after Ns`, and `backend/conftest.py` refuses a second concurrent pytest session on this box.
- `frontend_test`: `node scripts/heavy-lock.mjs --timeout 1800 -- npx vitest run <file>` and `-- npx tsc --noEmit`.
- `build`: `node scripts/heavy-lock.mjs --timeout 1800 -- npm run build-copy` — ~59 s (10-16 s of it is esbuild + copies).
- `offline_twin`: `# OPEN — harness/twins/ is empty; smallest first twin is the bundle twin (hash src/ -> reuse the recorded dist/ instead of a 59 s rebuild).`

## Real journeys (owner surface, not a synthetic guest)

- `live_vod_3s`: `VODRIP_UI=http://127.0.0.1:7897/ node scripts/verify-live-preview-3s.mjs` (guest arm, labelled as such) or `VODRIP_ATTACH=http://127.0.0.1:9222 VODRIP_UI=http://localhost:7897/ node scripts/verify-live-preview-3s.mjs` (the owner's own Chrome tab; refuses with `NO-VERDICT` when no tab is on the app).
- `boot_io`: `py -3 scripts/measure-boot-io.py` — exit 2 over 20 000 I/O ops/s (the owner's 61k -> 20k order).

## Revival bookkeeping

All commands in this section are EXTERNAL bookkeeping tools in `~/.agents/skills/`; they are not gates and are unavailable on a fresh checkout. The rails in the Gates section are vendored and are not.

- `bootstrap`: `py -3 "<skills>/project-revival/scripts/revival_bootstrap.py" --project . --cold --goal "<verbatim>"` — 47 s.
- `checkpoint`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" snapshot --repo . --name <label>`.
- `worktree_new`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" wt-new --repo . --lane <name>`.
- `worktree_land`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" wt-land --repo . --worktree <wt> --receipt <r.json> --gate-cmd "<cmd>" --cleanup` — the seat also re-applies every lane patch by hand and re-checks `git diff --numstat` (CRLF), so a lane that reports "patches were not applied" is not lost.
- `forensics`: `py -3 "C:/Users/Administrador/.agents/skills/omp-session-forensics/scripts/omp_forensics.py" --project . --days 4`.
