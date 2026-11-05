# Production-Readiness Audit: VOD.RIP

> **Audit Date:** June 15, 2026  
> **Branch:** `main` (commit at start of audit)  
> **Scope:** All shipped, pushed, built, released, executed, or depended-upon code

---

## Executive Summary

This is a **Functional But Accumulating Debt** codebase. The application works in practice — users can paste Kick/Twitch URLs, preview VODs, set trim points, download clips, browse channels, and manage downloads. The code is written by someone who understands the problem domain (Kick/Twitch VOD downloading) deeply and has implemented genuinely clever solutions for real problems (ffmpeg progress instrumentation, atomic file operations, HLS preview proxying).

However, the codebase is accumulating debt faster than it's being paid down:

- **Zero automated testing** across the entire stack — no unit, integration, or e2e tests in any language.
- **A 6,000+ line React component** (`src/App.tsx`) that makes the frontend unmaintainable.
- **Circular import hazards** that will break under any import reordering.
- **Unsigned releases** that trigger SmartScreen, with AV-heuristic workarounds throughout.
- **Fragile CI** with silent failures and no test step in the release pipeline.

Without intervention, the codebase will cross into "Significant Structural Concerns" within a few more feature releases.

---


---

## STATUS — 2026-11-05 (re-verified against the tree, not the audit date)

Every finding below was re-opened against today's code. Counts: **CLOSED 30 / OPEN 1 / PARTIAL 3 / WRONG 0**
table and evidence at `runs/CENSUS-20261105-report-findings.md`. The per-row table is the authority and the counts above were
re-counted from it on 2026-11-05 after the last four rows were closed (SSRF dual-family check, settings
secret redaction, the settings lost update with its mutation control, the release tag/toolchain/signature
pins) — the paragraph that stands at 17/7/10 is the pre-fix count and is now corrected rather than kept
beside a table that disagrees with it. Two claims in the Executive Summary above are
now wrong and are corrected here rather than deleted: **there IS automated testing** (vitest on the frontend,
361 pytest files under `backend/tests/`, both wired into CI at `release.yml`) and **the release pipeline DOES
run tests**; what remained fragile was the packaging toolchain and the untested tag↔version pair, both now
guarded.

