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
| Kick Overlay (0.8.20) | Twitch adblock, muted/covered-player ordering, and the extension's own behavioural harness | primary | Done. `node vendor/kick-overlay/content-fix-test.cjs` → ALL 35 CHECKS PASSED (was red since 0.8.20: it assumed `content.js` was `content_scripts[0]`, pinned 0.8.6, and had no `ko-resolve-yt` stub). Three real defects it caught: the storage listener fired `apply()` mid-handler so a re-pick re-minted nothing; a stalled yt embed kept the amber "connecting" badge forever; `KO_VER` said 0.8.7 while the manifest said 0.8.20. `node scripts/stage-cookie-extension.mjs` stages a complete tree and no longer copies the browser-generated `_metadata/` |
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

## Parked worktrees: ported, superseded, or empty (2026-10-21)

Every branch ahead of `main` was measured two ways, because the usual diff lies
here: `git diff main..<branch>` shows 44k-85k deleted lines and 129-221 deleted
files even for branches holding one useful commit, since their merge bases are
old tips. The three-dot diff (`main...<branch>`) plus `git diff main <branch> --
<those files>` is what was actually read. **No branch was merged wholesale.**

| lane | result |
| --- | --- |
| gatehost-available | **ported** (test-only: Photon gate no longer needs an installed venv) |
| flake-hunt | **ported** (test-only: private sentinel in the pt-lang search test) |
| clip-editor | **ported** (the HANDOFF-mini-editor.md that was never committed) |
| age-park-hold-while-signed-out | **ported** (production: an age-gate park holds while signed out) + 7 tests |
| shorts-crashfix | **superseded** — main already has the corrected UUID group widths, `content_kind` on `ShortsCandidate`, and the `BackendContentFilter` signatures |
| shorts-crashfix-review | **ported whole range** (11 commits): Shorts no longer deleted by the clips cache merge, not counted as cached VODs/clips, excluded from both warm queues, settings-side filter restore extracted and tested. Typecheck clean, full suite 1271 passed / 82 files |
| audio-only-both-sites | **superseded** — main's `services/audio_format.py` + `test_audio_format_single_source.py` already centralise the spec for all three seams. Evidence-only commits reverted |
| asr-stall-supervisor | **one fragment ported** (`_log` must not raise, `ValueError` from a closed file). `_kill_child_tree` and the `None` vs `""` blind-patch contract already exist in main. Tooling (`run_real_wedge.py`, `probe_jobs.py`) not ported |
| obsv | **one fragment ported** (`is_sample`: summary/bookkeeping rows are not measurements — the 52% phantom unreachability). The other 8 commits are dated `STATE.md` journal entries |
| autoresearch/asr-wer | **superseded** — main's `scripts/autoresearch-loop.sh` already has the mutable-set dirty guard and the empty-diff tolerance. Stray fixture commit reverted |
| ejs-remote-solver | **two test commits ported** (`test_player_client_names.py` + its mutation proof). The both-cache purge and the grant are already in main and documented |
| live-budget-and-priority | **retire** — zero difference on every file it introduced; main already lacks the 329 lines it removed |
| 12 dirty-only lanes | nothing to finish: untracked scratch/log files only (`tmp_*`, `_probe*`, `out/`, `.scratch/`). `agent/wt-topology` holds a stale 2026-10-05 inventory snapshot that its generator must re-run |

Consequence for the ledger below: `gpt` CLI review was **not** run for these
commits (the CLI needs an interactive ChatGPT browser session). Every commit was
reviewed by reading the diff, tracing its callers, and running its own tests; the
numbers are recorded here rather than implied.

## Baseline and limits

- Checkout was already dirty before this work. Existing changes are not attributed
  to this execution.
- `report.md` is dated June 2026 and its claim of zero test infrastructure contradicts
  the current `package.json` scripts and existing frontend/backend test files.
- Initial Steady Watcher status reported `mood=emergency`; no heavy build, GPU job,
  archive cleanup, or process termination was started for this work.
- Full application correctness, absence of all leaks, 240 Hz behavior, and live
  platform playback have not been established by these source inspections.
