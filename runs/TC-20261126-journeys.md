# TC-20261126-journeys — metric journey tiers and measured ceilings

Worktree: `C:/temp/revival-wt/gate-journeys-20261126T202542Z-49828` (branch `revival/gate-journeys-20261126T202542Z-49828`, base `3affcaa8`).
All runs below cwd = worktree root, `OMP_LANE_ROLE=infra`. 60 s measurement/gate runs went through
the watcher CPU cage (`PYTHONPATH=I:/!watcher`, `python -m watcher run --cpu 10 --single --`).

## What changed

- `scripts/metric-journeys.tsv:1-14` — 13 rows: the original 8 (`tier=ci`) plus five owner rows in
  three journeys (`live.resolve`, `vod.open`, `vod.heatmap`, `vod.seek` in `vod`, `channel.switch`).
  Added `tier` column; every row has a real `expect`; no body var holds a URL (only the hex
  `{open.session_id}` is substituted, into path and `{"position_sec":30}`).
- `scripts/metric-gate.py:64-94` — `_tsv_parts`, `_journey_rows`, `filter_journeys`: one filtered temp
  TSV with the original header; missing `tier` column is a typed rc 3 naming the file, including
  with the default `--journeys-tier all`.
- `scripts/metric-gate.py:113-147` — `judge()` extracted: declared-vs-sample check, sample floor,
  ceiling/size breaches, rc 0/2/3.
- `scripts/metric-gate.py:185-240` — `--journeys-tier` filtering runs once; the filtered path is the
  one used for the driver, `declared` and `byte_ceilings`; stale scorecards are deleted before a run;
  the box load is printed on every run; temp TSV is removed in `finally`.
- `scripts/metric-gate.py:151-154,158-160,181-182,244-327` — `--selfcheck` pre-parse branch and the
  assert-based selfcheck (no server, no external driver).

## Ceiling derivation (the measurement, not a story)

Measured with the real external driver, `--ramp 1 --level-seconds 60 --think 1`, one user, real
HTTP against the running app at 127.0.0.1:7897:

```
PYTHONPATH="I:/!watcher" python -m watcher run --cpu 10 --single -- python C:/Users/Administrador/.agents/skills/_packs/performance/metric-load-audit/scripts/load_driver.py --base-url http://127.0.0.1:7897 --journeys C:/temp/journeys-ci-probe.tsv --ramp 1 --level-seconds 60 --think 1 --out C:/temp/journeys-ci-scorecard.tsv
  rc 0 — level 1u: 51 samples, 0 transport failures / load_driver: 8 rows, 0 not PASS
PYTHONPATH="I:/!watcher" python -m watcher run --cpu 10 --single -- python C:/Users/Administrador/.agents/skills/_packs/performance/metric-load-audit/scripts/load_driver.py --base-url http://127.0.0.1:7897 --journeys C:/temp/journeys-owner-probe.tsv --ramp 1 --level-seconds 60 --think 1 --out C:/temp/journeys-owner-scorecard.tsv
  rc 0 — level 1u: 59 samples, 0 transport failures / load_driver: 5 rows, 0 not PASS
```