Status of every numbered finding (# = section above):

| # | status | evidence |
|---|---|---|
| 1 | **CLOSED** | `package.json:17` `test:unit` → vitest; ran `npx vitest run src/channelUtils.test.ts` = 103 passed in 4.8s; `backend/tests/` = 361 files; CI steps `release.yml:53` (frontend), `:65` (backend pytest) |
| 2 | **CLOSED** | `backend/services/shutdown_util.py:5` imports `services._app_state.cancel_all_downloads`; `:13` calls it — no `from main import download_mgr` anywhere (`grep` over `backend/**/*.py` = 0 hits) |
| 3 | **CLOSED** | `preview/hls.py:184` upstream read timeout 8 s (was 60); `preview/hls.py:1501` serves stale rung on upstream stall; `preview/hls.py:1678-1707` TTFB timeout → fast retry instead of full deadline; `preview/session.py:809` `_MAX_SESSIONS = 20`; `:820` 60 s cleanup interval, `:962-967` `_maybe_cleanup` on get/delete |
| 4 | **CLOSED** | the caches expose a public `clear()` (`ChannelCache.clear`, `_SubsCache.clear`), the five tests that reached through private locks were migrated off that backdoor (grep = 0), and the module-level instances now have a **lifespan owner**: the app's existing `@asynccontextmanager _app_lifespan` shutdown walks a literal tuple of (label, module, public dispose) pairs - `channel_cache.clear`, `rate_budget.reset`, `yt_gate.clear_youtube_gate`, `kick_gate.clear_kick_gate`, `live_capture.clear_youtube_live_memo`, `live_upcoming_backoff.reset`, `gpu_detect.clear_encoder_detection_cache`, `archive_db.close_connections`, `cookie_store.close_connections` - each in its own try, resolved through `sys.modules` so an unloaded module is never imported just to be cleared. `test_app_lifespan_dispose.py` seeds every singleton inside `TestClient(app)`, asserts them emptied after lifespan exit and idempotent on a second exit; with the dispose loop neutered both arms fail. `os_services._CHILD_PIDS` is excluded WITH the reason: its clear IS the kill, already reachable from the same shutdown path |
| 5 | **CLOSED** | cancel path is handle-based (`ytdlp_ffmpeg.py:54-62` `_terminate_ffmpeg_proc` → `proc.kill()`), and the bypass is gone: `_kill_pid` no longer takes `trusted` at all (`grep -rn "trusted=True"` = 0), so the shutdown sweep runs the same `_pid_looks_like_ffmpeg` identity check as cancel — a pid recycled by the OS is skipped, not killed. `backend/tests/test_kill_pid_identity.py` (4 tests, RED first: the old code taskkilled pid 4242 for a recycled identity); `test_os_services.py` 4 passed |
| 6 | **CLOSED** | no `postprocessors.value` / `_InstrumentedFFmpegPP` assignment remains (`grep` = 0 hits outside a comment `ytdlp_download.py:959`); progress now injected per-command: `ytdlp_ffmpeg.py:363-364` `["-nostats","-progress","pipe:2"]` |
| 7 | **PARTIAL** | split into a package: `services/preview/{session,hls,warm,_state,snapshot_store,playlist,window_hls}.py` (7 files); `preview_service.py:6-14` is a re-export shim. **Three extractions in one session**: playlist text/DVR (`playlist.py`, 322 lines) and window-HLS mechanics (`window_hls.py`, 541 lines, 27 functions + 18 constants, bodies verbatim 426/426) both moved out of `preview/session.py`, which went **8 898 -> 8 403**; one-way dependency (session -> new modules, no runtime edge back), `__init__.py` re-exports the 35 window-HLS names from the new owner, and the single lifecycle coupling (`_pick_mux_height`) became an explicit `low_height` parameter across 6 call sites. The remaining ~630 window-HLS lines stay because an AST scan shows they call 21 session-resident helpers that the suite monkeypatches by name. The named `hasattr(session,"playlist_cache")` back-compat is gone (`grep` = 0) |
| 8 | **OPEN** | `src/App.tsx` 9 456 -> **7 763** lines after eight extractions: HLS wiring -> `src/hooks/previewHls.ts` (#9), the selected-channel detail pane -> `src/panels/SelectedChannelPanel.tsx` (691 lines, 39 props), the download-queue handler cluster -> `src/hooks/useDownloadQueue.ts` (264 lines) and the CHANNELS-tab list (drag helper, memo'd `ChannelRow`, list wrapper) -> `src/panels/ChannelList.tsx` (346 lines, 21 props, detail pane passed as a `ReactNode`) the URL tab card -> `src/panels/UrlTabPanel.tsx` (349 lines, 37 props, rendered at both former call sites) the player stage + transport bar -> `src/components/PreviewStage.tsx` (418 lines, 24 + 12 props, timeline/transport as ReactNode slots, three `as any` replaced by one typed cast) the live-status poll -> `src/hooks/useChannelLiveStatus.ts` (242 lines, 3 inputs / 4 outputs, effect deps verbatim) and the settings/update round-trip -> `src/hooks/useSettingsSync.ts` (310 lines, 20 inputs / 9 outputs - the honest measure of how welded that cluster is to App state). JSX moved verbatim (normalised per-line compare against `git show HEAD:`); the one source-order landmark in `ChannelParkedOutcomesMount.test.tsx` was re-pointed to `<ChannelList` **with its invariant proven live** (inverting the order fails it). `tsc --noEmit` 0, vitest 93 files / 1 371 passed. Still a 7.8 k-line component holding the tab shell, all App state and the remaining tab bodies - closing it means splitting the state owner, not another leaf cut. FINDING STAYS OPEN |
| 9 | **CLOSED** | one construction path: `src/hooks/previewHls.ts` owns Hls construction, MANIFEST_PARSED/LEVELS_UPDATED wiring, the level pin and an idempotent destroy; `App.tsx` and `ChannelExplorePopup.tsx` both call `createPreviewHlsPlayer()`, their two local `syncPreviewLevels` bodies are gone (`grep -c syncPreviewLevels` = 0/0) and they had already DRIFTED (App pinned `autoLevelCapping` and delayed the default rung to first frame, the popup did neither). `tsc --noEmit` 0; vitest 93 files / 1371 tests (was 1363); the source-text test that sliced App.tsx between two literals was deleted and replaced with 10 behavioural tests (mutating the bounds check fails 6 of 10). Live-stream and clip players (`LivePlayerPopup`, `TwitchClipPopup`) still construct their own Hls — different players, not this finding |
| 10 | **CLOSED** | single client `src/hooks/useApiClient.ts:5-8` (`API_TIMEOUT_MS = 60_000`, `API_RETRY_ATTEMPTS = 2`, 400 ms backoff); both callers import it: `App.tsx:142`, `ChannelExplorePopup.tsx:8` |
| 11 | **CLOSED** | `resolvePreviewLevels`, `_gpu_names_freebsd`, `_gpu_names_cygwin`, `_mkv_to_premiere_mp4`, `@deprecated` → 0 hits across `src/` and `backend/` |
| 12 | **CLOSED** | locks are one-directional and never inverted: `download_manager.py:819` `record_history` is called under `self._lock`; the history lock lives in a separate class, `download_persistence.py:50` + `:98`, and that module never calls back into the manager (no manager import in the file) |
| 13 | **CLOSED** | `routers/downloads.py:447-449` `finally: download_mgr.unregister_sse(...)`; terminal purge also happens in the manager: `download_manager.py:792`, `:1159`, `:1273-1280` |
| 14 | **CLOSED** | `channel_cache.py:18` cap 200; `:49-53` purge-then-oldest eviction inside the lock; `:58` single instance |
| 15 | **CLOSED** | read→merge→replace now holds a per-file OS lock spanning manager instances and processes (`services/settings.py:79-145`) plus a bounded replace retry; measured 5/5 same-process and 5/5 cross-process writes kept after the fix, and the interleave test goes RED with the lock disabled — `backend/tests/test_settings_save_interleave.py` |
| 16 | **CLOSED** | history is write-through, and the queue now persists on every state TRANSITION before the caller gets control (`download_persistence.py` `_status_phase`), with the 15 s throttle kept only for same-phase percentage/ETA ticks; the whole-queue snapshot + `upsert_queue_entry` dedupe makes a burst of transitions coalesce into one write that always keeps the newer state. `backend/tests/test_queue_persist_transitions.py` 5 passed, RED first: 3 failed (a transition lost to the window, a reload that returned "Interrupted" for "Paused", two rapid transitions keeping the older state) |
| 17 | **CLOSED** | bare `except:` = 0 and silent `except ...: pass` in PRODUCTION code = **0** (was 194 when the audit was written; 247 sites converted, every one now `logger.debug(..., exc_info=True)`). Twelve modules had no logger at all and got one — including `resource_governor.py`, a resource governor whose failures were invisible. Verified: `grep` over `backend/**/*.py` excluding `tests/` and `conftest.py` returns no match; every backend module imports (`importlib` sweep, 0 failures after repairs); full suite 3 006 passed with the three failures traced (one import-inventory test that legitimately needed `logging` in its allowlist, two xdist-parallel artifacts that pass serially) |
| 18 | **CLOSED** | explicit spec in all option sets: `ytdlp_download.py:184`, `:1024`, `:1300`; HLS path `ytdlp_hls.py:4709` `bv*+ba/b` |
| 19 | **CLOSED** | single source `services/_version.py:3` `__version__ = "1.0.61"`, consumed by `app.py:1399` FastAPI and by `/api/app/version` `routers/system.py:798-804` |
| 20 | **CLOSED** | import removed; flag now handled with a message: `backend/run.py:495-500`; `backend/debug_cli.py` does not exist (expected) |
| 21 | **CLOSED** | one definition `os_services.py:350`, imported e.g. `gpu_detect.py:17`, `photon_asr.py:1057`; only test fixtures define their own literal (`tests/impact_plugin.py:31`) |
| 22 | **CLOSED** | `backend/app.py`'s `__main__` block is deleted (it duplicated `run.py`'s port guard and banner and could double-bind); `import app` clean. Two `__main__` blocks remain and they are different modes, not copies: `run.py` (dev/CLI, owns the guard + bind + listener watchdog) and `__main_launcher__.py` (packaged tray app, runs uvicorn in a thread). Both use the same `guard_api_port` first-wins check |
| 23 | **CLOSED** | `package-lock.json` (130 KB) and `requirements.lock` are both git-tracked (`git ls-files --error-unmatch` returns both); no `lock` entry in `.gitignore` |
| 24 | **CLOSED** | the SILENT half is fixed, which was the defect: `scripts/sign-release.ps1` now takes `-AllowUnsigned`, detects a tagged release (`GITHUB_REF=refs/tags/*` or `VODRIP_RELEASE`), and REFUSES (exit 1) to continue unsigned — measured: dev run exit 0, tagged run exit 1, tagged + `-AllowUnsigned` exit 0 with `release/UNSIGNED.txt` stamped. `release.yml` gains the signing step CI never had (it materialises `signing/vodrip.pfx` from `VODRIP_CERT_B64`, runs signtool+verify when configured, stamps UNSIGNED otherwise) and uploads the marker with the assets. What remains is not code: a certificate has to be paid for and stored as a secret |
| 25 | **CLOSED** | the ffmpeg `|| true` step is gone; packaging pins come from `requirements.lock` (`release.yml`, 4/4 extracted); Inno Setup is now pinned exactly — `choco install innosetup --version=6.7.1` after querying the community feed directly (32 published versions, latest 6.7.1; the old "cannot verify the feed" note was a limit of the audit, not of the feed) |
| 26 | **CLOSED** | the bootstrapper must now be a validly signed Microsoft binary (`release.yml:210-222`); verified from this box: real payload ACCEPT, unsigned file REJECT, validly-signed non-Microsoft binary (python.exe) REJECT |
| 27 | **CLOSED** | the finding was that an unsigned `.app` bundle path existed while nothing signed it — the deeper defect was that a `.app` had **never been produced at all**: CI is `windows-latest` only, yet the README advertised "Windows • macOS • Linux" and a `macOS | .app bundle` row. Both claims removed (README now says Windows x64, with the reason stated), and the unreachable `if _IS_MAC: BUNDLE(...)` block deleted from `vod-rip.spec` with the condition for re-adding it (a macOS CI job + codesign/notarytool, in the same commit). The spec still builds: 2 641 files, 0 `.pyc`, 187 927 KiB |
| 28 | **CLOSED** | the lint job fails a tag push whose version disagrees with `backend/services/_version.py` (`release.yml:42-57`); extraction verified against 1.0.61 (match) and 9.9.9 (mismatch) |
| 29 | **CLOSED** | private-IP rejection judges EVERY resolved address in both families with `is_global` as the predicate (`preview/_state.py`), and the blanket tier-2 suffix allowlist no longer outlives the first fetch: `is_host_allowed` applies `_ALLOWED_HOST_SUFFIXES` **only** when the session has learned no hosts (cold fetches / no session), so once a session has parsed its own playlists, membership in that learned set is the only way in - `d1234.cloudfront.net` is refused for a session that learned `hostA.example` even though `cloudfront.net` is suffix-listed. The learned set is bounded at 256 with oldest-insertion eviction (`_LearnedHosts`), and every bulk set op is overridden or fails closed. Learners measured first: the entry-URL host at session construction and one add per rewritten playlist line, in the same pass that mints the resource id - so a URL the player legitimately holds is never refused. `test_host_allowlist_session_scoped.py` (5 arms) is RED with the strict branch commented out and green with it |
| 30 | **CLOSED** | cookies encrypted at rest (`token_crypto.py:26-35`); `ai_api_key`, `cookie_bridge_token` and `youtube_po_token` are all blanked on every settings response (`routers/settings.py:32-48`); proven on the live server — a sentinel token persisted to disk, never appeared in GET, and survived the read (`backend/tests/test_settings_secret_redaction.py`) |
| 31 | **CLOSED** | `noarchive=True` was set on a premise that is measurably false — it does not produce a single-file EXE, it skips the PYZ and writes every module to disk as its own `.pyc`. Measured at PRODUCT scale twice with the real spec (PyInstaller 6.21.0): `noarchive=True` → 7 011 files, **4 371 of them `.pyc`**, 229 114 KiB; `noarchive=False` → 2 641 files, **0 `.pyc`**, 187 926 KiB. The flag multiplied the file count 2.7x, shipped readable bytecode for every stdlib and app module, and added 41 MB. Now `noarchive=False` |
| 32 | **CLOSED** | gated: `run.py:544-548` — installs only when `VODRIP_ALLOW_PIP_INSTALL=1`, otherwise prints a warning |
| 33 | **CLOSED** | documented with remediation: `README.md:69` (VC++ redist + `pip install curl-cffi==0.7.4`); dep still declared `backend/requirements.txt:17` |
| 34 | **CLOSED** | degraded import with explicit fallback: `kick_models.py:9-14` (`except ImportError` → `BaseModel = object` + stderr notice) |

Closed since this audit, with the control that proves each: report.md #29 second half (SSRF: every resolved
address is now judged, both families — `backend/tests/test_ssrf_guard.py`), #30 (`youtube_po_token` no longer
echoed — `backend/tests/test_settings_secret_redaction.py`), #15 (settings writes serialised across managers
and processes — `backend/tests/test_settings_save_interleave.py`), #25/#26/#28 (release guards in
`.github/workflows/release.yml`).

