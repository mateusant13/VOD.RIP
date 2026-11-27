# Macro Feature Architecture — VOD.RIP

> Auto-synced from Git (`a23681cb`) at `2026-11-27T08:58:48Z` by `feature_map_sync.py`.
> Refine `how_it_works`, `inputs`, `outputs`, `interlinks`, `verify_cmd`, and `metric_ids` in `features/features.json` (set `"curated": true`) — re-syncs preserve curated contracts while keeping file lists & commits live.

## 1. Macro Feature Matrix

| Feature | Files | Commits | Inputs | Outputs | Interlinks | How It Works |
|---|---:|---:|---|---|---|---|
| `backend` | 760 | 603 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; IPC / UI state updates; Persisted files / DB state | runs, scripts, src, src/hooks | Macro subsystem owning 755 tracked code file(s) under `backend`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s |
| `e2e` | 14 | 6 | Environment variables / config | Structured stdout / logs | backend, runs, src, src/panels | Macro subsystem owning 12 tracked code file(s) under `e2e`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 404,  |
| `root-entrypoints` | 3 | 2 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; Persisted files / DB state | backend, runs, scripts, src | Macro subsystem owning 3 tracked code file(s) under `root-entrypoints`; recent evolution: live, chat, heatmap and pipeline work in one check |
| `runs` | 38 | 9 | CLI args / stdin; Environment variables / config | Persisted files / DB state; Structured stdout / logs | backend, scripts, src, src/components | Macro subsystem owning 36 tracked code file(s) under `runs`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each wat |
| `scripts` | 136 | 98 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; Persisted files / DB state; Structured stdout / logs | backend, runs, src, src/lib | Macro subsystem owning 128 tracked code file(s) under `scripts`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s |
| `src` | 134 | 128 | IPC / WebSocket events | IPC / UI state updates | backend, runs, src/components, src/hooks | Macro subsystem owning 134 tracked code file(s) under `src`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a  |
| `src/components` | 91 | 125 | HTTP / API requests | HTTP / JSON responses | backend, runs, src, src/hooks | Macro subsystem owning 91 tracked code file(s) under `src/components`; recent evolution: fix(perf,preview,ui): live starts and VOD opens und |
| `src/hooks` | 18 | 14 | Caller arguments / internal API | Structured stdout / logs | backend, runs, scripts, src | Macro subsystem owning 18 tracked code file(s) under `src/hooks`; recent evolution: feat(live): context join cut, caption replay, DVR seek,  |
| `src/lib` | 13 | 13 | Caller arguments / internal API | Return values / side effects | backend, runs, src, src/hooks | Macro subsystem owning 13 tracked code file(s) under `src/lib`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 4 |
| `src/panels` | 5 | 15 | Caller arguments / internal API | Return values / side effects | backend, runs, scripts, src | Macro subsystem owning 5 tracked code file(s) under `src/panels`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment |
| `src/styles` | 1 | 0 | Caller arguments / internal API | Return values / side effects | src | Macro subsystem owning 1 tracked code file(s) under `src/styles`. |
| `src/utils` | 2 | 0 | Caller arguments / internal API | Return values / side effects | runs, state | Macro subsystem owning 2 tracked code file(s) under `src/utils`. |
| `state` | 3 | 0 | CLI args / stdin | Persisted files / DB state; Structured stdout / logs | runs, scripts | Macro subsystem owning 3 tracked code file(s) under `state`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each wat |
| `tools` | 7 | 6 | CLI args / stdin; Environment variables / config | Persisted files / DB state; Structured stdout / logs | backend, runs, scripts, src | Macro subsystem owning 6 tracked code file(s) under `tools`; recent evolution: feat(bend): law family 21 -- the admission is the media adjac |
| `vendor` | 59 | 9 | IPC / WebSocket events | IPC / UI state updates | backend, runs, scripts, src | Macro subsystem owning 59 tracked code file(s) under `vendor`; recent evolution: live, chat, heatmap and pipeline work in one checkpoint bef |

## 2. Subsystem Interconnection Graph

