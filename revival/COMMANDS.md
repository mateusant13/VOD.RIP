# Verified Command Sheet — VOD.RIP

Every line below was run on this box; the time is the observed cost, not a hope. The rule that
matters: one heavy command at a time fleet-wide — a chained `a; b` is ONE acquisition of
`scripts/heavy-lock.mjs`, and an unlocked pytest/tsc/build run is the defect the lock exists for.

## Server (the owner's surface: http://localhost:7897)

- `server_start`: `node scripts/serve-built.mjs --port 7897 --log backend/logs/api-seat.log` — 2-4 s to health; supervised, 5 restarts per 10 min, every supervisor line appended to the same log.
- `server_health`: `curl -s -o /dev/null -w "%{http_code} %{time_total}\n" http://localhost:7897/api/health` — 200 in 2-15 ms on `localhost` AND `[::1]`.
- `budget_rail`: `py -3 scripts/budget-probe.py` — 0.2-0.4 s, no backend import: health on both loopbacks, playlist/segment/stale p95 from `state/preview-timing.jsonl`, ledger heartbeat age, and the count of synthetic (non-8-hex-session) rows it skipped.

## Gates

- `budget_gate`: `py -3 scripts/budget-probe.py` is the measurement; the verdict is
  `py -3 "<skills>/project-revival/scripts/benchmark_history.py" run --repo . --label gate --tier basic --gate`
  then `--tier subsystem --gate` — ~2 s each, 9 rows, all PASS on 2026-11-26.
- `budget_history`: same script with `--label wave-<n>` and no `--gate` appends to `benchmarks/history.jsonl` (append-only; `compare --from-label baseline --to-label after` diffs).
- `feature_gate`: `py -3 "<skills>/project-revival/scripts/feature_map_sync.py" --repo . --gate` — 1.6 s, PASS, 15 features.
- `friction_gate`: `py -3 "<skills>/project-revival/scripts/loop_friction_audit.py" measure --repo . --gate`.
- `sliders`: `py -3 "<skills>/project-revival/scripts/slider_scorecard.py" report --repo .` — 0-100 + natural-unit paired rows in `benchmarks/sliders.json`.
- `codeintel_health`: `codeintel health . --panorama --json` — 0.3 s wall (250 ms budget), balance score + monoliths + ruff + top actions.
- `codeintel_trace`: `codeintel trace run --json -- <target>` — needs `codeintel index . --mode full` first (1 202 files; the index build loads the embedding model, so run it alone).

## Inner loop

- `fast_test`: `node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest backend/tests/<file>.py -q` — one FILE, not a suite; the lock prints `queued behind pid N` / `released after Ns`, and `backend/conftest.py` refuses a second concurrent pytest session on this box.
- `frontend_test`: `node scripts/heavy-lock.mjs --timeout 1800 -- npx vitest run <file>` and `-- npx tsc --noEmit`.
- `build`: `node scripts/heavy-lock.mjs --timeout 1800 -- npm run build-copy` — ~59 s (10-16 s of it is esbuild + copies).
- `offline_twin`: `# OPEN — harness/twins/ is empty; smallest first twin is the bundle twin (hash src/ -> reuse the recorded dist/ instead of a 59 s rebuild).`

## Real journeys (owner surface, not a synthetic guest)

- `live_vod_3s`: `VODRIP_UI=http://127.0.0.1:7897/ node scripts/verify-live-preview-3s.mjs` (guest arm, labelled as such) or `VODRIP_ATTACH=http://127.0.0.1:9222 VODRIP_UI=http://localhost:7897/ node scripts/verify-live-preview-3s.mjs` (the owner's own Chrome tab; refuses with `NO-VERDICT` when no tab is on the app).
- `journeys_gate`: `py -3 scripts/metric-gate.py --base-url http://localhost:7897` — replays `scripts/metric-journeys.tsv`; rc 0 clean, 2 breach, 3 no-sample/unreachable.
- `boot_io`: `py -3 scripts/measure-boot-io.py` — exit 2 over 20 000 I/O ops/s (the owner's 61k -> 20k order).
- `ui_defects`: `node scripts/verify-ui-defects.mjs` (heatmap waves / hover / 294 px panel) — gate added 2026-11-26.

## Revival bookkeeping

- `bootstrap`: `py -3 "<skills>/project-revival/scripts/revival_bootstrap.py" --project . --cold --goal "<verbatim>"` — 47 s.
- `checkpoint`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" snapshot --repo . --name <label>`.
- `worktree_new`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" wt-new --repo . --lane <name>`.
- `worktree_land`: `py -3 "<skills>/project-revival/scripts/git_checkpoint.py" wt-land --repo . --worktree <wt> --receipt <r.json> --gate-cmd "<cmd>" --cleanup` — the seat also re-applies every lane patch by hand and re-checks `git diff --numstat` (CRLF), so a lane that reports "patches were not applied" is not lost.
- `forensics`: `py -3 "C:/Users/Administrador/.agents/skills/omp-session-forensics/scripts/omp_forensics.py" --project . --days 4`.