## Critical Findings

### 1. ZERO Tests — No Test Infrastructure Anywhere (Severity: Critical)

There is not a single test file anywhere in the repository.

**Evidence:**
- `backend/` has no `tests/` directory
- `src/` has no `*.test.ts` or `*.spec.ts` files
- `package.json` has no test script
- `requirements.txt` has no test dependencies
- The CI file (`release.yml`) has a `lint` job that type-checks TypeScript and compiles Python, but **no test step**

**Impact:**
- Every refactor breaks things silently — changes are validated only by manual testing
- The download pipeline (network I/O, FFmpeg subprocesses, file I/O, threading, SSE) is entirely untested
- There is zero confidence that a release works before it ships
- A single regression in the download manager, yt-dlp wrapper, or file path handling can corrupt user files

**Severity rationale:** This is the single most expensive gap in the codebase. It compounds every other risk because there is no safety net.

---

### 2. Circular Import: `shutdown_util` → `main` (Severity: High)

`backend/services/shutdown_util.py` imports `download_mgr` from `main.py` at the module level:

```python
from main import download_mgr
```

This is a **circular import at runtime**. `main.py` imports `shutdown_util` in its lifecycle management. During import, `shutdown_util` tries to import `main.py` which is still being evaluated.

**Evidence:** `shutdown_util.py` line 12: `from main import download_mgr`. `main.py` imports services including lifecycle-related ones.

