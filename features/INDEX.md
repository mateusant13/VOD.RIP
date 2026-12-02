# Macro Feature Architecture — VOD.RIP

> Auto-synced from Git (`5eeef2a3`) at `2026-12-02T10:20:43Z` by `feature_map_sync.py`.
> Refine `how_it_works`, `inputs`, `outputs`, `interlinks`, `verify_cmd`, and `metric_ids` in `features/features.json` (set `"curated": true`) — re-syncs preserve curated contracts while keeping file lists & commits live.

## 1. Macro Feature Matrix

| Feature | Files | Commits | Inputs | Outputs | Interlinks | How It Works |
|---|---:|---:|---|---|---|---|
| `backend` | 845 | 361 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; IPC / UI state updates; Persisted files / DB state | runs, scripts, src, src/hooks | Macro subsystem owning 755 tracked code file(s) under `backend`; contract 2026-11-30 adds `backend/services/research.py::thread`, `backend/s |
| `e2e` | 14 | 1 | Environment variables / config | Structured stdout / logs | backend, runs, src, src/panels | Macro subsystem owning 12 tracked code file(s) under `e2e`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 404,  |
| `root-entrypoints` | 3 | 0 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; Persisted files / DB state | backend, runs, scripts, src | Macro subsystem owning 3 tracked code file(s) under `root-entrypoints`; recent evolution: live, chat, heatmap and pipeline work in one check |
| `runs` | 38 | 0 | CLI args / stdin; Environment variables / config | Persisted files / DB state; Structured stdout / logs | backend, scripts, src, src/components | Macro subsystem owning 36 tracked code file(s) under `runs`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each wat |
| `scripts` | 170 | 115 | CLI args / stdin; Environment variables / config; HTTP / API requests | HTTP / JSON responses; Persisted files / DB state; Structured stdout / logs | backend, runs, src, src/lib | Macro subsystem owning 128 tracked code file(s) under `scripts`; contract 2026-11-30 adds CLI entrypoints `scripts/vodrip-research.py thread |
| `src` | 135 | 17 | IPC / WebSocket events | IPC / UI state updates | backend, runs, src/components, src/hooks | Macro subsystem owning 134 tracked code file(s) under `src`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a  |
| `src/components` | 97 | 49 | HTTP / API requests | HTTP / JSON responses | backend, runs, src, src/hooks | Macro subsystem owning 91 tracked code file(s) under `src/components`; `src/components/GalleryView.tsx` will show stitched videos left and h |
| `src/hooks` | 18 | 1 | Caller arguments / internal API | Structured stdout / logs | backend, runs, scripts, src | Macro subsystem owning 18 tracked code file(s) under `src/hooks`; recent evolution: feat(live): context join cut, caption replay, DVR seek,  |
| `src/lib` | 13 | 0 | Caller arguments / internal API | Return values / side effects | backend, runs, src, src/hooks | Macro subsystem owning 13 tracked code file(s) under `src/lib`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment 4 |
| `src/panels` | 6 | 1 | Caller arguments / internal API | Return values / side effects | backend, runs, scripts, src | Macro subsystem owning 5 tracked code file(s) under `src/panels`; recent evolution: fix(perf,ui,preview): storm 60k->20 ops/s, first-segment |
| `src/styles` | 1 | 0 | Caller arguments / internal API | Return values / side effects | src | Macro subsystem owning 1 tracked code file(s) under `src/styles`. |
| `src/utils` | 2 | 0 | Caller arguments / internal API | Return values / side effects | runs, state | Macro subsystem owning 2 tracked code file(s) under `src/utils`. |
| `state` | 3 | 0 | CLI args / stdin | Persisted files / DB state; Structured stdout / logs | runs, scripts | Macro subsystem owning 3 tracked code file(s) under `state`; recent evolution: feat(search+transcribe): fix 7 audit-proven defects, each wat |
| `tools` | 7 | 0 | CLI args / stdin; Environment variables / config | Persisted files / DB state; Structured stdout / logs | backend, runs, scripts, src | Macro subsystem owning 6 tracked code file(s) under `tools`; recent evolution: feat(bend): law family 21 -- the admission is the media adjac |
| `vendor` | 62 | 22 | IPC / WebSocket events | IPC / UI state updates | backend, runs, scripts, src | Macro subsystem owning 62 tracked code file(s) under `vendor`; recent evolution: live, chat, heatmap and pipeline work in one checkpoint bef |

## 2. Subsystem Interconnection Graph

