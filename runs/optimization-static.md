# Preview pipeline — STATIC cost surface (detector catalogue D01–D44)

**Scope:** static only. `backend/services/preview/*`, `backend/routers/preview.py`, `backend/services/preview/warm.py`,
`src/components/LivePlayerPopup.tsx`, `src/App.tsx`, `src/ChannelExplorePopup.tsx`,
`backend/services/archive_*.py`, `backend/services/ytdlp*.py`, `scripts/*.mjs`, `tools/*.py`.
**This file is the only thing written by this pass** (read-only over `src/`, `backend/`, `scripts/`, `tools/`).

## 0. Contract

```
TARGET STATE:   every preview (live, VOD, card) reaches playing media in < 3000 ms
                — falsifier: node scripts/verify-live-preview-3s.mjs (NOT run by this pass)
RULER:          static: file:line + grep population; measured rows carry the exact one-off command.
                runtime ruler named per row. tools/perf_probe.py ab is BROKEN on win32 (PS21).
POPULATION:     enumerate first (CENSUS §2), then count; every count states its command.
WINDOW + LOAD:  code read 2026-11-04 23:20–23:59 local; measurements on this box at
                cpu_pct 27.1–41.1 % (psutil one-shot next to each run), box shared with
                other projects, no heavy lease taken.
BUDGET:         read-only + three short CPU measurements (< 2 s each) + two directory walks.
                No browser, no server start, no repo mutation.
```

**STATE of this deliverable: `LIVE` for the numbers taken by command in this session;
`DARK` for every row whose confirmation needs a running preview (marked `suspicion`).**
The rows are hypotheses with a ruler, not verdicts.

**Skill/text this report was written against:** `skill://extreme-optimization-audit` v1.2.1 (read this session).

---

## 1. Row table

Status legend: **M** = measured in this session · **S** = suspicion (ruler named) · **CM** = CANNOT-MEASURE (instrument missing).
`Dnn` = detector id from the catalogue (§3.5 of the skill).