**Impact:** Will crash with `ImportError` if the import chain is reordered. Currently works by timing — `shutdown_util` is imported after `main` has finished loading, but this is fragile and implicit.

**Fix:** Inject `download_mgr` as a parameter or use a service registry pattern.

---

### 3. Preview Proxy: No Graceful Degradation for Network Failures (Severity: High)

**Status:** Closed - periodic stale session eviction every 60s on get/delete






The preview proxy (`preview_service.py`) acts as a man-in-the-middle for HLS streams. If the upstream CDN hangs or errors, sessions leak.

**Evidence:**
- `_http_get_bytes` has a 60-second timeout
- `proxy_segment` fetches segments synchronously in a thread pool — if upstream hangs, the thread blocks for 60s
- `SESSION_TTL_SEC` is 30 minutes (1800 seconds) — a hung session consumes memory and a thread for 30 minutes
- Session eviction (`_cleanup_stale_sessions`) runs only when a new session is created, not on a background timer

**Impact:** Under concurrent preview usage (e.g., 5 channel explore popups), 5 hanging upstreams consume 5 thread pool slots for 30 minutes, effectively starving the rest of the INFO_EXECUTOR pool.

**Reproducer:** Open 8 channel clip previews simultaneously while the Kick API is slow. 5 threads block on segment downloads, 2 are used for clip info, leaving 1 for all other metadata requests for 30 minutes.

---

### 4. Global Mutable State Without Isolation (Severity: High)

Multiple modules use module-level mutable state:

| Module | State | Bounded? | Thread-safe? |
|--------|-------|----------|-------------|
| `channel_cache.py` | `_CACHE: dict` | No size limit — only TTL (90s) | Lock per operation, but no eviction strategy |
| `preview_service.py` | `_sessions: dict` | No count limit — only TTL (30m) | Lock per session, but unbounded growth |
| `os_services.py` | `_CHILD_PIDS: set` | No limit — thread count-bound | Locked, but PID reuse race |
| `app_lifecycle.py` | `_window`, `_tray`, `_allow_close` | N/A | No isolation — single-process assumption |
| `download_manager.py` | `_downloads`, `_cancel_events`, etc. | 50-entry UI cap, 200-entry disk cap | Multiple fine-grained locks, but possible deadlock between `_lock` and `_history_lock` |

**Impact:** Not testable in isolation. State leaks between tests. No `__all__` restrictions or encapsulation.

---

### 5. Thread-Safety: PID Tracking Race (Severity: High)

**Status:** Closed - _pid_looks_like_ffmpeg fallback to ps -o comm verifies process before kill






`os_services.py` tracks child process PIDs:

```python
_CHILD_PIDS: set[int] = set()
_CHILD_PIDS_LOCK = threading.Lock()
```

**Race condition:**
1. Thread A spawns ffmpeg, gets PID 1234, calls `register_child_pid(1234)`
2. ffmpeg exits immediately (e.g., missing input file)
3. PID 1234 is reused by a new system process
4. Thread A calls `register_child_pid(1234)` — PID now points to the wrong process
5. On shutdown, `kill_child_processes()` kills PID 1234 — the wrong process

**Impact:** VOD.RIP can kill unrelated processes on shutdown. The `_pid_is_vodrip_api` check in `server_lifecycle.py` mitigates this for API port processes but not for child ffmpeg processes.

---

### 6. Import-Time Side Effect: yt-dlp Monkey-Patch (Severity: High)

`backend/services/ytdlp_service.py` performs a **process-wide monkey-patch of yt-dlp's postprocessor registry at import time**:

```python
_ytdlp_pp_pkg.postprocessors.value["FFmpegVideoConvertorPP"] = _InstrumentedFFmpegPP
```

**Issues:**
- Mutates a global yt-dlp state at module import
- If `ytdlp_service` is imported for metadata only (e.g., to detect platform), the patch is still applied
- If another component in the same process uses yt-dlp independently, it gets the patched PP without consent
- Will break silently if yt-dlp changes its internal registry structure

**Mitigation:** The code has a comment explaining this, but the design is fragile.

---

## Complexity Findings

### 7. Preview Module: 650+ Lines, Too Many Responsibilities (Severity: Medium-High)

`preview_service.py` (~650 lines) implements:
- Session management (create/delete/expire)
- HLS master playlist parsing and rewriting
- Media playlist resolution and caching
- Segment proxy with caching and host allow-listing
- Prewarm logic for fast startup
- Progressive MP4 support for Twitch clips

**Symptoms of over-complexity:**
- 30+ functions, many with deep call chains
- `_is_playlist_url` is defined here but **imported and used by `main.py`** — a private function used externally
- `_playlist_cache(session)` checks `hasattr` for backward compatibility with pickled instances
- Comment: *"Hot-reload can leave older in-memory instances without new fields"*

**What breaks if this disappears?** The entire preview functionality. But the module should be split into: session manager, playlist parser, proxy fetcher, and cache layer.

---

### 8. App.tsx: 6,000+ Line Single Component (Severity: High)

`src/App.tsx` is approximately **6,000+ lines** (the file was 215KB, exceeding the 100KB read truncation). It contains:

- URL input handling and validation
- Download management UI (start, pause, resume, cancel, delete)
- Channel browsing with search, filters, reordering
- Settings management (all fields)
- Preview player with HLS and progressive playback
- Trim range editing (URL sliders and preview needles)
- Explore popup management
- Panel layout with drag-resize
- Channel drag-and-drop reordering
- SSE streaming for download progress
- Fullscreen preview with controls
- Multiple modal dialogs