```mermaid
flowchart LR
  backend["backend (845 files)"]
  e2e["e2e (14 files)"]
  root_entrypoints["root-entrypoints (3 files)"]
  runs["runs (38 files)"]
  scripts["scripts (170 files)"]
  src["src (135 files)"]
  src_components["src/components (97 files)"]
  src_hooks["src/hooks (18 files)"]
  src_lib["src/lib (13 files)"]
  src_panels["src/panels (6 files)"]
  src_styles["src/styles (1 files)"]
  src_utils["src/utils (2 files)"]
  state["state (3 files)"]
  tools["tools (7 files)"]
  vendor["vendor (62 files)"]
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
- **How it works:** Macro subsystem owning 755 tracked code file(s) under `backend`; contract 2026-11-30 adds `backend/services/research.py::thread`, `backend/services/stitch.py`, `backend/routers/gallery.py` and `backend/services/hour_titles.py` (the latter three land at seat merge); recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** CLI args / stdin, Environment variables / config, HTTP / API requests, IPC / WebSocket events
- **Outputs:** HTTP / JSON responses, IPC / UI state updates, Persisted files / DB state, Structured stdout / logs
- **Interlinks:** runs, scripts, src, src/hooks, src/lib, src/utils, state, vendor
- **Verify command:** `python scripts/vodrip-research.py thread QUERY --days 7 --json; python -m pytest backend/tests/test_stitch.py backend/tests/test_hour_titles.py -q`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (845):** `backend/__init__.py`, `backend/__main_launcher__.py`, `backend/app.py`, `backend/asr_worker.py`, `backend/background_server.py`, `backend/conftest.py`, `backend/deps.py`, `backend/dev_server.py`, `backend/models/__init__.py`, `backend/models/schemas.py`, `backend/rotating_log.py`, `backend/routers/__init__.py` ...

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
- **How it works:** Macro subsystem owning 128 tracked code file(s) under `scripts`; contract 2026-11-30 adds CLI entrypoints `scripts/vodrip-research.py thread`, `scripts/vodrip-stitch.py` and `scripts/fetch-lfm25-mini.py` (the last two land at seat merge); recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** CLI args / stdin, Environment variables / config, HTTP / API requests
- **Outputs:** HTTP / JSON responses, Persisted files / DB state, Structured stdout / logs
- **Interlinks:** backend, runs, src, src/lib, state
- **Verify command:** `python scripts/vodrip-research.py thread QUERY --days 7 --json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (170):** `scripts/_api_latency_census.py`, `scripts/_devall_always_on_test.mjs`, `scripts/_devall_resource_bounds_test.mjs`, `scripts/_download_activity_test.mjs`, `scripts/_gate_noverdict_repro.mjs`, `scripts/_health_monitor_test.mjs`, `scripts/_npm_build.py`, `scripts/_omp-goal.ps1`, `scripts/_web_watchdog_test.mjs`, `scripts/agent-elevated-kill-broker.ps1`, `scripts/agent-kill.ps1`, `scripts/angles-harness.py` ...

### `src` — Src
- **How it works:** Macro subsystem owning 134 tracked code file(s) under `src`; recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** IPC / WebSocket events
- **Outputs:** IPC / UI state updates
- **Interlinks:** backend, runs, src/components, src/hooks, src/lib, src/utils, state, tools
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (135):** `src/App.channelWaveYield.test.tsx`, `src/App.chatOverlay.test.tsx`, `src/App.livePollConcurrency.test.tsx`, `src/App.resolveErrorSurface.test.tsx`, `src/App.tsx`, `src/ChannelExplorePopup.test.tsx`, `src/ChannelExplorePopup.tsx`, `src/ChannelExplorePopupLayoutLoop.test.tsx`, `src/LiveNowStrip.tsx`, `src/LocalFilePopup.test.tsx`, `src/LocalFilePopup.tsx`, `src/PanelResizeHandles.test.tsx` ...

### `src/components` — Src / Components
- **How it works:** Macro subsystem owning 91 tracked code file(s) under `src/components`; `src/components/GalleryView.tsx` will show stitched videos left and hour-by-hour chapters with thumbnail/title right, with an explicit text-only opt-in (contract 2026-11-30, lands at seat merge); recent evolution: fix(perf,preview,ui): live starts and VOD opens under 3 s, a loop that names its own stall
- **Inputs:** HTTP / API requests
- **Outputs:** HTTP / JSON responses
- **Interlinks:** backend, runs, src, src/hooks, src/lib, src/panels, src/utils, state, tools
- **Verify command:** `curl -s http://localhost:7897/api/gallery | python -m json.tool  # feed of GalleryView.tsx`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (97):** `src/components/ActiveDownloadsList.test.tsx`, `src/components/ActiveDownloadsList.tsx`, `src/components/ArchiveSearchPopup.test.tsx`, `src/components/ArchiveSearchPopup.tsx`, `src/components/ArchiveSearchPopupAgeParked.test.tsx`, `src/components/BotGateBanner.test.tsx`, `src/components/BotGateBanner.tsx`, `src/components/CaptionOverlay.tsx`, `src/components/CaptionsParkedNotice.test.tsx`, `src/components/CaptionsParkedNotice.tsx`, `src/components/ChannelAvatar.test.tsx`, `src/components/ChannelAvatar.tsx` ...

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
- **Key files (6):** `src/panels/ChannelList.tsx`, `src/panels/SelectedChannelPanel.test.tsx`, `src/panels/SelectedChannelPanel.tsx`, `src/panels/UrlTabPanel.tsx`, `src/panels/angles.platform.test.tsx`, `src/panels/channelSort.test.ts`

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
- **How it works:** Macro subsystem owning 62 tracked code file(s) under `vendor`; recent evolution: live, chat, heatmap and pipeline work in one checkpoint before worktree fan-out
- **Inputs:** IPC / WebSocket events
- **Outputs:** IPC / UI state updates
- **Interlinks:** backend, runs, scripts, src, state
- **Verify command:** `UNSET — bind in features/features.json`
- **Metric budgets:** UNSET — bind in benchmarks/budgets.json
- **Key files (62):** `vendor/_tools/ko-heavy-lock.cjs`, `vendor/_tools/test-clock.cjs`, `vendor/cookie-extension/src/@types/index.d.ts`, `vendor/cookie-extension/src/background.html`, `vendor/cookie-extension/src/background.js`, `vendor/cookie-extension/src/clip_assist.mjs`, `vendor/cookie-extension/src/iconfont/material-icons.css`, `vendor/cookie-extension/src/modules/cookie_bridge.mjs`, `vendor/cookie-extension/src/modules/cookie_format.mjs`, `vendor/cookie-extension/src/modules/get_all_cookies.mjs`, `vendor/cookie-extension/src/modules/save_to_file.mjs`, `vendor/cookie-extension/src/popup-options.css` ...