```mermaid
flowchart LR
  backend["backend (760 files)"]
  e2e["e2e (14 files)"]
  root_entrypoints["root-entrypoints (3 files)"]
  runs["runs (38 files)"]
  scripts["scripts (136 files)"]
  src["src (134 files)"]
  src_components["src/components (91 files)"]
  src_hooks["src/hooks (18 files)"]
  src_lib["src/lib (13 files)"]
  src_panels["src/panels (5 files)"]
  src_styles["src/styles (1 files)"]
  src_utils["src/utils (2 files)"]
  state["state (3 files)"]
  tools["tools (7 files)"]
  vendor["vendor (59 files)"]
  backend --> runs
  backend --> scripts
  backend --> src
  backend --> src_hooks
  backend --> src_lib
  backend --> src_utils
  e2e --> backend
  e2e --> runs
  e2e --> src
  e2e --> src_panels
  e2e --> src_styles
  e2e --> state
  root_entrypoints --> backend
  root_entrypoints --> runs
  root_entrypoints --> scripts
  root_entrypoints --> src
  root_entrypoints --> src_hooks
  root_entrypoints --> src_lib
  runs --> backend
  runs --> scripts
  runs --> src
  runs --> src_components
  runs --> src_lib
  runs --> src_panels
  scripts --> backend
  scripts --> runs
  scripts --> src
  scripts --> src_lib
  scripts --> state
  src --> backend
  src --> runs
  src --> src_components
  src --> src_hooks
  src --> src_lib
  src --> src_utils
  src_components --> backend
  src_components --> runs
  src_components --> src
  src_components --> src_hooks
  src_components --> src_lib
  src_components --> src_panels
  src_hooks --> backend
  src_hooks --> runs
  src_hooks --> scripts
  src_hooks --> src
  src_hooks --> src_components
  src_hooks --> src_lib
  src_lib --> backend
  src_lib --> runs
  src_lib --> src
  src_lib --> src_hooks
  src_lib --> state
  src_panels --> backend
  src_panels --> runs
  src_panels --> scripts
  src_panels --> src
  src_panels --> src_components
  src_panels --> src_utils
  src_styles --> src
  src_utils --> runs
  src_utils --> state
  state --> runs
  state --> scripts
  tools --> backend
  tools --> runs
  tools --> scripts
  tools --> src
  tools --> src_lib
  tools --> state
  vendor --> backend
  vendor --> runs
  vendor --> scripts
  vendor --> src
  vendor --> state
```

## 3. Per-Feature Contracts

### `backend` — Backend
- **How it works:** Macro subsystem owning 755 tracked code file(s) under `backend`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** CLI args / stdin, Environment variables / config, HTTP / API requests, IPC / WebSocket events
- **Outputs:** HTTP / JSON responses, IPC / UI state updates, Persisted files / DB state, Structured stdout / logs
- **Interlinks:** runs, scripts, src, src/hooks, src/lib, src/utils, state, vendor
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (760):** `backend/__init__.py`, `backend/__main_launcher__.py`, `backend/app.py`, `backend/asr_worker.py`, `backend/background_server.py`, `backend/conftest.py`, `backend/deps.py`, `backend/dev_server.py`, `backend/models/__init__.py`, `backend/models/schemas.py`, `backend/rotating_log.py`, `backend/routers/__init__.py` ...

### `e2e` — E2E
- **How it works:** Macro subsystem owning 12 tracked code file(s) under `e2e`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 404, all UI defects
- **Inputs:** Environment variables / config
- **Outputs:** Structured stdout / logs
- **Interlinks:** backend, runs, src, src/panels, src/styles, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (14):** `e2e/playwright.config.ts`, `e2e/playwright.instrument.config.ts`, `e2e/playwright.user.config.ts`, `e2e/tests/app.spec.ts`, `e2e/tests/frame-mode.spec.ts`, `e2e/tests/frame-popup-snap.spec.ts`, `e2e/tests/live-badge.spec.ts`, `e2e/tests/narrow-panel.spec.ts`, `e2e/tests/platform-badge.spec.ts`, `e2e/tests/preview-mse-direct.spec.ts`, `e2e/tests/preview-stress.spec.ts`, `e2e/tests/preview-user-latency.spec.ts` ...

### `root-entrypoints` — Root Entrypoints
- **How it works:** Macro subsystem owning 3 tracked code file(s) under `root-entrypoints`; recent evolution: live, chat, heatmap and pipeline work in one checkpoint before worktree fan-out
- **Inputs:** CLI args / stdin, Environment variables / config, HTTP / API requests
- **Outputs:** HTTP / JSON responses, Persisted files / DB state
- **Interlinks:** backend, runs, scripts, src, src/hooks, src/lib, src/utils, state, vendor
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (3):** `index.html`, `spec_helpers.py`, `vite.config.ts`