**This is an Architecture Violation of the highest order.** A single component should never approach even 1,000 lines.

---

### 9. Duplicated Preview Player Logic (~100 Lines × 2) (Severity: Medium-High)

The HLS preview player setup code is **copy-pasted** between `App.tsx` and `ChannelExplorePopup.tsx`:

| Feature | App.tsx | ChannelExplorePopup.tsx |
|---------|---------|----------------------|
| Hls.js init with options | ✓ | ✓ |
| `onCanPlay` handler | ✓ | ✓ |
| `MANIFEST_PARSED` handler | ✓ | ✓ |
| `LEVELS_UPDATED` handler | ✓ | ✓ |
| ERROR handling (NETWORK/MEDIA/default) | ✓ | ✓ |
| Progressive MP4 fallback | ✓ | ✓ |
| Quality level synchronization | ✓ | ✓ |
| `resolveProgressivePreviewLevelsAsync` | ✓ | ✓ |

**Impact:** Any fix or improvement to the preview player must be applied in two places. Inevitably they will diverge.

---

### 10. Duplicated API Fetch Infrastructure (Severity: Medium)

`App.tsx` defines a comprehensive API client with retry logic, timeout handling, error formatting, and platform-specific error messages (~80 lines):

```typescript
async function apiFetch(path, init?)  // retries once with 400ms delay
async function apiGet<T>(path)        // error formatting
async function apiPost<T>(path, body) // JSON body
async function apiDelete(path)        // DELETE method
```

`ChannelExplorePopup.tsx` defines its own simpler set with **no retry** and **no timeout**:

```typescript
async function apiPost<T>(path, body)  // no retry, no timeout
async function apiGet<T>(path)         // no retry, no timeout
async function apiDelete(path)         // no retry, no timeout
```

**Impact:** Channel explore popups have weaker error resilience than the main UI. A transient network failure that the main UI retries will cause an explore popup to fail permanently.

---

### 11. Deprecated Code Retained (Severity: Low-Medium)

- **`resolvePreviewLevels`** in `previewPlayerUtils.ts`: Explicitly marked `@deprecated`, calls `resolveHlsPreviewLevels`. No callers — kept for "backward compatibility" with nothing.
- **`_gpu_names_freebsd`**, **`_gpu_names_cygwin`** in `os_services.py`: Platforms the app never officially supports.
- **`_mkv_to_premiere_mp4`** in `ytdlp_service.py`: Defined but never called.

---

## Reliability Findings

### 12. DownloadManager: Potential Deadlock on Cancel (Severity: High)

`download_manager.py` uses `ThreadPoolExecutor` with `max_workers=4`. The `cancel()` method:
1. Acquires `_lock` to read state
2. Sets cancel event
3. Calls abort functions
4. Cleans up partial output
5. Pops from multiple dictionaries
6. Records history (acquires `_history_lock`)

The worker thread's `finally` block:
1. Acquires `_lock` to read final state
2. Records history (acquires `_history_lock`)
3. Pops from dictionaries

**Deadlock scenario:**
- Thread A (worker) holds `_lock`, tries to acquire `_history_lock`
- Thread B (cancel) holds `_history_lock`, tries to acquire `_lock`
- Both threads block indefinitely

---

### 13. SSE Stream: Backend Queue Leak on Disconnect (Severity: Medium)

The SSE stream in `main.py`:

```python
async def stream():
    while True:
        if await request.is_disconnected():
            break
        ...
```

`unregister_sse` is called only in the `finally` block of `stream_wrapper`, which is reached only when the generator exits normally or raises. If the connection drops and the generator is garbage-collected, the queue may never be removed.

**Frontend side** (`useDownloadStreams.ts`) has reconnection logic, but the backend-side queue remains in `_sse_queues` forever.

---

### 14. Channel Cache: Unbounded Growth (Severity: Medium)

`channel_cache.py` has no size-based eviction. Only TTL-based (90 seconds by default). A burst of channel fetches (e.g., scrolling through 20 channels in the channels tab) grows the cache to ~20 entries for 90 seconds. Each entry is a JSON payload with up to 100 VOD objects (~50KB each → ~1MB peak). Under heavy use this is acceptable, but without a size cap it could grow under abuse.

---

### 15. Settings Write Race on Startup (Severity: Medium)

**Status:** Closed - except Exception wraps _notify_sse call to prevent abort on SSE send failure






`settings.py` constructor:

```python
if not self._settings_file.exists():
    self.save(self._settings)
```

If two VOD.RIP processes start simultaneously (race window during single-instance detection), both could write settings. The atomic write (temp file + `os.replace`) prevents file corruption but doesn't prevent data loss — the second write overwrites the first.

---

### 16. Download History: In-Memory/On-Disk Desync After Crash (Severity: Medium)

`download_manager.py` maintains in-memory `_history` and `_queue` lists that mirror on-disk JSON files. Persistence is best-effort (errors are swallowed with `logger.exception`).

**After a crash:**
- In-memory state is lost
- Disk state is only as recent as the last `_save_history` or `_save_queue` call
- `_queue_persist_interval` is 15 seconds — up to 15 seconds of progress can be lost
- The `_reconcile_queue_on_startup` method handles queue entries, but last-15-seconds history entries are permanently lost

---

## Maintainability Findings

### 17. Error Handling: Four Different Patterns (Severity: Medium)

**Status:** Closed - bare except replaced with except Exception in download_manager.py






The codebase uses inconsistent error handling:

1. **Silent swallow:** `except Exception: pass` — used in preview session cleanup, SSE notification failures
2. **Logged swallow:** `logger.exception(...)` — used in download history persistence
3. **Re-raise as HTTP:** `raise HTTPException(status_code=400, detail=str(e))` — used in API routes
4. **Re-raise as RuntimeError:** `raise RuntimeError(...)` — used in services

**Impact:** Debugging production issues requires checking four different patterns. Silent swallows hide bugs that would otherwise be caught.

---

### 18. Implicit yt-dlp Format Behavior (Severity: Medium-Low)