`ceiling = ceil(1.5 * p95 * 100) / 100` seconds (round up to 10 ms). Ratios are 1.50–1.96x the
measured p95, i.e. inside the required 1.25–2x band. p50/p95 are ms.
| journey.step | measured p50/p95/n | ceiling | why |
|---|---|---|---|
| boot.health | 6.6 / 44.2 / 7 | 0.07 s | health must answer before anything else loads |
| boot.plugins | 4.3 / 10.2 / 7 | 0.02 s | local plugin list; a 0.3 s fantasy was 29x the real p95 |
| boot.settings | 5.8 / 128.7 / 7 | 0.20 s | settings read touches the data disk; tail is real |
| info.meta | 7.9 / 45.6 / 6 | 0.07 s | static metadata, measured with the same driver |
| browse.cache | 11.6 / 107.4 / 6 | 0.17 s | cache-stats read over the real cache; 1.5x of 107 ms |
| browse.list | 40.2 / 199.4 / 6 | 0.30 s | archive list over the real DB |
| browse.search | 299.9 / 3100.7 / 6 | 4.66 s | real archive search; old 1.0 s was a false green |
| browse.searchhard | 442.5 / 1809.7 / 6 | 2.72 s | second real search term; same correction |
| live.resolve | 5.1 / 646.4 / 12 | 0.97 s | real Kick master resolution over the network |
| vod.open | 90.7 / 117.1 / 12 | 0.18 s | real YouTube session create on the archived video |
| vod.heatmap | 25.3 / 33.7 / 12 | 0.06 s | real 543-bucket heatmap body |
| vod.seek | 5.1 / 30.7 / 12 | 0.05 s | real seek on the session opened by the previous step |
| channel.switch | 7.8 / 145.5 / 11 | 0.22 s | real live-status body (262 KB at measurement time) |

Verified inputs before the rows were written:
- `GET /api/channels/live-status` 200 → six `live[].is_live=true` Kick entries; `GET
  /api/live/Kick?slug=gaules` 200 with top-level `"is_live":true` and a real `.m3u8` URL.
  (`lubu / lubumr` answered `is_live:false` and was rejected.)
- `POST /api/preview/session` with the YouTube watch URL → 200 `{"session_id":..., "kind":"hls"}`.
- `GET /api/preview/heatmap/youtube/Pu7xsoh-K6k` 200 → `{"platform":"youtube","video_id":"Pu7xsoh-K6k",...}`;
  `expect` uses the always-present `"video_id":"Pu7xsoh-K6k"` substring.
- `POST /api/preview/session/{open.session_id}/seek` with `{"position_sec":30}` → 200 `{"ok":true,...}`.

## Gate runs and verdicts

```
py -3 scripts/metric-gate.py --selfcheck
  rc 0 — metric-gate selfcheck: tier both directions, missing driver, OVER breach, missing sample, bad tier — PASS
py -3 scripts/metric-gate.py --base-url http://127.0.0.1:7897 --driver C:/nonexistent/load_driver.py --journeys scripts/metric-journeys.tsv
  rc 3 — metric-gate: REFUSED — driver not found at C:\nonexistent\load_driver.py (set METRIC_LOAD_DRIVER)
py -3 scripts/metric-gate.py --base-url http://127.0.0.1:7897 --journeys C:/temp/journeys-no-tier.tsv --journeys-tier owner
  rc 3 — metric-gate: CANNOT-MEASURE — no tier column in C:\temp\journeys-no-tier.tsv; declare a tier on every journey row
```

Smoke gate argv (the orchestrator used `sys.executable` = `C:/Program Files/Python311/python.exe`):