### `runs` — Runs
- **How it works:** Macro subsystem owning 36 tracked code file(s) under `runs`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each watched red then green
- **Inputs:** CLI args / stdin, Environment variables / config
- **Outputs:** Persisted files / DB state, Structured stdout / logs
- **Interlinks:** backend, scripts, src, src/components, src/lib, src/panels, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (38):** `runs/TC-20261109-data/clone-reset.py`, `runs/TC-20261109-data/clone-setup.py`, `runs/TC-20261109-data/head-watch.py`, `runs/TC-20261109-data/p5173-panel.js`, `runs/TC-20261109-data/p5173.html`, `runs/TC-20261109-data/pass-once.py`, `runs/TC-20261109-data/pass-twice.py`, `runs/TC-20261109-data/probe-click-lane.mjs`, `runs/TC-20261109-data/probe-warm-session-parity.py`, `runs/TC-20261109-data/probe-warm-session.py`, `runs/TC-20261109-data/time-warm-session.py`, `runs/TC-20261109-search-audit/fts_sync_proof.py` ...

### `scripts` — Scripts
- **How it works:** Macro subsystem owning 128 tracked code file(s) under `scripts`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** CLI args / stdin, Environment variables / config, HTTP / API requests
- **Outputs:** HTTP / JSON responses, Persisted files / DB state, Structured stdout / logs
- **Interlinks:** backend, runs, src, src/lib, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (136):** `scripts/_devall_always_on_test.mjs`, `scripts/_devall_resource_bounds_test.mjs`, `scripts/_download_activity_test.mjs`, `scripts/_gate_noverdict_repro.mjs`, `scripts/_health_monitor_test.mjs`, `scripts/_npm_build.py`, `scripts/_omp-goal.ps1`, `scripts/_web_watchdog_test.mjs`, `scripts/agent-elevated-kill-broker.ps1`, `scripts/agent-kill.ps1`, `scripts/angles-harness.py`, `scripts/angles-probe.py` ...

### `src` — Src
- **How it works:** Macro subsystem owning 134 tracked code file(s) under `src`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** IPC / WebSocket events
- **Outputs:** IPC / UI state updates
- **Interlinks:** backend, runs, src/components, src/hooks, src/lib, src/utils, state, tools
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (134):** `src/App.channelWaveYield.test.tsx`, `src/App.chatOverlay.test.tsx`, `src/App.livePollConcurrency.test.tsx`, `src/App.resolveErrorSurface.test.tsx`, `src/App.tsx`, `src/ChannelExplorePopup.test.tsx`, `src/ChannelExplorePopup.tsx`, `src/ChannelExplorePopupLayoutLoop.test.tsx`, `src/LiveNowStrip.tsx`, `src/LocalFilePopup.test.tsx`, `src/LocalFilePopup.tsx`, `src/PanelResizeHandles.test.tsx` ...

### `src/components` — Src / Components
- **How it works:** Macro subsystem owning 91 tracked code file(s) under `src/components`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** HTTP / API requests
- **Outputs:** HTTP / JSON responses
- **Interlinks:** backend, runs, src, src/hooks, src/lib, src/panels, src/utils, state, tools
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (91):** `src/components/ActiveDownloadsList.test.tsx`, `src/components/ActiveDownloadsList.tsx`, `src/components/ArchiveSearchPopup.test.tsx`, `src/components/ArchiveSearchPopup.tsx`, `src/components/ArchiveSearchPopupAgeParked.test.tsx`, `src/components/BotGateBanner.test.tsx`, `src/components/BotGateBanner.tsx`, `src/components/CaptionsParkedNotice.test.tsx`, `src/components/CaptionsParkedNotice.tsx`, `src/components/ChannelAvatar.test.tsx`, `src/components/ChannelAvatar.tsx`, `src/components/ChannelClipThumb.tsx` ...