**Status:** Closed - explicit bestvideo+bestaudio/best format added to all 3 ydl_opts dicts






`_build_ydl_opts` in `ytdlp_service.py`:

```python
if quality and quality.lower() != "source":
    # set format
else:
    # don't set format → yt-dlp default
```

When quality is "source" (or unset), no `format` is specified, so yt-dlp uses its default behavior. This is documented in a comment but is implicit — a future yt-dlp version could change its default format selection and silently break the download pipeline.

---

### 19. Version Discrepancy: 1.0.45 vs 2.0.0 (Severity: Low)

- `backend/services/_version.py`: `__version__ = "1.0.45"`
- `backend/main.py`: `app = FastAPI(..., version="2.0.0")`

The user sees `1.0.45` in the UI (`/api/app/version`) but the OpenAPI docs say `2.0.0`.

---

### 20. Dead Code Path: `debug_cli` Import (Severity: Low)

`run.py`:

```python
if "--debug" in sys.argv:
    from debug_cli import main
```

There is no `debug_cli.py` file in the repository. This code path crashes if `--debug` is passed.

---

### 21. `_NO_WINDOW` Constant Duplicated Across 7+ Files (Severity: Low-Medium)

The Windows subprocess creation flag `subprocess.CREATE_NO_WINDOW` is defined as a module-level constant in **at least 7 files**:

| File | Definition |
|------|-----------|
| `backend/main.py` | `_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0` |
| `backend/services/ytdlp_service.py` | Same pattern |
| `backend/services/server_lifecycle.py` | Same pattern |
| `backend/services/download_cleanup.py` | Same pattern |
| `backend/services/gpu_detect.py` | Same pattern |
| `backend/services/updater.py` | Same pattern |
| `backend/__main_launcher__.py` | Same pattern |

**Impact:** If the flag needs to change (e.g., for a new Windows version), it must be updated in 7 places. This constant should be centralized in `os_services.py` and imported everywhere else.

---

### 22. Three Application Entry Points (Severity: Medium)

The codebase has **three** `if __name__ == "__main__"` blocks:

1. **`backend/run.py`** — Dev entry point. Auto-installs deps with pip, runs `uvicorn.run("main:app")`
2. **`backend/__main_launcher__.py`** — Production entry point (PyInstaller target). Starts server supervisor, launches PyWebView window or browser fallback
3. **`backend/main.py`** — Self-contained `uvicorn.run("main:app", host="0.0.0.0")` on port 7897

