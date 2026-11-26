# Behavioral Validation Contract — VOD.RIP

Every row names the real consumer surface, the expected observation, the arm that must FAIL, and the command
that produced the reading. A row without a proof command is `UNMEASURED`, never a pass. Numbers are the
2026-11-26 readings from `benchmarks/history.jsonl` and `state/preview-timing.jsonl` (hex-session rows only).

| ID | User Surface | Happy Path Expected | Adverse / Failure Arm | Proof Command |
|---|---|---|---|---|
| VAL-01 | Owner clicks a **live** channel row in the app at `http://localhost:7897` | first frame painted ≤ 3 000 ms; measured 1 028 ms (guest Chromium) / 556 ms (warm) | `--break-buffer` makes the same arm red (3 rebuffers, longest 2 106 ms) — a run that stays green there is a false green | `node scripts/verify-live-preview-3s.mjs --mode live` |
| VAL-02 | Owner opens a **VOD** / recent row | player ready ≤ 3 000 ms; measured 639 ms; a recently-opened row is warm (`cache_hit`, 15/15 shared segments, 203 → 0 ms) | stop the resolve route (`POST /api/preview/session` → 503): the card must say so, not spin | `node scripts/verify-live-preview-3s.mjs --mode vod` |
| VAL-03 | Owner hovers a **heatmap wave** | a bucket with heat > 0 reports its real message count; measured hover 1 498 ms to the label | a zero-traffic fixture must report 0 — the count may not be a constant | `node scripts/verify-heatmap-waves.mjs` (lane HeatmapGateDeterminism) |
| VAL-04 | Owner clicks a channel's **platform badge / photo** | content AND the avatar switch to the clicked platform in one action | clicking the already-active badge must not double-fetch (single-flight in `src/lib/channelWave.ts`) | `npm run test:unit -- platformSwitch` |
| VAL-05 | **294 px**-wide panel (narrow window) | no horizontal overflow (`scrollWidth <= clientWidth + 1`), every control reachable, at the channel page and the player | 1 200 px viewport must still pass — a layout arm that only passes at one width proves nothing | Playwright arm at 294 px (lane D4-owner-journeys) |
| VAL-06 | Owner edits a **platform slug** for a channel | the channel photo refreshes for the new slug without a reload | an unknown slug must fall back to the placeholder, never a stale photo | `npm run test:unit -- avatar` |
| VAL-07 | Owner drags the **live** player | no rebuffer after the first second; `LIVE_DELAY_AIM_RESERVE_SEC = 6` keeps a 6 s reserve | a 60 s stall in the upstream playlist must trigger the hedge after 0.15 s, not a spinner forever | `node scripts/verify-live-preview-3s.mjs --mode live --break-buffer` |
| VAL-08 | Owner opens the **chat panel** while a stream plays | every poll costs one memo hit (`_PANEL_MEMO_TTL_SEC` ≥ the 2 500 ms client cadence); no message is dropped when the DB is locked | a locked DB (`BEGIN IMMEDIATE` held) must requeue, never drop: cap 5 000 rows, drop-oldest with one warning per 10 s | `py -3 -m pytest backend/tests/test_chat_sink_flush_retry.py -q` |
| VAL-09 | **No response from server** on any card | the card names the failure (`outcome: 'answered' \| 'silent'`, `src/previewResolveError.ts`) instead of a blank spinner | a silent resolve must surface the silent branch — a spinner that never resolves is the defect | `py -3 -m pytest backend/tests/test_preview_timing*.py -q` |
| VAL-10 | The app is reached as **`localhost`** (IPv6 first on Windows) | `http://[::1]:7897/api/health` answers 200; connect 202.8 → 0.80 ms | binding `127.0.0.1` only must be refused by `basic.api_reachable_ipv6` (budget row) | `py -3 scripts/budget-probe.py --json` |
| VAL-11 | A **stale live serve** (playlist older than its TTL) | the stale window bridges to the refresh it kicks, bounded by `min(12 s, ttl + 3 × TARGETDURATION)`; age p95 7 334 ms vs a 12 000 ms ceiling | a ledger with no live session must read `CANNOT-MEASURE`, never 0 | `py -3 scripts/budget-probe.py --json` |

## Gate coverage (the rails that must all be green together)

| Rail | Command | Current verdict |
|---|---|---|
| metric budgets (basic + subsystem) | `py -3 scripts/benchmark_history.py run --repo . --label gate --tier basic --gate` | PASS (2/2 rows; the self-timing row was removed — a self-timing is not a budget) |
| feature map | `py -3 C:/Users/Administrador/.agents/skills/project-revival/scripts/feature_map_sync.py --repo . --gate` | PASS (15 features) |
| loop friction | `py -3 C:/Users/Administrador/.agents/skills/project-revival/scripts/loop_friction_audit.py measure --repo . --gate` | REFUSED — 5 OPEN until the twins land |
| codeintel balance | `codeintel health . --panorama --json` | PASS, balance 55 (floor 40), 37 monoliths |
| all four together | `py -3 scripts/revival-gate.py --repo .` | rc 2 (the friction rail) — and `scripts/verify.ps1` STEP 1 runs exactly this, exiting 2 on a red rail |