### `src/hooks` — Src / Hooks
- **How it works:** Macro subsystem owning 18 tracked code file(s) under `src/hooks`; recent evolution: feat(live): context join cut, caption replay, DVR seek, neutral chrome
- **Inputs:** Caller arguments / internal API
- **Outputs:** Structured stdout / logs
- **Interlinks:** backend, runs, scripts, src, src/components, src/lib, src/panels, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (18):** `src/hooks/previewHls.ts`, `src/hooks/useApiClient.cache.test.ts`, `src/hooks/useApiClient.sharedGet.test.ts`, `src/hooks/useApiClient.ts`, `src/hooks/useChannelLiveStatus.ts`, `src/hooks/useChannelRefresh.paint.test.tsx`, `src/hooks/useChannelRefresh.ts`, `src/hooks/useDebouncedValue.ts`, `src/hooks/useDirectMSEPlayer.test.tsx`, `src/hooks/useDirectMSEPlayer.ts`, `src/hooks/useDownloadQueue.ts`, `src/hooks/useDownloadStreams.test.tsx` ...

### `src/lib` — Src / Lib
- **How it works:** Macro subsystem owning 13 tracked code file(s) under `src/lib`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 404, all UI defects
- **Inputs:** Caller arguments / internal API
- **Outputs:** Return values / side effects
- **Interlinks:** backend, runs, src, src/hooks, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (13):** `src/lib/backgroundBudget.hold.test.ts`, `src/lib/backgroundBudget.ts`, `src/lib/channelWave.test.ts`, `src/lib/channelWave.ts`, `src/lib/cookieAutoInstall.ts`, `src/lib/directApi.test.ts`, `src/lib/directApi.ts`, `src/lib/firstTime.ts`, `src/lib/liveEvents.test.ts`, `src/lib/liveEvents.ts`, `src/lib/onboarding.ts`, `src/lib/plugins.test.tsx` ...

### `src/panels` — Src / Panels
- **How it works:** Macro subsystem owning 5 tracked code file(s) under `src/panels`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 404, all UI defects
- **Inputs:** Caller arguments / internal API
- **Outputs:** Return values / side effects
- **Interlinks:** backend, runs, scripts, src, src/components, src/utils, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (5):** `src/panels/ChannelList.tsx`, `src/panels/SelectedChannelPanel.test.tsx`, `src/panels/SelectedChannelPanel.tsx`, `src/panels/UrlTabPanel.tsx`, `src/panels/channelSort.test.ts`

### `src/styles` — Src / Styles
- **How it works:** Macro subsystem owning 1 tracked code file(s) under `src/styles`.
- **Inputs:** Caller arguments / internal API
- **Outputs:** Return values / side effects
- **Interlinks:** src
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (1):** `src/styles/frame.css`

### `src/utils` — Src / Utils
- **How it works:** Macro subsystem owning 2 tracked code file(s) under `src/utils`.
- **Inputs:** Caller arguments / internal API
- **Outputs:** Return values / side effects
- **Interlinks:** runs, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (2):** `src/utils/fullscreenGate.test.ts`, `src/utils/fullscreenGate.ts`

### `state` — State
- **How it works:** Macro subsystem owning 3 tracked code file(s) under `state`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each watched red then green
- **Inputs:** CLI args / stdin
- **Outputs:** Persisted files / DB state, Structured stdout / logs
- **Interlinks:** runs, scripts
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (3):** `state/elevation/verify/probe-il.ps1`, `state/work/TC-20261025-cross-project-continuity/vodrip-lane/scratch/close_worklist.py`, `state/work/TC-20261025-cross-project-continuity/vodrip-lane/scratch/make_source_manifest.py`

### `tools` — Tools
- **How it works:** Macro subsystem owning 6 tracked code file(s) under `tools`; recent evolution: feat(bend): law family 21 -- the admission is the media adjacency, not a counter
- **Inputs:** CLI args / stdin, Environment variables / config
- **Outputs:** Persisted files / DB state, Structured stdout / logs
- **Interlinks:** backend, runs, scripts, src, src/lib, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (7):** `tools/bend_proof_ledger.py`, `tools/bend_verify.sh`, `tools/delta_minimize.py`, `tools/lowprio.py`, `tools/perf_offenders.py`, `tools/perf_probe.py`, `tools/smoke_paired.py`