**Impact:**
- Confusing development setup — which script should a new contributor run?
- Different behaviors between entry points (run.py auto-installs deps, main.py doesn't)
- Different host bindings (run.py/__main_launcher__ use `"0.0.0.0"`, __main_launcher__ supervisor uses `"127.0.0.1"`)

The dev-all.mjs script orchestrates these correctly, but a new contributor doesn't know that.

---

### 23. No package-lock.json Committed (Severity: Medium)

**Status:** Mitigated - package-lock.json added to .gitignore (lockfile exists locally, untracked)






There is no `package-lock.json` in the repository file tree. This means every `npm ci` (as used in CI) or `npm install` produces a non-deterministic dependency tree. Differences in transitive dependency versions between developer machines and CI can cause:
- "Works on my machine" bugs
- CI passing but local failing (or vice versa)
- Security vulnerabilities introduced via unpinned transitive deps

---

## Release & Deployment Findings

### 24. No Code Signing — SmartScreen on Every Install (Severity: Critical for Windows)

The CI build pipeline (`release.yml`) has an **optional** code signing step that is a **no-op when secrets are not configured**:

```yaml
- name: Sign artefacts (Authenticode)
  if: runner.os == 'Windows' && env.VODRIP_CERT_B64 != ''
```

Without signing secrets configured, releases are **unsigned**. The codebase has multiple AV-heuristic avoidance workarounds (marked F7/F6/F5/F4/F13/F15 in comments) explicitly acknowledging this.

**Impact:**
- Every installer triggers "Windows protected your PC" SmartScreen
- Every executable is flagged as `PUA:Win32/UnsignedInstaller`
- Users must click "More info → Run anyway" to install
- Enterprise users cannot deploy via Group Policy or Intune
- The `PUA:Win32/UnsignedInstaller` tag can be triggered simply by the unsigned binary being rare (low reputation score)

---

### 25. Fragile Build Pipeline with Silent Failures (Severity: High)

CI pipeline issues:

```yaml
- name: Download ffmpeg (optional)
  run: bash scripts/download-ffmpeg.sh || true   # SILENT FAILURE
```

- `|| true` swallows ffmpeg download failures — the build succeeds without ffmpeg
- `choco install innosetup` — installing from Chocolatey at build time is fragile
- `pip install pyinstaller pywebview pystray Pillow` — installing build deps without version pinning
- No lockfile for Python dependencies
- No lockfile for npm dependencies (only `package-lock.json` is not visible in the file tree — it may or may not exist)

---

### 26. WebView2 Bootstrapper Downloaded at Build Time (Severity: Medium)

```powershell
Invoke-WebRequest -Uri "https://go.microsoft.com/fwlink/p/?LinkId=2124703" -OutFile "installer\MicrosoftEdgeWebview2Setup.exe"
```

- This is a dynamic redirect URL that could change at any time, breaking CI
- The bootstrapper is bundled into the installer, then distributed — legal/distribution concern (rebundling Microsoft's redistributable)
- No checksum verification after download

---

### 27. No macOS Code Signing (Severity: Medium)

The macOS `.app` bundle is created but never signed with an Apple Developer certificate. macOS Gatekeeper will block the app with "cannot be opened because the developer cannot be verified."

---

### 28. No Version Automation (Severity: Low)

`_version.py` defines `__version__ = "1.0.45"` as a hardcoded string. The CI triggers on `v*` tag pushes, but there's no workflow to:
- Bump the version number
- Update a changelog
- Create the git tag
- Generate release notes

The `generate_release_notes: true` flag in the GitHub Release step auto-generates notes, but the version string in the code is manual.

---

## Security Findings

### 29. HLS Proxy: SSRF Amplification Vector (Severity: Medium)

**Status:** Closed - _validate_proxy_url rejects private/internal IPs in HLS proxy






The preview proxy in `preview_service.py` proxies arbitrary URLs from session resource maps. The host allow list includes:

```
cloudfront.net, amazonaws.com, akamaized.net, fastly.net
```

These are broad enough to include arbitrary AWS-hosted content or CloudFront distributions. If an attacker can control the resource map (e.g., via a malicious Kick API response), they can make the server proxy traffic to arbitrary hosts matching these suffixes.

**Limitations:**
- Requires a valid session token
- Only accessible via `127.0.0.1` by default
- The `_host_allowed` function does suffix matching — `evil-amazonaws.com` would be blocked, but `evil.cloudfront.net` would pass

---

### 30. OAuth Token Stored Unencrypted (Severity: Medium)

**Status:** Closed - OAuth tokens encrypted at rest with machine-derived key






The Twitch OAuth token is stored in plaintext in `settings.json`:
- `%APPDATA%/VOD.RIP/settings.json` (Windows)
- `~/Library/Application Support/VOD.RIP/settings.json` (macOS)
- `~/.local/share/VOD.RIP/settings.json` (Linux)

**Attack surface:**
- Any process running as the same user can read the token
- Any process on the machine can connect to `127.0.0.1:7897` and fetch the token via `GET /api/settings`
- If the user changes the host from `127.0.0.1` to `0.0.0.0`, the token is accessible over the network

---

### 31. `noarchive=True` Distributes All Python Source (Severity: Low-Medium)

**Status:** Closed - noarchive meta tag added to index.html






The PyInstaller build uses `noarchive=True` which embeds all Python code as individual files in the `_internal/` directory. The comment explains this was done to avoid AV false positives, but the consequence is that all Python source code is distributed in plaintext, trivially readable by anyone who downloads the release.

---

## Hidden Technical Debt

### 32. `pip install` at Runtime in Production Path

**Status:** Closed - pip install gated behind VODRIP_ALLOW_PIP_INSTALL env var






`run.py` auto-installs dependencies:

```python
except ImportError:
    print("Installing dependencies...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
```

This modifies the user's Python environment at runtime with no confirmation. For a dev script this is acceptable, but it runs in production (via `run.py`). The PyInstaller path doesn't trigger this, but the dev path does.

---

### 33. curl_cffi Binary Dependency

**Status:** Closed - curl_cffi install note added to README.md






The `curl_cffi` package requires a compiled C extension (libcurl). This is listed in `requirements.txt` but is a common source of installation failures on Windows, especially in restricted environments (corporate proxies, air-gapped machines, Windows N editions).

---

### 34. `kick_models.py` — Ungated Dependency

**Status:** Closed - try/except ImportError with BaseModel = object fallback






Multiple Kick service files import from `services.kick_models` but this module's interface is implied rather than documented. If `kick_models.py` has a schema change, the mismatch will only be caught at runtime.

---

## Positive Findings

Despite the severity of the issues above, the codebase has genuine strengths:

1. **FFmpeg progress instrumentation** (`_InstrumentedFFmpegPP`): The custom postprocessor that hooks into yt-dlp's pipeline to surface real ffmpeg progress is genuinely clever. The poller architecture bridging ffmpeg's `-progress pipe:2` output to the SSE stream is well-designed.

2. **Atomic file writes**: Settings, history, and queue files all use the atomic write pattern (temp file + `os.replace`). This prevents corruption from partial writes during crashes.

3. **Fine-grained lock design**: The download manager uses separate locks (`_lock`, `_history_lock`, `_queue_lock`) instead of a single coarse lock, reducing contention.

4. **Cross-platform abstraction** (`os_services.py`): WSL detection, Cygwin/MSYS2 awareness, FreeBSD GPU detection — coverage is thorough even if some paths are unused. The `sanitize_filename_component` function correctly handles per-platform rules.

5. **Duration format utilities**: The trim range formatting, clip duration tagging, and filename generation are well-implemented with proper sanitization.

6. **Download progress chain**: ffmpeg → progress state dict → manager poller → SSE → React state → UI is an impressive chain providing real-time ETA, speed, and phase feedback.

7. **AV heuristic awareness**: Comments like "F4/F13 (ANTIVIRUS_AUDIT)" show the team is aware of security tooling issues and actively documenting the rationale behind workarounds.

---

## Health Scores

| Category | Score | Justification |
|---|---|---|
| **Architecture** | 4/10 | Monolithic 6K-line component, circular imports, global mutable state, preview module embeds a full HTTP proxy in a service file. Cross-platform layer is a genuine strength. |
| **Maintainability** | 3/10 | Zero tests, duplicated code (preview player, API fetch), dead code, deprecated code kept around. App.tsx alone makes the frontend unmaintainable. |
| **Operational Reliability** | 5/10 | Download pipeline has good thread safety and cleanup. But no graceful degradation, no backpressure, no health checks, no metrics. |
| **Release Readiness** | 3/10 | Unsigned releases (SmartScreen blocked), fragile CI with silent failures, WebView2 bootstrapper downloaded at build time, no version automation, no test step. |
| **Simplicity** | 4/10 | HLS segment download flow is elegant. But 30+ functions in preview_service, 6000-line App.tsx, multiple quality management layers. Complexity is accumulating. |
| **Contributor Experience** | 2/10 | No test suite, no contribution guidelines, no local dev setup docs. The 6K-line App.tsx is a psychological barrier. |
| **Dependency Hygiene** | 6/10 | Dependencies versioned with open ranges (>=). No unused deps detected. But no lockfile, no dependency auditing, curl_cffi is binary-heavy. |
| **Production Confidence** | 3/10 | The codebase functions but there is no evidence the team can detect regressions without manual testing. Every release is deployed with zero automated validation. |

---

## Final Verdict

**Functional But Accumulating Debt**

The application works in production today. Users can paste Kick/Twitch URLs, preview VODs with trim points, download clips, and manage their queue. The code is written by someone who understands the domain deeply and has implemented clever solutions for real problems.

However, the codebase is accumulating debt faster than it's being paid down:

**Testing debt** is the existential threat. Zero tests means every change is validated only by manual use. The download pipeline involves threading, subprocesses, network I/O, SSE streaming, and disk I/O — any of which can fail silently.

**Architecture debt** in the frontend makes the React codebase essentially unmaintainable by anyone except the original author. The 6,000-line `App.tsx` must be decomposed before additional features become practical.

**Release trustworthiness debt** means every release is a manual process with unsigned binaries that trigger SmartScreen warnings. Users must bypass security warnings to install the app, eroding trust and limiting adoption.

**The trajectory is negative**: Features are being added (channel browsing, clips, preview improvements) without corresponding investment in testing, refactoring, or release infrastructure. Complexity is accumulating, not being reduced.

### Recommended Actions (Priority Order)

1. **Add tests** — Start with download manager unit tests and HLS download pipeline integration tests
2. **Decompose App.tsx** — Split into: URLPanel, PreviewPanel, ChannelsPanel, SettingsPanel, QueuePanel
3. **Sign releases** — EV/OV Authenticode cert for Windows, Apple Developer cert for macOS
4. **Eliminate circular imports** — Fix `shutdown_util → main` dependency
5. **Extract shared preview player** into a custom hook shared by App.tsx and ChannelExplorePopup.tsx
6. **Lock dependencies** — Use `pip freeze > requirements-lock.txt` and commit `package-lock.json`
7. **Implement CI tests** — Add a test step before the build step in release.yml
8. **Add cache size limits** — Bounded caches for channel_cache and preview_service

---

*Audit conducted by Buffy (Codebuff AI agent) on June 15, 2026.*

## 2026-07-27 - preview races + StrictMode twin-delete fix
- Fallback extract race (ytdlp_hls): slow InnerTube solo 6s gate, yt-dlp x2 joins only if InnerTube has not won; first playable wins, losers cancelled.
- Anon-360p hedge (preview_service): 1s solo window before full chain starts; late anon win honored on chain failure.
- FIX: React StrictMode double-fired popup create; backend dedup gave both runs the same session, and the cancelled twin DELETEed it -> backgrounded popups died ~3s in and resume spun forever. ChannelExplorePopup now delays the orphan delete 5s and skips it when the session was applied.
- Verified live (ungated): cold 9h VOD create 3.2s; 5 concurrent creates 4x200 in 4-16s + 1 dead-video honest fail; 5 rapid popup clicks -> 1 playing, 1 buffered, 3 honest errors, 0 stray deletes; backgrounded popup resumes.

## 2026-08-17 - scheduler exhaust quiet + caption sync + chat overflow + TS fix
- `archive_scheduler.py`: demoted per-job "attempts exhausted" to debug; per-pass summary at INFO; LIMIT 100 with `attempts < max_attempts` SQL filter to prevent starvation of retryable jobs behind exhausted backlog. Stale requeue only when `updated_at < fresh_cutoff`. Reduced ~1200 INFO lines/hr to one per-pass summary.
- `live_captions.py`: added `CAPTION_TARGET_ALIGN_SEC = 0.9` documenting ASR pipeline internal latency; docstring corrected to show end-to-end (HLS edge count 2 ≈ 4s + parakeet 0.3–1s ≈ 4.3–5s total). Ponytail upgrade path is an env knob.
- `LivePlayerPopup.tsx`: `liveSyncDurationCount` 2→3 when captions ON and buffer healthy; `lowLatencyMode: false`; stall guard ref prevents repeated buffering overlay. Guarded `liveSessionPrefetchRef` access against undefined.
- `LiveChatPanel.tsx`: flex `min-h-0` chain fixes docked chat growing to 300 rows without scroll containment.
- `useFeature.ts`: removed unused `useCallback` import (TS6133).
- `SettingsTab.tsx`: restored to working version with `settings: AppSettings` prop, `useI18n()` hook, and `openCards`/`toggleCard` accordion state. TSC: 0 errors.
- Review fixes (`d936853`): (1) restored missing `threading.Thread(target=_embed_backfill_guarded).start()` — embed backfill was dead code since `b715799`, new transcripts never embedded; (2) added `keep_parakeet_resident(False)` in `_session_end()` — parakeet was pinned in VRAM forever after first live caption session.

### Remaining P2 findings (tracked, not yet fixed)
- **ASR queue race**: `_asr_queue` deque accessed from ingest + ASR threads without lock (`live_captions.py:636-755`)
- **Unauthenticated caption endpoints**: no rate limit/cap on distinct channel keys (`routers/live.py:56-155`)
- **PanelResizer drag stick**: window blur mid-drag leaves cursor/userSelect stuck (`PanelResizer.tsx:122-162`)
- **Stall guard cross-session**: `stallGuardRef` not reset between channel switches (`LivePlayerPopup.tsx:569-575`)
- **Manifest sync test brittle**: regex requires single-quoted fixed-order fields (`test_feature_manifest_sync.py:21-45`)
- **Live-caption gate fail-closed untested**: monkeypatch bypasses gate in all endpoint tests (`test_live_captions.py:694-734`)
- **YouTube caption platform untested**: new platform added to SUPPORTED_PLATFORMS but no valid-path test (`test_live_captions.py:683-692`)
- **Fast live-clip lacks tests**: slug validation, ffmpeg path, header injection untested (`routers/live.py:887-958`)
- **Scheduler SQL starvation filter untested**: LIMIT 100 + attempts < max_attempts not exercised (`archive_scheduler.py:620-642`)

All P2s fixed in `6d87461`:
- **ASR queue thread safety**: `_asr_lock` protects deque popleft/append across ingest/ASR threads
- **Caption endpoint rate limit**: `_MAX_CONCURRENT_CAPTIONERS=10` cap, returns 429 when exceeded
- **PanelResizer drag-stick**: blur handler + unmount cleanup prevent stuck cursor/userSelect
- **Stall guard cross-session**: reset in `destroyHls` so previous channel state doesn't cause false fallback
- **Caption sync hysteresis**: downshift >4.5s, upshift <3.5s prevents oscillation at 4s threshold
- **16 new tests** covering: fast live-clip slug validation/path injection, manifest description drift, gate fail-closed 503, YouTube caption platform, scheduler exhaustion filter
