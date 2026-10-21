# Feature completion and resource stability

Started 2026-10-21. Owner requested Luna exploration, a plan, Luna implementation,
and primary-agent review. This is an execution ledger, not a claim that the whole
application has been audited or completed.

## Scope and working rules

- Compare the historical `todo.md` workstreams with current implementation before
  treating an item as missing. Follow the browser-to-proxy-to-API path for user
  experience and timing claims.
- Preserve existing local changes in preview backend/frontend and Kick Overlay.
  Assign separate files to implementers. Do not merge parked branches wholesale.
- Bound temporary resources and release resources at their actual lifecycle boundary.
  Never delete the user's archive, transcripts, chat, or downloads as a cleanup fix.
- Use focused regression checks with isolated scratch data; serialize expensive
  checks while Steady Watcher reports machine pressure.
- Primary agent reviews diffs and callers, fixes findings, and runs the mandatory
  `gpt -f ...` CLI review. A missing review or live check remains explicitly open.

## Execution order

1. **Explore:** Luna agents map actual feature gaps, frontend resource ownership,
   backend cache/temp retention, and supervisor resource limits.
2. **Stabilize resources:** implement demonstrated leaks and unbounded work before
   expanding background features. Each task includes its own regression evidence.
3. **Complete reachable features:** use the feature inventory to select concrete
   missing behavior; connect backend, UI, cancellation, and empty/error states.
4. **Review and validate:** inspect changes, run focused checks and CLI review,
   then exercise affected user paths through the running UI where applicable.
5. **Reconcile:** record delivered work and remaining gaps with evidence. Historical
   checklist entries alone never establish either completion or failure.

## Work ledger

| Area | Evidence / task | Owner | State |
| --- | --- | --- | --- |
| Supervisor | Log cap during writes (`createBoundedLogWriter`), active child roster (`trackActiveChild`/`terminateActiveChildren`), bounded tail reads (`tailLogFile`) | Luna supervisor_bounds | Done. `node scripts/_devall_resource_bounds_test.mjs` → "resource bounds self-check OK"; primary review read `devall_resources.mjs` in full (rotation generation marker, truncation detection, abort/drain handling, PID-reuse guard); `gpt` CLI review open |
| Backend resources | Bound failed prefetch attempts and hit bookkeeping; truthful failed eviction accounting | Luna explore_resources | Done. `backend/tests/test_prefetch_cache.py` → 16 passed. Lock (`_hit_persist_lock`) present around the shared throttle map; eviction counts only when the tree is actually gone and logs a warning when the budget survives all attempts |
| Download streams | Cancel reconnect timers and reject stale callbacks after unmount/removal | Luna explore_frontend | Done. `src/hooks/useDownloadStreams.test.tsx` green (positive reconnect + stale-callback cases); regenerated SSE handles now compare identity (`sources.get(id) === es`) |
| Direct MSE player | Quota retry loop, seek sequencing, awaits and object URL ownership; attach block moved so the HLS fallback exists before selection | Luna explore_frontend | Done (still opt-in via `USE_MSE_DIRECT`). `useDirectMSEPlayer.test.tsx` 6 passed, `tsc --noEmit` clean; test-file type debt (`MediaSourceReadyState`, narrowed `never`, ref nullability) fixed by primary |
| Entity watcher | Settings section wired to existing backend CRUD/scan; enable flag persisted | Luna explore_features | Done. `EntityWatchSection.test.tsx` 6 + `SettingsTab.test.tsx` 29 passed; i18n duplicate `Checking…` key removed (was silently overriding the update-checker string); added `apiPut` so the entity update stops borrowing `apiPost` with a method override |
| Cache relocation | Existing relocation helper has no production invoker | Luna cache_relocation | Open by design: read-only audit complete; automatic whole-root migration unsafe while writers run; no migration executed |

## Feature inventory from exploration

The nine workstreams in `todo.md` are largely historical. These findings are source
inspection, not live acceptance results:

- WS-1 queue priority has enqueue priority, worker ordering, and regression tests.
- WS-2 preview chat/transcript panel has APIs, UI integration, and tests.
- WS-3/4 language and original titles have schema/ingest/display paths and tests;
  language accuracy against real channels is still unverified here.
- WS-5 synthetic live IDs have guards on both frontend and backend.
- WS-6 fullscreen handlers exist; repeated toggling still needs browser verification.
- WS-7 entity watching has a daemon and APIs but was missing a frontend consumer.
- WS-8 cache selection is connected; existing-content relocation is not connected.
- WS-9 drag/resize uses rAF and pointer capture; this is not proof of 240 Hz pacing.

### Cache relocation boundary

`cache_root()` is resolved per operation, while already-running work retains its
previous paths. The root can hold resumable audio downloads, active HLS scratch,
diagnostics, and model references. `relocate_cache()` verifies a count and only one
file hash before source deletion. Connecting that whole-root operation to a settings
save would therefore risk moving active/non-disposable data. A safe implementation
needs a defined set of owned namespaces, writer quiescence, complete verification,
collision and path-relationship guards, and explicit failure recovery. This remains
open; cache routing alone is not recorded as migration completion.

## Baseline and limits

- Checkout was already dirty before this work. Existing changes are not attributed
  to this execution.
- `report.md` is dated June 2026 and its claim of zero test infrastructure contradicts
  the current `package.json` scripts and existing frontend/backend test files.
- Initial Steady Watcher status reported `mood=emergency`; no heavy build, GPU job,
  archive cleanup, or process termination was started for this work.
- Full application correctness, absence of all leaks, 240 Hz behavior, and live
  platform playback have not been established by these source inspections.
