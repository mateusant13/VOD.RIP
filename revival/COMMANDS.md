# Verified Command Sheet — VOD.RIP

Every line below was run on this box; the time is the observed cost, not a hope. The rule that
matters: one heavy command at a time fleet-wide — a chained `a; b` is ONE acquisition of
`scripts/heavy-lock.mjs`, and an unlocked pytest/tsc/build run is the defect the lock exists for.

## Server (the owner's surface: http://localhost:7897)

- `server_start`: `node scripts/serve-built.mjs --port 7897 --log backend/logs/api-seat.log` — 2-4 s to health; supervised, 5 restarts per 10 min, every supervisor line appended to the same log.
- `server_health`: `curl -s -o /dev/null -w "%{http_code} %{time_total}\n" http://localhost:7897/api/health` — HISTORICAL 200 in 2-15 ms on `localhost` AND `[::1]`; the final 2026-11-28 verify measured typed TIMEOUT (10760.0 ms / 10974.15 ms) because the live server was unreachable, so no current PASS is claimed.
- `budget_rail`: `py -3 scripts/budget-probe.py` — 0.2-0.4 s, no backend import: health on both loopbacks, playlist/segment/stale p95 from `state/preview-timing.jsonl`, ledger heartbeat age, and the count of synthetic (non-8-hex-session) rows it skipped.

## Gates

- `revival_gate`: `py -3 scripts/revival-gate.py --repo . --json` — the six default rails required (`budgets:basic,budgets:subsystem,feature_map,loop_friction,codeintel_balance,angles`); `budgets:e2e` is opt-in. rc 0 green · 2 a required rail REFUSED · 3 a required rail CANNOT-RUN or an unknown `--require` name.
- `revival_gate_ci`: `py -3 scripts/verify.ps1` STEP 1 invokes `py -3 scripts/revival-gate.py --repo . --require budgets:basic,feature_map,angles` — this is the CI require-list and the wrapper's DEFAULT; the same three names are declared in `scripts/revival-gate.py:CI_RAILS`. `budgets:subsystem` (gitignored runtime data), `loop_friction`, `codeintel_balance` (external binary) and `budgets:e2e` (browser journeys) are NOT required; `loop_friction` is not structurally OPEN — `revival/FRICTION.json` records five VERIFIED rows (updated 2026-11-28) — and its rail re-runs each row's `verify_cmd` and rewrites status on every `measure` (`harness/rails/loop_friction_audit.py:190-224`). Every default rail still runs and prints its own verdict; a non-required red rail prints `NOT-APPLICABLE`, never PASS, and does not change rc. `budgets:e2e` prints `NOT-APPLICABLE` until requested; `-E2e` adds it via `--add`, whose three rows come from `benchmarks/budgets.json` and run through `harness/rails/benchmark_history.py --tier e2e --gate`.
- `angles_gate`: `py -3 scripts/angles-harness.py --file harness/angulos.tsv --budget 2400 --json` — 357 rows, rc 0 when no row is FAIL; the rail builds that exact command in `_angles_args()` (`scripts/revival-gate.py:187-190`) and runs it under a 2700 s child ceiling (`ANGLES_BUDGET_S = 2400`, `ANGLES_CEILING_S = budget + 300` at `scripts/revival-gate.py:64-65`, applied at `:373`, both pinned by `--selfcheck` at `:417-419`). MEASURED 2026-11-28: a full table finished in 1505.8 s child wall under `watcher run --cpu 20 --single --io very-low` with zero starved rows and counts 315 PASS / 29 FAIL / 13 CANNOT-MEASURE before the instrument and row-contract fixes; the retired 1800 s budget starved rows in the real verify run (`req 1800.56s`). `py -3 scripts/angles_gate.py` judges the table itself: PASS rows=357, pass=357, hole=0, capabilities=24, angles=24.
- `budget_gate`: `py -3 harness/rails/benchmark_history.py run --repo . --label gate --tier basic --gate` — ~2 s, 2 rows, PASS on 2026-11-26. `--tier basic` is an honest typed TIMEOUT when the live API refuses (10 s deadline, process-tree kill); `--tier subsystem --gate` replays the tracked `harness/twins/budget-subsystem.json` with `population_source` on every row, so a fresh runner returns six PASS rows from that twin; neither tier is silently greened and neither is in the CI require-list.
- `budget_history`: same vendored script with `--label wave-<n>` and no `--gate` appends to `benchmarks/history.jsonl` (append-only; `compare --from-label baseline --to-label after` diffs).
- `feature_gate`: `py -3 harness/rails/feature_map_sync.py --repo . --gate` — 1.6 s, PASS, 15 features. It compares against the tracked baseline `features/features.json`; adding a route without regenerating that file is the drift arm (rc 1).
- `friction_gate`: `py -3 harness/rails/loop_friction_audit.py measure --repo . --gate` — `revival/FRICTION.json` records all five rows VERIFIED (updated 2026-11-28T17:39:44Z; `friction.inner_test_loop` 0.489 s cached select against a 15 s target; the earlier 7.645 s reading and the 15.769 s cold-graph RED are retired), so the old "5 OPEN / rc 1 here" claim is retired. `measure` re-runs each row's `verify_cmd` and rewrites `after_s`/`status` on every invocation (`harness/rails/loop_friction_audit.py:190-224`); the always-emitted inner-loop row (`harness/rails/loop_friction_audit.py:140-152` is merged with the recorded entry at `:155-186`) now carries a real verify_cmd in the recorded file. Deliberately NOT in the CI require-list.
- `codeintel_health`: `codeintel health . --panorama --json --deadline 30` — THE canonical command for every instrument (gate, this sheet, VALIDATION.md). EXTERNAL binary, not vendored: after the telemetry reader fix the final 2026-11-28 measurement is balance 42 (telemetry 20/20, entries=5) under `watcher run --cpu 20 --single`, so the rail passes the floor 40; earlier 27/37/55/65 readings are historical. Without the deadline the producer refuses with `health_supervise_refusal` and no score.
- `codeintel_trace`: `codeintel trace run --json -- <target>` — EXTERNAL; needs `codeintel index . --mode full` first (1 202 files; the index build loads the embedding model, so run it alone).
- `journeys_gate`: `py -3 scripts/metric-gate.py --base-url http://localhost:7897` — replays `scripts/metric-journeys.tsv`; rc 0 clean, 2 breach, 3 no-sample/unreachable. CI adds `--journeys-tier ci --level-seconds 60 --min-samples 5 --allow-load` (lane W3's flag).

## Inner loop

- `fast_test`: `node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest backend/tests/<file>.py -q` — one FILE, not a suite; the lock prints `queued behind pid N` / `released after Ns`, and `backend/conftest.py` refuses a second concurrent pytest session on this box.
- `frontend_test`: `node scripts/heavy-lock.mjs --timeout 1800 -- npx vitest run <file>` and `-- npx tsc --noEmit`.
- `build`: `node scripts/heavy-lock.mjs --timeout 1800 -- npm run build-copy` — ~59 s (10-16 s of it is esbuild + copies).
- `offline_twin`: `py -3 harness/twins/replay.py verify all` — PASS 3.03-4.07 s (historical 2026-11-26 record named in `revival/GOAL.json:23`, not re-run in this lane). `harness/twins/` is NOT empty: it carries `replay.py`, `media.py` and `budget-subsystem.json`; the smallest first twin (bundle twin — hash `src/` -> reuse the recorded `dist/` instead of a 59 s rebuild) is still unbuilt.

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