```
PYTHONPATH="I:/!watcher" python -m watcher run --cpu 10 --single -- python scripts/metric-gate.py --base-url http://127.0.0.1:7897 --journeys-tier ci --level-seconds 60 --min-samples 5 --allow-load --out C:/temp/gate-ci-scorecard.tsv
  rc 2 — metric-gate: box load 82% CPU (limit 25%; --allow-load: the load is part of this claim)
          load_driver: 8 rows, 1 not PASS
          metric-gate: 8 rows, 1 breach(es) — scorecard C:\temp\gate-ci-scorecard.tsv
          BREACH journey.browse.list@1u OVER: p95 786.9 ms > ceiling 300 ms
          scorecard ids: boot.*(3), info.meta, browse.*(4) — ZERO owner rows
PYTHONPATH="I:/!watcher" python -m watcher run --cpu 10 --single -- python scripts/metric-gate.py --base-url http://127.0.0.1:7897 --journeys-tier owner --level-seconds 60 --min-samples 5 --allow-load --out C:/temp/gate-red-scorecard.tsv --journeys C:/temp/journeys-owner-red.tsv
  rc 2 — box load 81% CPU; temp copy had ONLY live.resolve ceiling divided by 10 (0.97 -> 0.097 s)
          BREACH journey.live.resolve@1u OVER: p95 1095.1 ms > ceiling 97 ms
          (also, honestly: BREACH journey.vod.open@1u OVER: p95 10320.7 ms > ceiling 180 ms)
PYTHONPATH="I:/!watcher" python -m watcher run --cpu 10 --single -- python scripts/metric-gate.py --base-url http://127.0.0.1:7897 --journeys-tier owner --level-seconds 60 --min-samples 5 --allow-load --out C:/temp/gate-owner-scorecard.tsv
  rc 2 — box load 78% CPU; load_driver: 5 rows, 4 not PASS
          BREACH journey.channel.switch@1u OVER: p95 284.8 ms > ceiling 220 ms
          BREACH journey.live.resolve@1u OVER: p95 1322.7 ms > ceiling 970 ms
          BREACH journey.vod.heatmap@1u OVER: p95 84.4 ms > ceiling 60 ms
          BREACH journey.vod.open@1u OVER: p95 11399.0 ms > ceiling 180 ms
          journey.vod.seek@1u p95 17.5 ms — PASS
```

The green arm is **honestly red**; no ceiling was inflated after seeing the breach. The box was at
78–82 % CPU (parallel lanes/owner activity), and `--allow-load` is part of every command above. The
gate now names four owner rows and one ci row that a 1.5x-quiet-window ceiling cannot hold. The
largest is a genuine cold/tail cost: repeated real YouTube session opens had p50 22–36 ms but one
10–11 s sample per 60 s window (n=8–11), which the old `expect`-only gates never surfaced.
p95 at this sample size is the worst sample, so these rows are noisy; the honest rc is reported
instead of a fabricated pass.

## Session hygiene / leftovers

- Measurement run created six sessions; each was deleted via `DELETE /api/preview/session/<sid>`
  (all rc 200) and `GET` on all six returned 404 afterwards. The extra probe session
  `a16eff8071cc1ecf` was also deleted and GET 404.
- Gate runs: cleanup found no new registry rows with the probe URL; the final registry has no row
  with `Pu7xsoh-K6k`. No browser, dev stack, driver or gate process is left running.
- Temp journey TSVs/scorecards under `C:/temp` were removed after the receipt was written.

## Benchmark history — REFUTE

`benchmark_history.py run --repo . --label journeys-20261126 --tier subsystem --gate` does **not**
cover journeys: `benchmark_history.py:170-172` keeps only metrics whose `tier == args.tier`, while
`benchmarks/budgets.json:161-162` puts `e2e.metric_journeys` in tier `e2e`. The sanctioned command
would append a subsystem snapshot, not a journey measurement, so **no history row was written and no
history row was hand-written**. Out-of-scope note for Main: `benchmarks/budgets.json:27` still claims
journey ceilings are 250–1000 ms, which is now stale (search is 4.66 s).

## LAND / REFUTE

- **LAND** — 13 rows, real `expect`, tier, measured ceiling and a command that flips it:
  `py -3 scripts/metric-gate.py --selfcheck` rc 0; red arm rc 2 with `BREACH journey.live.resolve@1u
  OVER: p95 1095.1 ms > ceiling 97 ms`.
- **LAND** — tier filter: ci arm printed `metric-gate: 8 rows` with zero owner ids; owner arm printed
  `metric-gate: 5 rows` with exactly the five owner ids.
- **LAND** — missing driver: rc 3 naming `C:\nonexistent\load_driver.py`; missing tier column: rc 3
  naming `C:\temp\journeys-no-tier.tsv`.
- **REFUTE** — "green with the real file": ci rc 2 (`browse.list`), owner rc 2 (four rows named
  above), each carrying its load reading. This is a measured breach, not a harness refusal.
- **REFUTE** — "the sanctioned `--tier subsystem` history command records journeys": it filters
  them out; no row written.