### `vendor` — Vendor
- **How it works:** Macro subsystem owning 59 tracked code file(s) under `vendor`; recent evolution: live, chat, heatmap and pipeline work in one checkpoint before worktree fan-out
- **Inputs:** IPC / WebSocket events
- **Outputs:** IPC / UI state updates
- **Interlinks:** backend, runs, scripts, src, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (59):** `vendor/cookie-extension/src/@types/index.d.ts`, `vendor/cookie-extension/src/background.html`, `vendor/cookie-extension/src/background.js`, `vendor/cookie-extension/src/clip_assist.mjs`, `vendor/cookie-extension/src/iconfont/material-icons.css`, `vendor/cookie-extension/src/modules/cookie_bridge.mjs`, `vendor/cookie-extension/src/modules/cookie_format.mjs`, `vendor/cookie-extension/src/modules/get_all_cookies.mjs`, `vendor/cookie-extension/src/modules/save_to_file.mjs`, `vendor/cookie-extension/src/popup-options.css`, `vendor/cookie-extension/src/popup.css`, `vendor/cookie-extension/src/popup.dark.css` ...


## 4. Self-Improvement Memory (Auto-Projected from `revival/sim.jsonl`)

> **Single source of truth:** Never hand-edit this section — record via `sim_memory.py predict` / `observe` into `revival/sim.jsonl` and re-sync. That recorder is NOT a file in this repo: it lives in the shared skills tree (`C:/Users/Administrador/.agents/skills/project-revival/scripts/sim_memory.py`), untracked here, and the pre-commit hook names that absolute path.

| Root Cause ID | Hypothesis | Attempts (Pass/Fail) | Latest Rationale & Observed Outcome | Provenance |
|---|---|---:|---|---|
| `fail-fast-hang-risks` | Scripts and tests can block forever: 406 httpx calls, 12 subprocess runs, 9 Thread/Process.wait(), 12 unbounde | 1P / 0F | **The fail-fast rule asks every call that can block to declare its ceiling; a bound converts** -> Touched backend set 711 passed, 1 skipped, 0 failed (282.7 s) and the observability tree 39 passed; the four p | `deepseek-v4.1-flash` / `fail_fast_audit.py scan --gate + pytest on touched files` |
| `runtime-undefined-names` | A best-effort hook swallowed NameError: backend/services/preview/hls.py referenced _WARM_ON_SERVE_SEEN, _WARM_ | 1P / 0F | **A name that is never bound turns a feature into a no-op behind a bare except; ruff F821 is** -> ruff --select F821 backend: 66 to 0; the warm-on-serve hook is driven by test_the_warm_on_serve_hook_is_wired_ | `deepseek-v4.1-flash` / `ruff --select F821 + pytest warm_on_serve arms + touched suite` |
| `unsupportable-instrument-verdict` | A rail that reports PASS/FAIL/NOT_MEASURED for a population it never read is the defect: it turns a broken ins | 1P / 0F | **Owner law 2026-11-27: a green that cannot fail is a defect, and a refusal is repaired by p** -> Gate self-tests 10 passed twice; scripts console-flag scan 0 offenders; harness-console-hide --check VERDICT P | `hy4-flash-free` / `pytest scripts/observability/tests/test_verify_gate.py -k 'TestOnePytestAtATime or TestGateEndToEnd' + scripts/harness-console-hide.py --check + pytest backend/tests/test_channel_index.py test_channel_instant_paint.py test_cache_dir_router.py` |
| `generation-bound-scope` | A memory bound applied to a loop with no respawner stops the work instead of freeing memory; the bound must be | 1P / 0F | **The relaunch measured the in-process host winning the worker mutex ("Detached worker exite** -> 6 passed in 4.48 s (was 3 arms in 6b8ab41e). Relaunch evidence that motivated the scope: the surface log reads | `deepseek-v4.1-flash` / `pytest backend/tests/test_transcribe_generation_bound.py` |
| `load-bound-latency-rows` | A latency row read on a box above its declared ceiling describes the queue, not the product, so the honest ins | 1P / 0F | **v4.2.2 forbids parking a rail's refusal: the bounded audit reads the refusal's own numbers** -> Refusal is the measurement: 71.3 % load against the declared 25 % ceiling, so the latency rows report CANNOT-M | `deepseek-v4.1-flash` / `scripts/budget-probe.py (budgets:subsystem row family)` |
| `generation-release-wiring` | The app-hosted transcription worker has no respawner, so the process-exit generation bound can never apply to  | 1P / 0F | **Measured 2026-11-27: the live generation is `run.py` hosting the worker in-process (bounde** -> Real recognizers, psutil private: 2 572.8 MB loaded -> 1 550.6 MB after release (-1 022.2 MB in 0.23 s), reloa | `deepseek-v4.1-flash` / `pytest backend/tests/test_transcribe_generation_bound.py` |