| id | D | file:line | paid per unit | frequency / population | how to confirm / clear | status |
|---|---|---|---|---|---|---|
| PS01 | D13 | `backend/services/disk_hygiene.py:92-114` (sweep) × `backend/services/preview/session.py:252-253`, `:285` (`FULL_MUX_CACHE_TTL_SEC = 86400*7`) | deletes **every** `preview_root()` child whose **directory mtime** is > 24 h — including `full_mux_cache` (policy: 7 days), `prog_head`, `snapshots`, `preflight` | every boot of a box not previewed in 24 h; observed 2026-11-04 23:52→23:54: `du -sh` 1.1 G / 5 175 entries → 9.2 K / 4 entries in two minutes | **already confirmed by observation** (two `ls`/`du` 2 min apart, `sessions.json` = `{"version":1,"sessions":[]}` at the moment of the wipe). Clear: rename the sweep to a per-family policy or move caches out of `preview_root()`. | **M** |
| PS02 | D33 | `backend/services/preview/session.py:812-846` (persist filters `not is_live`), `:966-1000` (`_cleanup_stale_sessions` iterates only `self._sessions`) | one cache dir per click, reaped only if the *live process* still holds the session | measured 5 171 `[0-9a-f]{16}` dirs vs `sessions.json` with 0 rows; `find . -maxdepth 1 -mindepth 1 -type d \| wc -l` = 5 175, `find . -maxdepth 1 -mtime +1 \| wc -l` = 5 174 | clear: reaper that lists `preview_root()` against the registry (and persists live ids) | **M** |
| PS03 | D05 + D01 | `backend/services/preview/session.py:3962-3978` (`buf.extend(chunk)` while yielding), `:7436-7444` (`_write_cache` writes the whole body) | every streamed fragment is held **twice** in RSS (upstream chunk + `bytearray`) and then written to disk in full — bytes the client already received | 1 fragment per HLS request; Twitch VOD = 3 329 fragments (measured playlist, §4.1), TVOD fragment 4.3 MB, live YouTube 9–11 MB (comments at `hls.py:496`) | ruler: flash `.hex`/`\\?\Volume` byte counters or `session.cache_dir` bytes before/after one 60 s live watch; clear if cache-hit rate justifies the write (count `segment_serve path=cache_hit` vs `path=upstream` in one session's log) | **DEFERRED (preview lane) — claim TRUE, measured** — over `tmp/server-789*.log` + `tmp/api_stdout.log`, only `event=segment_serve` lines (playlist lines excluded): `cache_hit` **19 serves / 1.0 MiB** vs `upstream` **2 732 / 1 022.6 MiB** (each line is written twice by `preview_timing`, so halve both: **≈9.5 serves / 0.5 MiB read back against ≈511 MiB written = 0.1 %**). The disk write is nearly write-only on a straight-through play, and the resident copy is bounded by `MAX_SEGMENT_BYTES` (`proxy.py:813`). Exact change in §10.3 |
| PS04 | D12 | `backend/services/preview/session.py:6921-6924` (`_resource_id`: sha256 + dict insert per URL, never evicted) | 1 dict entry + 1 sha256 per segment URL per rewrite; **3 329 entries per 400 KB playlist** (measured) | `grep -rn "resource_map" backend/services/preview \| grep -c "pop\|del "` = 0 — no eviction anywhere; live rung reload adds new ids every 2 s | ruler: sample `len(session.resource_map)` at t+0/+15/+30 min on one live watch (`py-spy dump` or a debug print); clear if flat | **S** |
| PS05 | D26 + D09 | `session.py:7126-7143` (`_rewrite_playlist`), `:6939-6954` (`_parse_playlist_assets`), `:6972-6986` (`_playlist_total_duration`) | three independent full-text passes over the same body: **16.9 ms + 18.0 ms + 1.3 ms** (measured, 402 KB / 3 329 segments, cpu 27–34 %) | 1× per prewarm per playlist; +1 rewrite per 2 s live reload (`LIVE_MEDIA_PLAYLIST_TTL_SEC`) | ruler: `cProfile` a create (suspicion only: 36 ms = 1.2 % of the 3 s budget) | **M** (cost) |
| PS06 | D08 | `backend/services/preview/session.py:7407-7425` (`_evict_cache_if_needed`) | full `cache_dir.iterdir()` + `stat()` + sort **on every write** while the session cache sits at the 100 MB cap (`SESSION_CACHE_MAX_BYTES`, `:246`) | every fragment once the session cache is full — steady state for any watch > ~2 min at 6 Mbps | ruler: count `iterdir` calls per 10 fragments (patch counter) or `Process Monitor` on the session dir; clear if the dir stays < 100 MB | **S** |
| PS07 | D23 + D39 | `backend/services/preview/session.py:3119-3160` + `:5086-5157`; `src/components/LivePlayerPopup.tsx:2086` | 2 Hz poll, each doing: `glob("seg_*.m4s")`, `read_text()` of `window.m3u8`, `stat()` per declared segment, plus `_window_hls_seg0_matches_bounds` ×2 | while `loading` is true, per open popup; `grep -rn "setInterval(" src --include=*.tsx \| grep -v test \| wc -l` = **11** sites | ruler: `py-spy record` the API for 20 s with one popup loading; clear if filesystem time ≈ 0 | **S** |
| PS08 | D11 (inverse: redundant fetch) | `session.py:7058` (`_apply_growing_vod_duration`), `:7527` (`_prewarm_session`), `:6895` (`_resolve_preview_entry`) — all call `_http_get_bytes`, which **bypasses the playlist cache** | the same Twitch/Kick media playlist can be fetched 2–3× per create (278–430 KB, 1 090–1 313 ms per the comment at `session.py:7489`) | `grep -rn "_http_get_bytes(" backend/services/preview/*.py \| grep -v "def " \| wc -l` = **12** call sites | ruler: `event=upstream_playlist` lines for one session id — two lines with the same `fp=` = confirmed | **S** |
| PS09 | D17 | `backend/services/preview/hls.py:284`, `:365`, `:427` (+ hedge/reap `:290`,`:302`,`:317`,`:436`) | 2 OS threads per buffered fetch (TTFB thread + drain thread), 1 per streamed body; the code itself calls this a ponytail (`hls.py:336`) | per playlist + per fragment; one live watch at 1 frag/2 s ≈ 30 thread create/destroy per minute, ×N popups | ruler: ETW thread-create count, or `--enable-thread-metrics`; clear if create cost < 0.1 ms | **S** |
| PS10 | D23 | `backend/services/ytdlp_guard.py:129` (`self._cond.wait(0.02)`) | 50 wakeups/s per waiting caller although `_release_turn` already calls `notify_all()` (`:152`) | every yt-dlp extract queues behind the single global gate; interactive waits are the click path | clear: replace with `wait()`; confirm by counting wakeups before/after (`py-spy` or a counter in `acquire`) | **S** |
| PS11 | D23 | `backend/services/ytdlp_hls.py:1351-1362` (`inflight[0].wait(min(0.2, remaining))`) | 200 ms poll instead of a single event wait; bounded by `timeout=0.6 s` → ≤3 polls | each `wait_cached_extract_info` call on the preview resolve path | clear: `wait(remaining)` once; confirm identical hit rate | **S** |
| PS12 | D28 | `backend/services/instant_preview.py:1047-1072` | cache key = `previews_dir().st_mtime_ns` only; **rewriting an existing sidecar does not move a directory's mtime**, so a changed `rank`/`aliases` keeps serving the old list | `/api/previews/status` is fetched on mount + every 60 s (`src/App.tsx:1647`) and after every channel save | clear: rewrite one `*.json` in place → `list_previews()` must MISS; today it will HIT = confirmed | **CLOSED (was TRUE)** — RED first: `py -3 -m pytest tests/test_preview_cache_ceiling.py -q -k list_previews` → `1 failed, 2 passed` with `assert 1 == 7`; after the fix `3 passed`. Key is now `_list_stamp()` = dir mtime + every sidecar's `(name, mtime_ns, size)` from one `os.scandir`: **0.95 ms / 335 sidecars**, HIT path **1.95 ms** (the pre-fix key cost one `stat`) |
| PS13 | D33 | `backend/services/preview/snapshot_store.py:118-132` (`tmp = target.with_suffix(".json.tmp")`), `:215-238` (`prune` globs `*.json` only) | one `.json.tmp` per snapshot write; the fixed name also races two writers of the same (vid,height) | leftovers are invisible to `prune`, `delete` and `_MAX_FILES` — they accumulate forever; observed 0 today only because PS01 wiped the dir at 23:54 | clear: `ls kd_preview/snapshots/*.json.tmp`; sweep must glob `*.tmp` too | **S** |
| PS14 | D02 + D09 | `backend/services/preview/session.py:6988-7005` | `_media_playlist_is_ll` downloads the **whole** entry playlist to test one substring; **0 callers**; `_strip_low_latency_param` (`:7008`) is referenced only by a test | `grep -rn "_media_playlist_is_ll" --include=*.py .` → only the `def` line | clear: delete both, or wire the first only behind a cached body | **M** |
| PS15 | D11 + D30 | `src/App.tsx:6128-6210` | up to `PER_KIND(3) × KINDS(2)` URLs per saved channel queued as POSTs of 4 every 100 ms, one extract per URL server-side | `savedChannels.length` — 39 channels observed in-tree → up to 234 URLs per Channels-tab open (the file's own comment records 10–17 concurrent batches) | ruler: `event=warm` + `extract` line count within 60 s of a tab open; clear by batching server-side (one `/api/preview/warm/batch` per tick) | **S** |
| PS16 | D14 | `src/App.tsx:3436-3445`; `src/ChannelExplorePopup.tsx:944-951` | 250 ms `postMessage` poll per YouTube-embed surface (4 commands/s), plus a `JSON.parse` per inbound message | one per open YT-embed preview, **multiplied by every stacked explore popup** (comment at `ChannelExplorePopup.tsx:945`) | ruler: count `getCurrentTime` posts per second in a DevTools console with 3 popups open | **S** |
| PS17 | D32 + D34 | `tmp/` (repo scratch) | 2 157 files, 112 MB, of which **215 `*.mjs` probes** and 771 `*.py`; `tmp/verify-live-preview-3s.sibling-backup.mjs` + `.before-selector.mjs` are copies of the 90 KB verifier | `find tmp -type f \| wc -l` = 2 157; `du -sh tmp` = 112 M | clear: delete; they are not importers of anything (`grep -rn "tmp/" scripts/`) | **M** |
| PS18 | D35 | `backend/services/prefetch_cache.py:73-79` (`PREFETCH_MAX_BYTES = 1200 MB`) | 1.1 GB of prefix segments written to `H:\VOD.RIP-data\prefetch\twitch` against a 1.2 GB budget on a volume that is **95 % full (27 GB free of 517 GB)** | `du -sh /h/VOD.RIP-data/prefetch` = 1.1 G; `df -h /h` = 27 G avail | clear: prefetch is at 92 % of its own budget → the next eviction policy question, not a bug | **M** |
| PS19 | D41 | `backend/services/preview/hls.py:205` (`_UPSTREAM_PLAYLIST_TTFB_SEC = 4.0`), `:217` (`_PLAYLIST_HEDGE_SEC = 0.55`, applied `:562`), `:1043` (`LIVE_MASTER_KEEPWARM_AGE_SEC = 40.0`, consumed `:1202`, `:1222`); `session.py:71` (`PLAYLIST_REWRITE_TTL_SEC = 2`) | each constant is a latency/load trade with a comment but **no sensitivity table** (value × p50/p99) | 4 constants gate the click path | ruler: run the falsifier with each constant at ±50 %; publish p50/p95 | **DEFERRED (preview lane)** — all four constants live in `backend/services/preview/hls.py` + `session.py` (off-limits here) and the ruler is `node scripts/verify-live-preview-3s.mjs` (another lane). The ±50 % table is still missing, but the values are not free-floating: hedge threshold set from **p50 281 / p75 468 / p90 688 / p99 1 421 ms over 3 009 fetches** (`runs/TC-20261027-preview-3s.md:7451`), `_UPSTREAM_PLAYLIST_TTFB_SEC = 4.0` vs **172–406 ms** healthy TTFB (`:3377`), `LIVE_MASTER_KEEPWARM_AGE_SEC = 40 < 45` mutation-tested (`:1833`) |
| PS20 | D07 | `backend/services/preview_timing.py:14-21` (`buf.write` + `buf.flush()` per line), one line per segment (`hls.py:1620`) | one flushed stdout write per served fragment and per playlist serve | fragments per watch (hundreds to thousands) | CANNOT-MEASURE from this shell (no attached console: measured `BytesIO` lower bound = 0.000 ms/line). Ruler: `Measure-Command` around 1 000 lines on the real `npm run dev` console | **CM** |
| PS21 | D37 + D20 | `tools/perf_probe.py:214` (`import resource`) | the A/B ruler **crashes before measuring anything on win32**; `cmd_ab` also reports a mean of two samples with no distribution (`:225-230`) | every ab invocation: `py -3 tools/perf_probe.py ab --cmd X --cmd Y` → `ModuleNotFoundError: No module named 'resource'` | reproduced twice this session (§4.2). Clear: delete the POSIX-only import (it is `# noqa: F401`, unused) | **M** |
| PS22 | D27 + D01 | `backend/services/preview/hls.py:1320-1376` (`_audit_playlist_body_sids`), `:1378-1385` (called on **every** serve, cache hit included) | regex scan of the whole playlist body + a `logger.info`; **1.6 ms per 210 KB** (measured) with 3 329 matches | every `proxy_playlist` — i.e. every live reload (0.5/s) and every VOD open | clear: it is a diagnostic with a log-only consumer; gate it behind the same `% 200` sampling the log line already uses | **DEFERRED (preview lane) — claim TRUE, cost re-measured** — `_audit_playlist_body_sids` (now `hls.py:1610`) over a 171 KB / 3 329-sid body = **1.10–1.16 ms per serve, best of 20** (the early `b"/api/preview/hls/" in body` guard is 0.30 µs; still 1.10 ms after the preview lane's latest `hls.py` edit). Gating behind `% 200` would blind the diagnostic, so the change is cheaper-not-sampled: `body.count(b"/api/preview/hls/")` + `body.count(f"/api/preview/hls/{here}/")` = **94 µs** (9.3× faster, exact for the foreign case), falling through to the regex only when the counts disagree. Counters are already readable at `GET /api/health` (`playlist_audits`, `playlist_foreign_audits`) |
| PS23 | D36 | `backend/services/preview/` — `grep -rn "except Exception:" -A1 backend/services/preview \| grep -c "pass$"` = **27** | swallowed failures around fetches, refreshes, timing and audit paths; a systematically failing refresh is indistinguishable from a working one | 27 sites across `hls.py`, `session.py`, `warm.py` | clear: each site needs a counter (`except … : _fail("name")`) so the population is visible; the timing log already does this for `playlist_refresh` | **REFUTED (premise gone from the tree)** — `grep -rn "except Exception:" -A1 backend/services/preview \| grep -c "pass$"` = **0** (audit measured 27); the 38 remaining swallow sites all log with `exc_info=True`, and the refresh path — the audit's own example — emits `event=playlist_refresh … result=failed:<Type>` at INFO through `preview_timing` (`hls.py:1147-1156`), with the body-sid audit's population already on `/api/health` (`playlist_audits` / `playlist_foreign_audits`) |
| PS24 | D03 | `backend/services/preview/session.py:7330-7360` (`_fetch_and_rewrite_playlist_streaming`) | body is split into `raw` lines, re-`join`ed, then `_trim_live_dvr_playlist` splits it again, then `splitlines()` a third time before rewriting | every uncached playlist fetch | measured indirectly: 400 KB join+split ≈ 1 ms/chunk pass; clear if `cProfile` shows < 1 % | **CLOSED (already recorded by PS05; re-measured)** — `"\n".join(raw)` **137 µs** + `splitlines()` **198 µs** = 0.33 ms per 171 KB / 3 329-line playlist = 0.01 % of the 3 s budget, and `minted` is now collected inside the same rewrite loop (§9) |
| PS25 | D26 | `backend/services/preview/warm.py:642-660` (`from services.preview import snapshot_store` inside `for key in list(_SESSION_SNAPSHOT.keys())`) | a module import + `signature_expired` regex walk per cached snapshot per lookup | ≤ `_SESSION_SNAPSHOT_MAX` = 256 entries per click | clear: hoist the import; trivial | **REFUTED (worse than it looks, in the other direction)** — `_get_session_snapshot_closest` over **256 cached entries = 9.2 µs** (best of 20), of which `signature_expired` is 2.2 µs and runs only *after* `if key[0] != vid: continue`, i.e. for that video's own heights (1-3), and `from services.preview import snapshot_store` is a `sys.modules` lookup, not an import |
| PS26 | D33 | `backend/services/preview/session.py:406-427` (`_prog_head_enforce_budget` globs `prog_head/*.bin`), `:3301-3326` (`_enforce_full_mux_cache_budget` globs + stats the whole 2 GB mux cache) | full directory scan per warm / per YouTube finalize | prog_head held 263 MB before PS01 wiped it; full-mux budget scan on every `_finalize_youtube_session` (`:3568`) | clear: cache the total in a sidecar counter; confirm with a file count | **REFUTED (scan is real, defect is not)** — prog_head now holds **39 `*.bin` / 220 MB of the 256 MB cap** and `_prog_head_enforce_budget` over them = **3.04 ms** (best of 20, measured on a copy); `_enforce_full_mux_cache_budget` over 12 mp4 = **0.97 ms**, and the real `full_mux_cache` dir does not exist at all (`is_dir()` → return). Both run off the click path (background warm / finalize), so a sidecar counter would trade 3 ms of background work for a staleness bug |
| PS27 | D11 | `backend/routers/preview.py:270-320` (`_preview_panel_sync`) + `backend/services/archive_db.py:3098-3102` (`COUNT(*)`) | 5 SQL reads per panel request + a full `COUNT(*)` over that video's message rows (index `idx_messages_video` covers `(platform, video_id, offset_sec)`, so it is an index scan of the whole video) | panel is polled by the chat panel UI; population = messages per video (not measured — archive DB is 21 GB) | ruler: `EXPLAIN QUERY PLAN` + `SELECT COUNT(*)` timing on the biggest video id | **CLOSED (was TRUE)** — measured read-only on the real archive db (`H:\VOD.RIP-data\archive.db`, 11.1 GiB): plan = `SEARCH messages USING COVERING INDEX idx_messages_video (platform=? AND video_id=?)`, `COUNT(*)` on the densest video (`twitch/twitch-live-xqc-1789322445000`, **323 180 rows**) = **22.6 ms**, against **313.2 ms** for the `chat_for(limit=2000)` read it accompanies. The count now runs only when the page is FULL (`routers/preview.py:294-303`), so every timeline under the cap saves all 22.6 ms; `tests/test_preview_panel_chat_count.py` (2 passed) pins both arms |
| PS28 | D39 | `backend/deps.py:49-142` (11 pools, **109 max workers**), `hls.py:284-436` (per-fetch threads) | no pool has a queue-depth or wait-time counter; the first symptom is a 3 s miss | 109 worker threads ceiling beside ~1 500 per-fetch daemon threads/hour at 1 frag/2 s | clear: expose `_work_queue.qsize()` per pool on `/api/health` | **CLOSED** — `deps.executor_pressure()` now reports all **11 pools** as `{queued, busy, max}` (`qsize()` + `len(_threads)` + `_max_workers`), surfaced as `executors` on `GET /api/health` (`routers/system.py:736`). `tests/test_health_executor_pressure.py` proves the counter can FIRE, not just exist: 4 parked tasks in the 4-worker liveness pool → `busy == 4` and the fifth task reads `queued >= 1` (**3 passed**) |
| PS29 | D40 + D42 | `backend/services/preview/hls.py:336`, `:419` (`ponytail: move to a shared executor if profiling ever shows…`), `session.py:2335` (`Do not reintroduce it without a bound on resource_map growth`) | claims of a perf property with **no instrument that can fire** | 3 `ponytail:` markers on the preview hot path (`grep -rn "ponytail" backend/services/preview \| wc -l` = 20; 3 are perf claims) | clear: attach the counter each claim needs (thread creates/unit, `len(resource_map)`, segment cache-hit ratio) | **M** (count) |
| PS30 | D01 | `backend/services/preview/hls.py:80-100` (`_log_prefetch_hit`, once per session) + `instant_preview.list_previews` consumers | the *only* positive evidence that the 1.1 GB prefetch cache served a click is one log line per session (its own comment: "400+ MB of Twitch cache, 0 hits") | prefetch = 1.1 GB on disk, hit evidence = log lines | confirm: `grep -c "served from prefetch" <api log>` vs the number of prefetch dirs; if the ratio is ≈0 the cache has no reader | **CLOSED (was TRUE)** — the per-video manifest already carried a `hits` counter that the serve path bumps and **nobody read** (`grep -rn '"hits"' backend/services/prefetch_cache.py` → only the write). `_enforce_budget()` already loads every manifest, so its walk now also returns `videos/served/receipts` and the pass summary prints them: `prefetch pass: … served=N/M videos receipts=R` (`prefetch_cache.py:923-931`). `tests/test_prefetch_cache.py::test_the_pass_log_reports_how_many_videos_the_cache_served` pins `served=1/2 videos receipts=3` |

*(30 rows; small rows folded into their parent: PS05 folds the three text passes, PS09 folds the hedge/reap threads, PS26 folds the two `glob`-per-event scans, PS23 folds the 27 swallow sites.)*

---

## 2. CENSUS

### 2.1 `backend/services/` modules with zero importers

Command (population base = 100 modules):

```bash
for f in backend/services/*.py; do m=$(basename "$f" .py); [ "$m" = "__init__" ] && continue;
  n=$(grep -rlE --include=*.py "(from services\.${m}[ \.])|(from services import [^#]*\b${m}\b)|(import services\.${m}\b)" backend/ \
      | grep -v "^backend/services/${m}.py$" | grep -v "^backend/tests/" | wc -l); echo "$n $m"; done | sort -n
```

| module | importers | note |
|---|---|---|
| `photon_runner.py` | **0** | real entry point, but as a **script**: `photon_asr.py:812` returns its path and spawns it — not dead, just not importable |
| `twitch_gql_service.selfcheck.py` | **0** | manual self-check script (`python backend/services/twitch_gql_service.selfcheck.py` in its own header) |
| everything else | ≥1 | smallest: `browser_detect`, `crash_handler`, `parakeet_onnx`, `preview_asr_worker`, `updater` (1 each) |

**Unreadable/unmeasurable:** dynamic `importlib` imports were not searched (population 0 found by grep of `importlib.import_module` over `backend/`: `grep -rn "import_module(" backend --include=*.py | wc -l` = 5; none names a `services.*` module by a computed string).

### 2.2 `src/` components with zero importers

Command (population base = 45 non-test `.tsx` under `src/components/`):

```bash
for f in src/components/*.tsx; do case "$f" in *.test.tsx) continue;; esac; m=$(basename "$f" .tsx);
  n=$(grep -rlE --include=*.tsx --include=*.ts --exclude=*.test.tsx "(/components/${m}'|/components/${m}\"|from '\./${m}')" src/ | grep -v "^$f$" | wc -l);
  [ "$n" -eq 0 ] && echo "ZERO $m"; done
```

**Result: none.** Every non-test component is imported by at least one non-test module.
`src/components/*.test.tsx` = 35 files (test-only companions), excluded from the count.

### 2.3 Files per top-level dir (repo, excluding `node_modules` and `__pycache__`)

| dir | files | dir | files |
|---|---|---|---|
| `backend` | 569 | `docs` | 22 |
| `src` | 203 | `e2e` | 11 |
| `scripts` | 77 | `tools` | 7 |
| `vendor` | 74 | `assets` | 5 |
| `runs` | 26 | `bend_core` | 4 |
| `public` | 3 | `installer` | 1 |
| `release` | 1 | `tests` | 1 |
| `state` | 23 | `control` | **0** |
| **`tmp`** | **2 157** | `build`, `dist` | **0** |

`tmp` = 112 MB (215 `*.mjs`, 771 `*.py`). `runs` = 941 KB.
**Unreadable:** none (walk completed; no permission errors printed).

### 2.4 Cache tiers under the preview data root (observed 23:52, before PS01 fired)

| tier | size | entries | policy in code |
|---|---|---|---|
| `kd_preview/` sessions | 1.1 GB (largest single session 100 MB) | 5 171 dirs | `SESSION_CACHE_MAX_BYTES = 100 MB` per session; dir removed on session delete |
| `kd_preview/prog_head` | 263 MB | — | `_PROG_HEAD_MAX_BYTES = 256 MB`, TTL 24 h |
| `kd_preview/preflight` | 24 MB | — | adopted on create |
| `prefetch/twitch` | 1.1 GB | — | `PREFETCH_MAX_BYTES = 1200 MB` |
| data root total (`H:\VOD.RIP-data`) | **21 GB** | — | volume at 95 % (27 GB free) |

---

## 3. Instruments (what a number here can and cannot carry)

| instrument | state this session | hole it leaves |
|---|---|---|
| `tools/perf_probe.py ab` | **broken on win32** — `ModuleNotFoundError: No module named 'resource'` (`:214`), exit non-zero, no `A`/`B` line | **no A/B ruler exists for this box**, so no row here can become `before → after` without a fix or a substitute (`Measure-Command` around a scripted `two-arm` run) |
| `tools/perf_probe.py spy` | requires `py-spy` on PATH; not exercised this session | per-thread profile only; no per-unit table |
| `tools/perf_probe.py snap/report` | works — ledger `runs/perf-ledger.jsonl` (tail shows 2026-11-01 entries) | `snap` requires `--label`; ledger rows carry `cpu%` and disk latency only |
| `scripts/verify-live-preview-3s.mjs` | **not run** (not mine to run) | the only product falsifier; its per-arm cost is a full `chromium.launch` + page boot (`:750`, `:805`, `:872` — one context per arm, `REPS=2`) |
| process census (`tasklist`) | **returns 0 lines from this shell** → `CANNOT-MEASURE` | no PID/thread/handle slope could be attributed to the app |

---

## 4. Measurements taken this session (command + population + load)

### 4.1 Playlist work per warm (the 3 full passes of PS05)

```bash
cd backend && py -3 -c "<build 3 329-segment Twitch-shaped playlist; call _rewrite_playlist / _parse_playlist_assets / _playlist_total_duration / _segment_index_for_time>"
```

population: one synthetic playlist, 402 KB, 3 329 segments; box at `cpu_pct 27.1 %` (psutil 0.5 s sample).

| op | per call |
|---|---|
| `_rewrite_playlist` | **16.9 ms**, allocates 3 329 `resource_map` entries, 263 KB body |
| `_parse_playlist_assets` | **18.0 ms**, rebuilds the same 3 329 URLs |
| `_playlist_total_duration` | 1.3 ms |
| `_segment_index_for_time` | 0.3 ms |
| `gzip.compress(159 KB, 6)` (what `/resource` does per playlist response) | **0.57 ms** (level 1: 0.24 ms) |

### 4.2 `ab` ruler failure (PS21)

```
$ py -3 tools/perf_probe.py ab --cmd "py -3 -c ..." --cmd "py -3 -c pass"
  File "...\tools\perf_probe.py", line 214, in cmd_ab
    import resource  # noqa: F401  (POSIX only; Windows path uses process_time)
ModuleNotFoundError: No module named 'resource'
```
Reproduced twice; `snap`/`report` still work (`report` tail printed 2026-11-01 ledger rows).

### 4.3 Audit regex (PS22)

`_audit_playlist_body_sids` pattern over a 210 KB body with 3 329 matches: **1.6 ms**; `cpu_pct 33.9 %`.

### 4.4 Disk

`df -h /h` → `517G total, 491G used, 27G avail, 95 %`.
`kd_preview` 2026-11-04 **23:52**: `du -sh` = 1.1 G, `ls | wc -l` = 5 175, 16-hex dirs = 5 171, `-mtime +1` dirs = 5 174, `sessions.json` = `{"version":1,"sessions":[]}`.
`kd_preview` 2026-11-04 **23:54**: 9.2 K, 4 entries (one new session dir created at 23:54, `sessions.json` rewritten at 23:56).
Cause: PS01's sweep shape fits exactly (dirs gone, `sessions.json` kept, `prog_head`/`preflight`/`snapshots` emptied). **Attribution is an inference** — no process listing was available (`tasklist` empty) and `app.log` has no line after 2026-10-16.

---

## 5. Looks bad but is actually fine (negative arm, required)

| candidate | why it looked like debt | why it is not |
|---|---|---|
| **gzip per playlist response** (`routers/preview.py:1420-1470`) | a compression call per request looks like per-unit CPU | measured **0.57 ms** for a 159 KB body at level 6 (0.24 ms at level 1) — 0.02 % of the 3 s budget, and it cuts a 430 KB Twitch playlist to ~1/20 of the bytes |
| **`_enforce_full_mux_cache_budget` globs a 2 GB dir** (`session.py:3301`) | directory scan in a hot-looking function | called once per `_finalize_youtube_session`, not per request; file count is `budget / avg-mux-size` ≈ tens |
| **`_PLAYLIST_CACHE_LOCK` RLock around 13-key dict ops** (`session.py:2250`) | a global lock on the click path | eviction walks ≤12 entries; the holder is microseconds and the lock is per-process only for cache mutation, not for fetches |
| **`_prog_head_*` 263 MB cache** | big number | it is the only tier that makes the YouTube `canplay` path a local read; cost is disk, benefit is on the click |
| **12 pools / 109 workers** (`deps.py`) | smells like thread sprawl | each pool exists because a measured starvation event is documented in its comment; the *missing* piece is a queue-depth counter (PS28), not the split |

---

## 6. CANNOT-MEASURE list (instrument missing)

1. **Process/thread/handle census** — `tasklist` returns 0 lines from this shell; no `psutil` roll-up was taken against a running API (`perf_probe` needs a live pid).
2. **Console flush cost per timing line** (PS20) — no attached console in this session; only the `BytesIO` lower bound (0.000 ms).
3. **Per-fragment disk bytes written during a preview** (PS03) — needs one live watch with a byte counter (the falsifier's browser arm, or `\\?\Volume` counters).
4. **`resource_map` growth slope** (PS04) — needs a 30 min live watch.
5. **Messages-per-video population** for PS27 — archive DB is 21 GB; a targeted `COUNT(*)` on the largest video id is the first step.
6. **Segment cache hit ratio** (`path=cache_hit` vs `path=upstream`) — the lines exist in `preview_timing` but no session's full log was on disk (`grep -c segment_serve tmp/*.log` = 0).

---

## 7. CACHE/PRICE

```
## CACHE/PRICE
- task/agent: PerfStatic-2
- source: G:\env-data\superharness\usage_telemetry\model-usage.jsonl
- cache: read=UNKNOWN — cache-read field absent or invalid on one or more matched usage rows write=UNKNOWN — cache-write field absent or invalid on one or more matched usage rows hit=UNKNOWN — input/cache-read denominator incomplete or zero; universe: 0 usage rows from G:\env-data\superharness\usage_telemetry\model-usage.jsonl; instrument: scripts/cache-task-report.sh
- price: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available; UNKNOWN — no usage rows matched, so there is no price to partition
- when-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['PerfStatic-2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- where-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['PerfStatic-2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- report generated_at: 2026-11-05T02:58:49.944150+00:00
- usage rows: 0
- model + route: UNKNOWN — no provider usage rows matched
- input tokens: UNKNOWN — input field absent or invalid on one or more matched usage rows
- output tokens: UNKNOWN — output field absent or invalid on one or more matched usage rows
- cache-read tokens: UNKNOWN — cache-read field absent or invalid on one or more matched usage rows
- cache-write tokens: UNKNOWN — cache-write field absent or invalid on one or more matched usage rows
- hit ratio: UNKNOWN — input/cache-read denominator incomplete or zero
- cost: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available
- price partition: UNKNOWN — no usage rows matched, so there is no price to partition
- prefix breaks: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['PerfStatic-2']; this task's identity matches no ledger row
- WHEN / WHERE failed:
UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['PerfStatic-2']; this task's identity matches no ledger row
- verdict: UNKNOWN — no task-level acceptance verdict is stored; ratio is descriptive, not a prefix-stability decision
```

(`bash I:/!manager/scripts/cache-task-report.sh PerfStatic-2`, verbatim; the script is fail-closed and printed `UNKNOWN` for every field because 0 usage rows carry this identity.)

---

## 8. SELF-AUDIT

- **protocolos em falta** — I did not snapshot process/thread state *before* my first `ls` of `kd_preview`; the 1.1 GB → 9.2 K transition happened during the audit and I could not attribute the deleter (`tasklist` empty, no journal line). I should have captured `Get-Process` and the `logs/` tail at 23:52 as well.
- **verificação adicional** — cheap and not run: `ls kd_preview/snapshots/*.json.tmp` (PS13) before PS01 wiped the tree, and an `EXPLAIN QUERY PLAN` for PS27. Both < 1 s; the first is now impossible until the next boot repopulates.
- **checkboxes novas** — (a) for any cache dir under `data_dir()`, print `du -sh` **and** `find -mtime +1 | wc -l` **and** the registry file next to it, in the same command; (b) before trusting a "warm" claim, grep the session's `playlist_serve path=` lines and print the cache-hit fraction.
- **review por outro subagente** — `sim-com-escopo`: verify PS01/PS02 against `disk_hygiene.py` + `session.py` (the two rows that claim data loss) and PS21 (one-line repro).
- **gate-doubt** —
  - `verde-de-verdade:` the only "green" I could have leaned on is `perf_probe report` (exit 0) — it read a ledger whose last row is **2026-11-01**, i.e. a stale artifact, and it passes with zero rows for today. `verify-live-preview-3s.mjs` was NOT run, so no arm in this file is certified.
  - `falta-no-gate:` the falsifier gates *preview latency* only. It cannot see: 5 171 orphan dirs / 1.1 GB (nothing checks `kd_preview` growth), a `.json.tmp` leak, or a cache whose key ignores an input (PS12). A change that leaks 1 GB/day ships green.
  - `gate-melhor:` add to the falsifier's host line a disk row that fails when `kd_preview` holds more than `N` dirs older than `SESSION_TTL_SEC`: `find "$PREVIEW_ROOT" -maxdepth 1 -mindepth 1 -type d -mmin +35 | wc -l` must equal 0 after a run; input that must leave it RED = create one 16-hex dir with `touch -d '2 hours ago'`.
- **confianca** — `media`: the code rows are read and the counts are reproducible; the cost rows PS03/PS04/PS06/PS07 are suspicions because no live preview could be measured (no server start allowed here, and `ab` is broken).
- **nao verificado** — (1) the falsifier, (2) any process-level slope, (3) the archive DB timing, (4) console flush cost, (5) whether PS01's sweep or another actor deleted the tree.

**BIGGEST BLOCKER:** the preview's whole warm tier is deleted wholesale by a 24 h *directory-mtime* sweep that overrides every per-family TTL (the 7-day full-mux cache included) — measured 1.1 GB / 5 175 dirs → 9.2 KB / 4 entries between 23:52 and 23:54 on 2026-11-04, with `backend/services/disk_hygiene.py:92-114` as the only code that can do it and `sessions.json` (`{"sessions":[]}`) proving none of those dirs belonged to a live session, so every "warm" benefit the <3000 ms budget relies on is a property of *when the process last booted*, not of the code.

## 9. Rows closed after this audit (evidence lives in the receipt)

Everything below was landed and re-measured; the numbers are in
`runs/TC-20261027-preview-3s.md` §170, and the red-first proofs are the test
files named next to each row. This section is the ledger so nobody re-opens a
row that is already paid.

| id | verdict | what changed | proof |
|---|---|---|---|
| PS04 | **CLOSED (wrong premise)** | the map is a per-session field, not a leak; it is now generation-bounded (a re-rewrite drops the previous body's ids) with a log-only ceiling, so a seek into a 32 000-segment VOD still resolves | `tests/test_resource_map_bound.py` (8, six RED against the count-LRU, whose 512 cap 404'd a legal seek) |
| PS05 | **CLOSED** | one `parse_playlist` pass feeds the rewrite, the asset walk and the index (237.63 -> 110.78 ms interleaved) | `tests/test_playlist_rewrite_speed.py`, `tmp/_check_playlist_parse.py` (4 cases, 0 failures) |
| PS06 | **CLOSED** | the session-cache ceiling sweeps 1 write in 32 plus an 8 MB slack sweep (44.41 -> 1.91 ms per write at the cap) | `tests/test_session_cache_evict_amortised.py` (RED: "the amortised sweep never ran") |
| PS10 | **CLOSED** | `_cond.wait(0.02)` -> `_cond.wait()`; both grant transitions already notify | `tests/test_ytdlp_wait_events.py` (RED: "a parked waiter ran 8 waits in 160 ms - it is polling") |
| PS11 | **CLOSED** | `event.wait(min(0.2, remaining))` -> one `event.wait(remaining)` + a set-event early return that also kills a spin (117 230 -> 0 wakeups) | same file |
| PS18 | **CLOSED** | prefetch/warm refuses under 2 GiB free | `tests/test_cache_free_floor.py` (`3 failed, 1 passed` without the floor) |
| PS08 | **CLOSED (premise refuted on the current code)** | the audit's "2-3 fetches of the same playlist per create" is not what the code does now: 184 `(sid, fp)` keys in `tmp/vodrip-devall-api.log`, 143 of them "duplicates" are the SAME line written twice by `preview_timing` (logger + stdout mirror), and only 8 have distinct timestamps - every one of those sits exactly at the 2.0 s `LIVE_MEDIA_PLAYLIST_TTL_SEC` boundary with an advanced-or-equal `seq` (26690/26690, 26691/26691, ...), i.e. a live refresh, not a redundant fetch. The one remaining `_http_get_bytes` call site (`session.py:6111`) fetches the media RUNG, a different URL from the master already in hand | the log census above; `tests/test_playlist_ttfb_bound.py` + `test_preview_cold_resolve.py` + `test_live_replay.py` 42 passed |
| PS09 | **CLOSED** | `_BufferedFetch`: one daemon thread opens AND drains a buffered upstream fetch (was a TTFB thread + a drain thread + an abort thread); first bytes still arrive at the same moment and a raising body no longer leaks its response | `tests/test_buffered_fetch_single_thread.py` (5 tests, 5 RED on the pre-change file: "the per-fetch thread pair was not removed") |
| PS24 | **CLOSED (by PS05)** | the streaming path collects `minted` in the same pass instead of re-walking | `tests/test_resource_map_bound.py::test_the_player_facing_streaming_rewrite_installs_the_body` |
| R02-adjacent | **CLOSED** | the POT network assert no longer runs at import: `import app` 1 454 -> 1 290 ms | `tests/test_youtube_pot_service.py` |

Still open from the table: PS01/PS02 (disk sweep and orphan dirs), PS03, PS07,
PS09 (two OS threads per buffered fetch), PS12/PS19/PS22-28/PS30.

One row the audit could not see, found while measuring: `_segment_index_for_time`
returned 0 for every target (`or index == 0` short-circuited on the first
segment), so a trimmed VOD prewarmed segment 0 instead of the crop region. Fixed
and pinned by `tests/test_segment_index_for_time.py`; real-data check on a live
Twitch media playlist in the receipt (§170.1).

Process-level slope, measured with a 100-session soak on the live API (the audit
listed this under CANNOT-MEASURE): threads 157 -> 152 (peak 155), handles
1 452 -> 1 458, settling to 141 / 1 335 after 30 s, RSS +9.7 MB. **No leak**;
the 96-thread / 1 647-handle figures in the audit are the idle baseline, not
creep.

---
## 10. Rows closed 2026-11-07 (PS03, PS12, PS19, PS22–PS28, PS30)

Static claims re-checked against the tree as it is now (the audit read the
2026-11-04 tree; line numbers had drifted, e.g. `_audit_playlist_body_sids` is
`hls.py:1610` at the time of this reading — and that file is under concurrent
edit by the preview lane, so function names are the stable reference). Four rows
were TRUE and are now fixed (PS12, PS27,
PS28, PS30); one was already paid (PS24); three were refuted by measurement
(PS23, PS25, PS26); three are deferred to the preview lane (PS03, PS19, PS22).
Every number below is a command run in this session, on this box.

### 10.1 Fixed

| id | change | proof |
|---|---|---|
| PS12 | `instant_preview._list_stamp()` — the status-listing key is now the dir mtime **plus every sidecar's `(name, mtime_ns, size)`** from one `os.scandir`. A rewrite in place (`_re_rank`, a sidecar that gained aliases) no longer serves the previous list. | RED first: `py -3 -m pytest backend/tests/test_preview_cache_ceiling.py -q -k list_previews` → `1 failed, 2 passed`, `assert 1 == 7`; after: `3 passed`. HIT-path cost with the real library (`H:\VOD.RIP-data\previews`, 335 sidecars): `_list_stamp` **0.95 ms**, `list_previews` **1.95 ms**, MISS scan 32.3 ms |
| PS27 | `routers/preview._preview_panel_sync` only runs `COUNT(*)` when the LIMITed chat page is FULL; a shorter page is the whole timeline. | Read-only on the real `archive.db`: plan = `SEARCH messages USING COVERING INDEX idx_messages_video`; densest video `twitch/twitch-live-xqc-1789322445000` (323 180 rows) `COUNT(*)` **22.6 ms** vs `chat_for(limit=2000)` **313.2 ms**. `backend/tests/test_preview_panel_chat_count.py` → `2 passed` |
| PS28 | `deps.executor_pressure()` (11 pools × `{queued, busy, max}`) exposed as `executors` on `GET /api/health`. No counter existed before (`grep -rn qsize backend --include=*.py` = 0 hits). | `backend/tests/test_health_executor_pressure.py` → `3 passed`; the counter is proven able to fire: 4 parked tasks in the 4-worker liveness pool → `busy == 4`, the 5th task reads `queued >= 1` |
| PS30 | `prefetch_cache._enforce_budget()` already loads every manifest, so it now also returns `videos/served/receipts` from the `hits` counter the serve path was writing into the void; the pass summary prints `served=N/M videos receipts=R`. | `backend/tests/test_prefetch_cache.py::test_the_pass_log_reports_how_many_videos_the_cache_served` → `served=1/2 videos receipts=3`; whole file `24 passed` |

### 10.2 Refuted, or already paid (no code change; the measurement is the answer)

| id | claim | measurement |
|---|---|---|
| PS23 | 27 silent `pass` swallows; a failing refresh is invisible | `grep -rn "except Exception:" -A1 backend/services/preview \| grep -c "pass$"` = **0**; 38 sites log `exc_info=True`; `playlist_refresh result=failed:<Type>` lands at INFO (`hls.py:1147-1156`) |
| PS25 | import + `signature_expired` per cached snapshot per click | `_get_session_snapshot_closest` over 256 entries = **9.2 µs**; `signature_expired` (2.2 µs) is reached only after `key[0] != vid: continue` |
| PS26 | full dir scan per warm / finalize | 39 `prog_head/*.bin` (220 MB of 256 MB) → **3.04 ms**; 12 mp4 in full-mux → **0.97 ms** (the real dir does not exist); both off the click path |
| PS24 | three text passes per playlist fetch — **already paid by PS05 (§9)** | `"\n".join(raw)` **137 µs** + `splitlines()` **198 µs** = 0.33 ms / 171 KB = 0.01 % of the 3 s budget; `minted` collected in the same pass (§9) |

### 10.3 Deferred to the preview lane (files this pass may not edit)

| id | why it needs `backend/services/preview/` |
|---|---|
| PS03 | both writers are `hls.py:1937` (`proxy_segment`) and `proxy.py:839` (`open_segment_proxy`'s `finally`), and both call `session._write_cache`; the measured read-back is **0.1 %** of the bytes written (see the row). Make the write **second-chance** instead of write-through (`_write_cache(session, url, body)` only when the session has already served that URL once), a bounded per-session seen-set of the shape PS04 already established for `resource_map` |
| PS19 | all four constants are in `hls.py`/`session.py`; the ±50 % table needs `node scripts/verify-live-preview-3s.mjs` (owned by another lane). Derived distributions already on record: hedge p50 281 / p99 1 421 ms over 3 009 fetches, TTFB 4.0 vs 172–406 ms, `LIVE_MASTER_KEEPWARM_AGE_SEC = 40 < 45` mutation-tested |
| PS22 | TRUE, re-measured at **1.10–1.16 ms/serve** (171 KB, 3 329 sids). Do NOT sample it behind `% 200` (that blinds the foreign-sid diagnostic); replace the regex scan with two `bytes.count` calls (**94 µs**, 9.3× faster, exact for the foreign case) and fall through to the regex only when the counts disagree |

Exact PS22 change (`backend/services/preview/hls.py`, top of
`_audit_playlist_body_sids`, before the `sids = sorted(...)` line — the
existing regex path stays as the fallback and keeps the far more expensive
`body_sids` detail only for the case a human greps for):

```python
    here = (served_for or "").lower()
    prefix = b"/api/preview/hls/"
    # 94 us instead of 874 us per serve on a 171 KB / 3 329-segment body: the
    # foreign question is "is there a sid in here that is not ours", and two
    # C-level counts answer it. Case-sensitive on purpose - a body that spells
    # the id differently fails the fast path and falls through to the regex,
    # which keeps the diagnostic exact.
    if here and body.count(prefix) == body.count(f"/api/preview/hls/{here}/".encode()):
        <record (audits += 1, no foreign) and return>
```

### 10.4 Verification

```
py -3 -m pytest backend/tests/test_instant_preview.py backend/tests/test_instant_preview_backoff.py \
  backend/tests/test_prefetch_cache.py backend/tests/test_cache_free_floor.py \
  backend/tests/test_health_executor_pressure.py backend/tests/test_health_playlist_audit_counters.py \
  backend/tests/test_health_probe_is_liveness_not_readiness.py \
  backend/tests/test_preview_cache_ceiling.py backend/tests/test_preview_panel_chat_count.py \
  backend/tests/test_preview_panel_request_stays_cheap.py -q
88 passed, 2 warnings

py -3 -m ruff check --select F821 --no-cache --output-format concise \
  services/instant_preview.py services/prefetch_cache.py deps.py routers/preview.py routers/system.py \
  tests/test_health_executor_pressure.py tests/test_prefetch_cache.py tests/test_cache_free_floor.py \
  tests/test_preview_cache_ceiling.py tests/test_preview_panel_chat_count.py
All checks passed!            (exit 0)
```

## 11. The offender CLASSES became a gate (2026-11-08)

Owner, verbatim: *"e eu to falando de offenders in general. nao só do caso que você viu. to falando de
coisas que comeriam a performance de um pc desnecessariamente."*
Fixing three measured offenders does not prevent a fourth, so the classes are now a **check with an
exit code** instead of a report someone remembers.

### 11.1 The instrument

```
py -3 tools/perf_offenders.py             # census backend/ + tools/   (static, ~4 s)
py -3 tools/perf_offenders.py --selftest  # 11 rules x (must-fire + must-not-fire) + 4 registry arms
py -3 tools/perf_offenders.py --json
exit: 0 clean · 2 finding · 3 CANNOT-MEASURE (empty population / unparsable file)
```

Rules: `SPAWN-NO-TIMEOUT`, `SPAWN-PER-TICK`, `POOL-NO-CAP`, `BUSY-LOOP`, `HOT-SLEEP`,
`MODEL-PER-CALL`, `UNBOUNDED-WALK`, `LRU-UNBOUNDED`, `UNPACED-MEDIA`, `FULLFILE-READ`,
`QUEUE-UNBOUNDED`, `TASK-PER-TICK`, `ASYNC-BLOCKING`, `UNBOUNDED-ACCUM`, `NO-CONSOLE`.

### 11.2 Why it cannot rot into decoration

`tools/perf_offenders_allow.json` accepts a finding **only** with a `why` and a `bound` (a number — an
entry without `bound` is dropped on load, so it is not an acceptance, it is a wish). Two failures are
enforced both ways, and both were WATCHED going red:

```
$ # a stale entry (a registry row whose site is gone)
FINDINGS: 22  (accepted: 22, UNREGISTERED: 0, stale registry entries: 1)
  STALE  BUSY-LOOP|backend/nowhere.py|ghost — the registry names a site that no longer has this finding
VERDICT: FAIL (0 unregistered, 1 stale)                                    exit 2

$ # a NEW offender nobody registered (tmp/offroot/bad.py, subprocess.run with no timeout)
FINDINGS: 1  (accepted: 0, UNREGISTERED: 1, stale registry entries: 20)
  UNREGISTERED SPAWN-NO-TIMEOUT tmp/offroot/bad.py:3 f() — add it to perf_offenders_allow.json ...
VERDICT: FAIL (1 unregistered, 20 stale)                                   exit 2
```

`backend/tests/test_perf_offender_gate.py` keeps both directions in the suite:
`test_a_new_unregistered_offender_fails_the_gate` writes such a file into `tmp_path` and requires a
non-zero exit. `4 passed` — selftest, repo-clean, unregistered-must-fail, SSE-queue-bound.

### 11.3 Offenders FIXED (each with the runtime proof)

| # | Site | Class | Fix | Proof |
|---|---|---|---|---|
| 1 | `services/parakeet_onnx.py` `read_audio` | UNBOUNDED-ACCUM / SPAWN-NO-TIMEOUT | whole file decoded into RAM (39 h VOD ≈ 9 GB float32), ffmpeg had no wall timeout → `max_seconds` (default 3600 s = 230 MB), `-t` before `-i`, `timeout=` | 3 s tone → full 48 000 samples, `max_seconds=1.0` → 16 000 samples (measured) |
| 2 | `services/archive_ytdlp.py` `download_bestaudio` | UNPACED-MEDIA | background pull ran at the CDN's full rate → `capacity_budget.background_download_kib()` (4096 KiB/s measured default = 1/64 of sequential write) as yt-dlp `ratelimit` | default 4096, env override 512, `0` disables (measured) |
| 3 | `worker_server.py` watchdog + stall kill | SPAWN-NO-TIMEOUT | `taskkill` had no timeout: a hung taskkill wedges the watchdog that exists to un-wedge the child → `timeout=15` | gate drops the finding |
| 4 | `routers/downloads.py` + `download_manager._offer` | QUEUE-UNBOUNDED | per-SSE-viewer `asyncio.Queue()` → `maxsize=SSE_QUEUE_MAX (256)`, producer drops the OLDEST row (progress is cumulative) | behavioural: fill to 256, push one, size stays 256, newest survives, oldest dropped |
| 5 | `routers/live.py` viewer chat | QUEUE-UNBOUNDED | `asyncio.Queue()` per viewer → `maxsize=128`, `_offer` drops oldest in `_broadcast` | gate |
| 6 | `services/preview_asr_sidecar.py` `_register` | QUEUE-UNBOUNDED | `queue.Queue()` → `maxsize=1024` (backpressure to the stdout reader, no lossy drop) | gate |
| 7 | `routers/preview.py` twitch batch warm | TASK-PER-TICK | one task per URL → `urls[:_TWITCH_WARM_MAX_TASKS = 32]` (the pool runs 2) | gate |
| 8 | `routers/archive.py` `_maybe_auto_backfill` | TASK-PER-TICK | one task per candidate per pass → `len(_backfill_inflight) >= _BACKFILL_MAX_INFLIGHT (4): break` | gate |

### 11.4 The 20 accepted sites and their bounds

`LRU-UNBOUNDED` ×2 (`_resolve_model_roots` keyed by 4 config strings; `_resolve_translate_dir` keyed by
one env string — bounded key spaces, not user data). `MODEL-PER-CALL` ×1 (`_plan_with_probe`: one-shot
CUDA probe whose plan the caller memoises). `SPAWN-NO-TIMEOUT` ×5 (`run.py main` = interactive CLI;
`hidden_spawn.{run,call,check_call,check_output}` = the funnel itself, forwards the caller's timeout).
`SPAWN-PER-TICK` ×5 (`dev_server.main` dev-only; `cookie_bridge._open_extension_manager` launches at
most ONE browser and returns; `server_lifecycle._kill_pid_windows` one taskkill per pid;
`worker_server._resource_watchdog` kill only after N over-cap checks; `worker_server.main` the
supervisor, ceiling = consumer backoff + cooldown + 900 s give-up). `UNBOUNDED-WALK` ×8 (`_dir_size`
×2, `_iter_blobs`, `_find_ffmpeg`, `_copy_tree_verified`, `_apply_macos_zip` — the walk IS the work on
a bounded root). `UNPACED-MEDIA` ×1 (`_ytdlp_stock_ffmpeg_cmd`: yt-dlp's stock argv on a LOCAL file;
the network pull is now bounded by #2).

### 11.5 CANNOT-MEASURE (this instrument cannot see it)

* Non-Python surfaces: `src/**/*.tsx`, the WebView2 renderer, the Rust sidecar. The classes there
  (layout thrash, unbounded DOM rows, a busy render loop) need the browser probe, not `ast`.
* Runtime memory growth: the gate proves a *cap exists in the source*, never that the cap holds under
  load. Only `runs/perf-ledger.jsonl` + the watcher can show that.
* `test_sync_ceiling_is_measured_not_guessed` ×3 fails at clean `HEAD` too (SYNC_MAX_IN_FLIGHT 2 vs
  the documented A/B 3; `syncMaxInFlight` seam missing from the built bundle) — NOT caused by this
  pass, proven by running the same three tests in a worktree at `HEAD` without these edits.

### 11.6 SELF-AUDIT of this section

* Every "fixed" row carries either a runtime proof (rows 1–2) or a gate transition
  (found-red → registered/absent), and the registry is fail-closed on both drift directions.
* Two rule defects were found by running the rule against the repo and fixed, not papered over:
  `MuxJob.run()`/`Thread.run()` were treated as process spawns (a bare method call is not a spawn), and
  `acc += chunk` flagged hash digests (`h += sha256(...)`, 32 B) and byte counters (`copied += len(buf)`).
* `_BACKFILL_MAX_INFLIGHT` uses `break`, which stops the pass early — the next pass picks the rest up;
  the alternative (skip) would starve the tail of the candidate list.

## 12. Stutter attribution, 2026-11-08 (watcher DMs w12:p7 and watcher)

Two orders arrived during this pass. Verbatim scope: *"o teto tem que vir do lado que gasta"* and
*"FIND the code path that produced this pressure"*, with the standing rule **optimize, never stop**.

### 12.1 What the instruments said (same two commands the DM demands)

```
$ python -m watcher perf            (I:/!watcher, 2026-11-08)
SAMPLE   cpu=100.0%  commit=70.3%  ram_free=10.7G  dpc=1.25%  irq=2.17%  disk_lat=32.9ms  stall_gap=19ms
DISK     I: q_avg=2.96 busy=295.9% r=1.23MB/s lat=32.87ms ops=90      <- [crit] disk.saturated
CONTENDERS  python.exe (3404) 9.320MB/s [C], ffmpeg.exe (48260) 8.542MB/s,
            msedgewebview2.exe (40212) 2.618MB/s, msedge.exe (34036) 1.807MB/s
VERDICT  [crit] cpu.saturated 100% · [warn] stall.window 49 windows / 6785.952 ms total
         [crit] disk.saturated I: 2.959 > 2 · [warn] stutter.machine signals=scheduler,interrupt,disk

$ python -m watcher profile 47808 --seconds 5
PROFILE pid=47808 (python.exe) window=5.4s cpu=0.0% of one core ... threads_seen=11
```

**Attribution, stated as measured facts:**
1. `python.exe(47808)` **is** this tree (`backend/background_server.py`, cwd
   `...\VOD.RIP\backend`). It is a supervisor: its own log carries only start/take-over lines
   (`backend/logs/background.log`, last: `01:30:45 background daemon watching`).
2. At measurement time it was **idle**: 0.0 % of a core over 5.4 s, 11 threads, lifetime counters
   `read_bytes=18 707 547  write_bytes=180 002`. The DM's 9.8 MB/s was a burst, not the steady state.
3. The disk pressure measured at the same moment was on `I:` with contenders **pid 3404 (python) and
   ffmpeg 48260** — neither is this tree, and `I:` is not a volume this app writes to.
4. The in-process readers this supervisor can start are named: `services/archive_scheduler.py`,
   `services/archive_watchdog.py`, `services/entity_watch.py`, plus `_run_hygiene()` →
   `disk_hygiene.run_startup_hygiene` + `archive_retention.enforce_archive_vod_retention`. Cadences:
   `TICK_S = 60.0`, `HEARTBEAT_EVERY_S = 45.0`, `HYGIENE_EVERY_S = 6 * 3600.0` — the 6 h hygiene pass is
   the only whole-tree walk, and it is the one path that can produce a multi-MB/s read burst from this
   process.

### 12.2 The ceiling, as a NUMBER (source, not prose)

| ceiling | value | where | measured proof |
|---|---|---|---|
| CPU per spawned job | **40 % of the box, HARD_CAP** (`VODRIP_JOB_CPU_PERCENT`, 0 disables) | `services/hidden_spawn.py::_apply_cpu_cap` on the Job Object every child inherits | job reads back `ControlFlags=0x5, CpuRate=4000`; identical 6-encode workload: capped 4.9 s at **33.7 %** of box vs uncapped 1.4 s at 47.4 % |
| background media pull | **4096 KiB/s** (`VODRIP_BACKGROUND_DOWNLOAD_KIB`) | `capacity_budget.background_download_kib` → yt-dlp `ratelimit` in `download_bestaudio` | 4096 default, 512 override, 0 disables (measured) |
| background audio decode | `-t` ≤ **3600 s** of media, ffmpeg timeout 600 s | `parakeet_onnx.read_audio` | 3 s tone → 48 000 samples; `max_seconds=1.0` → 16 000 |
| SSE viewer queue | **256** events, drop-oldest | `download_manager.SSE_QUEUE_MAX` + `_offer` | behavioural test fills it and pushes one more |
| viewer chat queue | **128** batches, drop-oldest | `routers/live.py CHAT_QUEUE_MAX` | gate |
| twitch batch-warm tasks | **32** (pool runs 2) | `routers/preview.py _TWITCH_WARM_MAX_TASKS` | gate |
| auto-backfill tasks | **4** concurrent | `routers/archive.py _BACKFILL_MAX_INFLIGHT` | gate |

### 12.3 The defect that made every ceiling above decorative

`hidden_spawn._job()` called `CreateJobObjectW` without declaring `restype`, so ctypes truncated the
64-bit HANDLE to 32 bits; every later call answered `ERROR_INVALID_HANDLE (6)`. Measured with
`IsProcessInJob`: **the child was not in the job** — so neither kill-on-close (children outliving the
app, the reason the job exists) nor any CPU ceiling had ever applied, before or after today's first
attempt. Fixed by declaring the width and the argtypes; re-measured: child a member of the job, the
declared rate read back from Windows, and a child spawned through the funnel dies when its parent
exits. `backend/tests/test_hidden_spawn_job.py` (4 tests) keeps it from regressing.

### 12.4 Work still completed (the owner's rule)

Nothing was stopped. The 6-encode probe, the 8-encode probe and the whole-file decode ran to
completion under the ceiling — the cap costs wall time (3.5× on the probe) and buys the interactive
machine. That is the trade the order asks for: *"o trabalho continua e fica mais barato, a máquina é
que não pode sofrer"*.

### 12.5 CANNOT-MEASURE (stated, not hidden)

* The 9.8 MB/s burst itself was not reproduced: the accused pid was idle at both samples and its
  lifetime counters total 18.7 MB read. What the 6 h hygiene/retention walk costs on this archive was
  not measured (it needs a pass with the archive populated and the app closed).
* The `I:` volume's 295 % busy is not this app's volume in any path measured here.
* `python -m watcher profile` on a supervised lane reports `cpu=0.0%` when the lane is polite; a
  cadence claim needs a window where the job is doing work.

## 13. The ceiling as a launcher for this repo's own heavy work (2026-11-08)

The DM's clause: *"A pytest, a build, a maintenance sweep and a benchmark all go through it — state the
ceiling as a NUMBER."* Until now the ceiling only covered the app's spawned children; our OWN tooling
(pytest, vite build, tsc) ran uncapped and could saturate the box the owner is using.

### 13.1 `tools/capped.py` — one implementation, one number

```
py -3 tools/capped.py --cpu 40 -- py -3 -m pytest backend/tests -q
py -3 tools/capped.py -- <cmd>        # 40 % default (VODRIP_JOB_CPU_PERCENT)
py -3 tools/capped.py --cpu 0 -- <cmd>
exit = the CHILD's own code; 125 = could not start, 126 = no Job Object (refuses to run uncapped)
```

It reuses the single ceiling implementation in the repo (`services/hidden_spawn` → Job Object,
`JOBOBJECT_CPU_RATE_CONTROL_HARD_CAP`), so there is no second copy of the Win32 plumbing.

**Measured defects found while building it:**
- A child spawned with a hidden `STARTUPINFO` does **not** inherit the console handles: its stdout was
  silently dropped (`print('HELLO')` produced nothing). Fixed by pumping the child's output in the
  launcher. `backend/tests/test_capped_launcher.py` pins it.
- My first membership probe asked "is this process in the job I just created here" (an empty job) and
  reported `IN_JOB False`. The correct question is `IsProcessInJob(hSelf, NULL, …)` = "in ANY job".

### 13.2 Ceiling measured on a real tree (this box)

```
6 identical ffmpeg encodes, one arm through the launcher at --cpu 20:
  via tools/capped.py --cpu 20:  wall 13.8 s   tree peak  0.6 % of the box
  no ceiling:                    wall  5.1 s   tree peak 14.7 % of the box
  => 2.73x wall for the same work, and the box keeps its headroom
```

### 13.3 Wired into the default path (a gate nobody runs is prose)

`package.json` now routes the heavy scripts through it: `test:unit`, `build`, `build-copy`,
`typecheck` all run as `py -3 tools/capped.py --cpu 40 -- …`. Verified by running the real one:
`py -3 tools/capped.py --cpu 40 -- node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json`
→ `capped: 40% CPU hard cap (Job Object)`, exit 0.

### 13.4 Still CANNOT-MEASURE

* `python -m pytest` invoked directly (not via npm) is not capped; only the npm scripts are. A shell
  alias is not a gate — if this must hold for every invocation, the ceiling belongs in `conftest.py`
  at import time, and that needs a measurement of its effect on the suite's own wall time first.

## 14. The daemon's passes now name their own cost (closing §12.5's CANNOT-MEASURE)

The DM asked for the **file:line** that produced 9.8 MB/s. `backend/logs/background.log` could not
answer because the periodic passes were silent — a burst that cannot name its own pass is unfixable.
`backend/background_server.py` now runs each periodic pass through `_measured_pass(name, fn)`, which
logs:

```
pass hygiene+retention: 3.1s read +42.0 MB write +0.4 MB (13.68 MB/s combined)
```

`_io_snapshot()` reads the process's own `psutil` counters, and when the host cannot measure them the
line says `(io CANNOT-MEASURE)` — never zero. Proof of the counter (not of the verdict):

```
pass synthetic-read-24MB: 0.0s read +24.0 MB write +0.0 MB (1600.00 MB/s combined)
```

Pinned by `backend/tests/test_background_pass_metrics.py` (a 12 MB read must report ≥ 11 MB; an
unmeasurable host must say CANNOT-MEASURE). The next DM about this daemon is answered by a log line —
`grep "pass " backend/logs/background.log` — instead of a guess.

Still open, deliberately: the passes started by `archive_scheduler`, `archive_watchdog` and
`entity_watch` run on their own threads and log their own work; wrapping their `start()` would measure
nothing. Their cadence is unchanged.

## 15. The gate's population widened to `tools/` and `scripts/` — and it caught itself

`TARGET_DIRS` was `backend/` only; the DM's class list covers *our* tooling too (a suite, a gate run, a
build). Widening it surfaced 35 findings and, in the process, three defects **in the detector**:

| detector defect | measured | fix |
|---|---|---|
| `ast.walk` counted as a directory walk | the gate flagged its own `_accum_capped` / `selftest` | recursive filesystem walks only (`rglob`, `os.walk`, `**` globs); `ast.*`/`xml.*` excluded |
| a one-directory listing counted as unbounded | 28 backend sites, all `iterdir`/`scandir` on owned cache roots | `iterdir`/`scandir`/non-`**` globs are bounded by that directory's entries — no longer findings |
| substring test for `from subprocess import run` | matched this file's own COMMENT about the pattern, so `census = run(...)` read as a process spawn | the module's real `ImportFrom` set is parsed and passed to the rule |

Fixed at source (not registered): `tools/delta_minimize.py` drained a dead pipe at 100 Hz → 50 ms
(`HOT-SLEEP` floor); `tools/perf_probe.py --cmd A B` had no ceiling → `--timeout` (default 1800 s),
passed as a literal kwarg so a reader and the detector both see it.

Registered with a number, because they are bounded by construction: `scripts/lib/hidden_exec.{run,
check_output}` (the scripts' funnel, forwards the caller's timeout), `tools/capped.py main` (win32 never
reaches that branch), `perf_probe.cmd_spy` (timeout via `hidden_kwargs`), `lawchecks.iter_source_files`
(repo source walk, three trees pruned), `delta_minimize.positive_report_commit` (one output dir),
`perf_offenders.analyse_tree` (the census itself, 156 files), `perf_probe.cmd_ab` (four fixed runs).

Result: `FINDINGS: 31 (accepted: 31, UNREGISTERED: 0, stale 0) VERDICT: PASS`, `--selftest` 26 arms.

## 16. Owner correction (2026-11-08, verbatim): *"tira os caps que apenas sao os mais 'sem sentido'. os outros, permita"*

A cap earns its place only if it removes a failure **without** removing a capability. Re-classified:

**REMOVED — they cost the product, not the box:**

| cap | why it was senseless |
|---|---|
| `read_audio` `-t 3600` | truncated audio past one hour → the transcript was silently incomplete. Data loss dressed as a memory bound. |
| downloads SSE queue `maxsize=256` with drop-oldest | could discard the **terminal** event → the UI stops at "loading" with no completion. This class of bound is a hang generator. |
| viewer chat queue `maxsize=128` with drop-oldest | dropped rows the viewer was reading. |
| job-object CPU **HARD_CAP 40 %** on every spawned child | throttled the product's own preview mux / HLS fetch / download. The job object stays for `KILL_ON_JOB_CLOSE`, which is correctness. |
| `background_download_kib` = 4096 KiB/s ceiling | throttled the owner's own downloads for a background niceness the owner never asked for. |
| `tools/capped.py` + npm-script wiring | a second way to run the suite that nobody asked for; deleted with its test. |

**KEPT — bounded by construction, no capability lost:** sidecar queue 1024 (backpressure, not loss),
32 warm / 4 backfill task ceilings (fan-out), `taskkill` / handshake timeouts, the static offender gate,
the `+X` pass instrumentation.

Registry entries for the reverted sites record the owner decision and the remaining bound.
Gate: `FINDINGS 34 / accepted 34 / UNREGISTERED 0 / stale 0 · PASS`; `test_hidden_spawn_job` 5 passed.

## 17. Owner report: *"acabei de abrir o localhost, fui num canal, cliquei em preview, e ta carregando infinito"*

Measured before touching anything, against the live dev stack (API pid 48760 on :7897, vite on :5173):

- `node scripts/verify-live-preview-3s.mjs` — `startup 1988`, `live#1 1956`, `live#2 1904`,
  `live:hover 1078`, `vod 3273 ms` (**FAIL**, over the 3 000 budget), `live#1:hold 20000 PLAYED THROUGH`.
  Host at measurement: **cpu 85-98 % of 20, 17-19 busy, disk latency 76 ms** — the arms were paying for
  someone else's CPU as much as for the product.
- The API answered `GET /api/previews/status` in 0.15 s, `/api/channels/live-status` in 0.04 s, so the
  server was alive; the stall is on the click's own chain, not the app's boot.
- `/api/live/{platform}` needs `login=`/`slug=`/`handle=` (a 400 without them) — not the hang.

**Cause of the flood he watched:** the Channels-tab warm effect walked **every** saved channel x 2 kinds
x 3 VODs — 45 channels produced up to **270 URLs**, sent in batches of 4 every 100 ms: a ~7 s chain of
`/api/preview/warm/batch` requests on mount, i.e. exactly the log he saw, and still running when he
clicked. This tree had already measured that race (2026-10-27: the click's POST sat 432-713 ms behind
warm traffic).

**Fix:** the boot wave is now bounded to `WARM_BOOT_CHANNEL_LIMIT = 3` channels (`src/App.tsx`). The rows
below the fold keep the two mechanisms that already existed — YouTube rows warm on viewport intersection
(`bindYoutubeChannelScrollWarm`) and Twitch VODs warm on the 350 ms hover that precedes a click — so the
bound removes traffic, not coverage. `tsc --noEmit` clean, `vitest src/App*` 20 passed.

### 17.1 What the flood and the "infinite" click actually were — three measurements

| probe (live stack, build of 2026-11-07) | result |
|---|---|
| `POST /api/preview/session` for the same Twitch VOD, direct | **0.16 s**, `kind=hls`, no resolve error |
| `url:card` arm — the owner's gesture, real Chromium | **475 ms to playing** (`net: live 437, vod 265, batch 116, session 83`) |
| `live#1 / live#2 / startup` arms | 1 831 / 1 297 / 1 827 ms |
| host during all of it | 78-98 % of 20 cores, 16-19 busy (another lane plus my own probes) |

So the shipped decision core plays. What the owner was paying for was **contention plus a warm queue
that outlived the click** (§17), and — critically — there was **no record** of his own click: every
`PREVIEW_TIMING` line went to a terminal only.

### 17.2 The record now exists

`backend/services/preview_timing.py` appends every event (server **and** client surfaces) to
`state/preview-timing.jsonl`, rotated at 2 MB, best-effort so it can never break a preview. Verified
against the live server (uvicorn reload picked the change up): a posted client event landed as

```json
{"ts":"2026-11-08T02:12:07","platform":"twitch","surface":"server","event":"session_created","server_ms":163,"sid":"035e54bc","detail":"kind=hls dash_window=False"}
```

Next occurrence: `tail state/preview-timing.jsonl` names the stage (create / resolve / first-segment /
client timeout) and its milliseconds instead of a spinner with no evidence.

## 18. The owner's bug, reproduced on his own screen, and closed

Owner, 2026-11-08: *"youtube aparentemente é o unico que fica carregando pra sempre. o resto kick e twitch funciona."*

**Measured with clicks in his browser** (CDP attach to the tab he was looking at, `localhost:5173`):

| gesture | result |
|---|---|
| CANAIS → kingsman265_twitch → PREVIEW | `master.m3u8` 404, 404, then 200 → **frame at 4 055 ms** |
| same gesture on a cached row | 3× `206 /api/previews/<id>/media` → **frame at 607 ms** |
| PREVIEW on a row after a reload | no request at all (the row's control had not rendered yet) |

**Root cause of the YouTube-only spin** — measured in-process, same URL, two seconds apart:

| session | entry URL `expire` | playback | result |
|---|---|---|---|
| fresh resolve | +18 547 s (valid) | 2.13 s | **200**, `ftyp` |
| **warm snapshot (same unexpired URL)** | +18 545 s | 1.93 s | **HTTP 403** |

A googlevideo playback URL is **single-use**. The warm wave spends it; the click receives
the spent one. `_open_upstream_stream` then refreshes, but `_remap_youtube_url_after_refresh`
only answers when the failed URL is one of the new variant entries — for a progressive
session it answered **None**, the 403 was raised, and the player retried the same dead
session forever. Kick and Twitch have no such single-use URL, which is exactly why they work.

**Fixes landed (backend):**

1. `proxy.py` keeps a bounded registry of playback URLs already handed upstream (`_mark_entry_spent`
   / `_entry_is_spent`, 512 entries) — a spent URL is never handed to the player again.
2. On a spent URL the proxy serves the **local muxed file first** (`mux_file_if_ready`) and only
   then refreshes. Measured: four spent-URL playbacks went **15.4 / 7.5 / 2.3 / 12.1 s → 2.27 /
   2.23 / 2.38 s**, all `200` with an `ftyp` box.
3. The 403 branch falls back to the refreshed `session.entry_url` when the remap returns `None` —
   the hole that made the retry loop infinite.

**Gate:** `scripts/verify-click-5s.mjs` — clicks only, 5 000 ms budget, `--cdp <port>` attaches to the
owner's own browser (owner order: *"para de abrir a porra do novo chrome"*, *"usa a mesma janela"*),
`--parallel 5` measures five concurrent tiles in the single app window. Exit 2 on a missed click,
3 when the instrument (not the product) failed. It exists because every earlier probe of this tree
was green while his click spun: the probes created fresh sessions, his click reused a warm one.

## 19. "YOUTUBE KEEPS LOADING FOREVER" — the mechanism, and the close

Owner, 2026-11-08: *"youtube aparentemente é o unico que fica carregando pra sempre. o resto kick e
twitch funciona."* and *"É PRA TU FECHAR OQ TU NAO CONSEGUI."*

**The loop, captured with a stack hook in the live page** (`window.fetch` patched from the page,
attached to the owner's own browser):

```
at TwitchAdBlockLoader.load (src/twitchAdBlock.ts:115)
at PlaylistLoader.load (hls.js) -> onManifestLoading -> _Hls.emit -> _Hls.trigger ...
```

`ChannelExplorePopup` installs the **Twitch ad-stripping pLoader for every platform**. On a YouTube
preview the session is `progressive`, so `/api/preview/hls/<sid>/master.m3u8` answers
**409 "Preview session is progressive - use stream.mp4"** by design. The pLoader turned that into a
bare `throw new Error("HTTP 409")` — **no `response.code`**, so the app's 409 recovery could never
see it — and the popup's `onError` answered a fatal network error with
`loadSource(playbackUrl)` **immediately, with no backoff and no cap**.

Measured on his screen, YouTube row `titiltei` / `ch_mrafykd6`:

| attempt | `409 master.m3u8` in 15 s | first frame |
|---|---|---|
| before | **1 435** | never (spinner) |
| after gating the loader to Twitch | **1 622** | never |
| after the 409 → `stream.mp4` switch | **1** | **1 037 ms** |

**Changes:**

- `src/twitchAdBlock.ts` — a non-2xx now goes through `callbacks.onError` **with** `response.code`
  and `networkDetails`, instead of a bare throw that hls.js cannot attribute.
- `src/ChannelExplorePopup.tsx` — the ad-stripping loader is installed **only for Twitch**
  (`platform === 'twitch'`); a `409` on our own master switches the source to
  `stream.mp4` (`kind: 'progressive'`) **once per attach**, with no re-read of the session body
  (that re-read raced the flip and burned the one switch); other network fatals get a **bounded**
  reload budget of 3, then the error UI.
- `src/App.tsx` — same 409 → `stream.mp4` switch on the main player's fatal path.

**Verified after the change, in his window, clicks only:**

| gesture | result |
|---|---|
| CANAIS → titiltei (YouTube) → PREVIEW | **1 037 ms**, 1 × 409, then `206 stream.mp4` |
| CANAIS → kingsman265_twitch → PREVIEW | **1 410 ms**, `200 master.m3u8` → `200` segments |
| `vitest run src/twitchAdBlock src/previewPlayerUtils.test.ts src/ChannelExplorePopup.test.tsx` | **81 passed (3 files)** |
| `vitest run` (whole suite) | **93 files / 1 371 tests passed**, 273 s |
| `tsc --noEmit` | clean |
| `vite build` + copy to `backend/static` | built, 1 523 kB main chunk |

**Kick post-change: UNMEASURED.** The app tab in the owner's browser is closed (his open tabs are
YouTube and `twitch.tv/1worst`), and the standing order forbids opening another Chrome window or
tabs. What the change does to Kick is only this: the pLoader it used to receive was a pass-through
for Kick playlists (`stripTwitchAdSegments` returns the input unchanged when there is no
`#EXT-X-DATERANGE` ad signifier), so Kick now runs hls.js's stock playlist loader. The Twitch arm
still gets the loader and still measured 1 410 ms.

## 20. My own regression: the retry cap that killed old VODs

Owner, 2026-11-08: *"youtube carregando bem agora, mas videos 'antigos' nao carregam direito, e ainda
assim para e da erro de playback failed try again dps de alguns segundos."*

**Cause, mine:** `ChannelExplorePopup`'s fatal network path got `if (networkReloads >= 3) -> error`.
A window-HLS VOD legitimately needs several `loadSource()` reloads while its mux fills and its
segment URLs go stale — measured in this same run: the master answered `404` and then `200` on the
first retry. Three was reached inside two seconds, so the preview died exactly as he described.

**Fix:** the cap is now a **30 s time budget** with a growing delay (250 ms × n, capped at 2 s), and
the reload is skipped if the hls instance was already replaced.

**Measured after the fix** (his window, YouTube channel `titiltei`, an old VOD row):

| | result |
|---|---|
| master | `404` then `200` (one reload, as designed) |
| first frame | **4 469 ms** |
| after 8 s | `currentTime` 9.66 s → **17.67 s**, readyState 4, paused=false |
| error UI | **none** |

The 4.5 s is the cold old-VOD path (a `404` master retry costs ~0.4 s, the rest is the mux). It is
above the 3 000 ms goal and stays on the board.

## 21. YouTube was starting with a DUB, and the loop was in three places

Owner, 2026-11-08: *"a porra do youtube ta iniciando com dublagem EM ESPANHOL."*

Measured on `watch?v=qwujrEgoPk4` ("Como brasileiros conseguiram emplacar em Hollywood"): its
audio tracks exist **twice over**, and the dub is the BIGGER one —

| track | bitrate | note |
|---|---|---|
| pt-BR original (`140-drc`, `251-drc`) | 129.5 / 118.3 kbps | `Portuguese (BR) original` |
| en-US dub (`250-0`) | 78.8 kbps | `English (US), low` |

Every picker in the tree ranked by **bitrate**, and on videos where the dub is the fatter track that
means the dub wins. They also only detected a dub through `isAutoDubbed`, which the player response
does not always set — the reliable marker is `acont=dubbed-auto` in the stream URL.

Fixed in three places, one rule: **original > unmarked > dub, bitrate only inside a tier.**

| file | what changed |
|---|---|
| `backend/services/ytdlp_hls.py` | `youtube_audio_track_rank()` + `_resolve_youtube_audio_format` sorts by it |
| `backend/services/youtube_innertube.py` | `_audio_acont()` + `_is_auto_dubbed_audio()` reads `acont`/`audioTrack`; `_is_original_audio()` exists; `_pick_best_audio_format` prefers it |
| `backend/services/youtube_innertube.py` | `_dedupe_youtube_formats._score` puts the audio tier FIRST, so a `dubbed-auto` muxed/progressive stream can never win |

**Proved on real metadata, not on a table:**

- `resolve_stream_info(qwujrEgoPk4)` → `kind=progressive audio_id=audio-251 acont=original`, entry URL
  `acont=-` (unmarked = default = original). Two assertions, both green.
- yt-dlp's own format list through `youtube_audio_track_rank` → top four are all
  `Portuguese (BR) original`; the `140-3` "original (default)" track wins. Before the change the pick
  was `250-0` (English, 78.8 kbps).

## 22. `403 /api/session/cookies/token` — 151 in the log, and it was asking for the token to read the token

The API log carried **151** `403` on this route (owner's box, 2026-11-08). Cause: the endpoint exists
so the extension can LEARN the token (`_extension_origin`), but the app's own Settings panel calls it
with no token — the same pairing deadlock the module documents for the extension, still true for the
app. `_require_bridge_auth` rejected it and the UI swallowed the error, so the field never filled.

Fixed: a loopback request that already passed `_require_loopback` is served the token (it can read
`settings.json` where the token lives — the argument `_extension_origin` already makes). Every WRITE
(`/cookies`, `/clear`, `/pull`) still requires the token.

Proved: `GET http://127.0.0.1:7897/api/session/cookies/token` → **200**,
`{"token":"76f97a55-…"}`. Before: 403.
