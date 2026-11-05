# VOD.RIP — optimization audit, merged (2026-11-05)

Two audits, two instruments, one box. This file merges them, marks every row with what actually
happened to it, and states which findings the two lanes independently corroborated, which one lane got
wrong, and what is left.

| source | instrument | what it can see | rows |
|---|---|---|---|
| `runs/optimization-static.md` | code reading + greppable populations + targeted timings | where cost is PAID and how often | 30 (PS01-PS30) |
| `runs/optimization-runtime.md` | a real server, 10 real live sessions, `-X importtime`, census, K fan-out | what the cost IS at runtime | 20 (R01-R20) |

Rulers used by both: the owner's falsifier (`node scripts/verify-live-preview-3s.mjs`, limit 3 000 ms),
`I:/!manager/tools/performance-gate.py` (machine load, pinned to `I:`), and — added today —
`I:\!watcher` (the 24/7 governor: mood, presence, stall windows, per-pid class).

---

## 1. Fixed today (with the control that watched it)

| row | defect | fix | control pair |
|---|---|---|---|
| **PS01 + R19** (same defect, found twice, independently) | `disk_hygiene.sweep_orphaned_temps` deleted **every** `kd_preview` subdir older than 24 h, including `full_mux_cache` (7-day TTL) and `prog_head` | `_PREVIEW_CACHE_DIRS` fence (`9d5acc29`) | new test RED (`assert 3 == 1`) with the `continue` removed; app log proves the production behaviour: `Disk hygiene: removed 5174 stale items {kd_preview: 5174}` at 23:54:07, 7 s after boot |
| **R01** | `sanitize_ytdlp_opts` pinged the POT server **twice** per yt-dlp call, 1.5 s timeout each → 3 004.6 ms of a 5 622 ms `import app` on a cold boot | one ping, memoised 30 s up / 5 s down (`4940e4bc`) | pre-fix double ping reinstalled → `assert 2 == 1` RED; memo-expiry arm proves a recovered server is still seen |
| **PS13** | `snapshot_store._MAX_FILES` had **no caller** and `prune` globbed `*.json`, so `<name>.json.tmp` from a crashed write was immortal | amortised prune from `save` (1 glob / 32 writes) + `*.json.tmp` reap (`388dc429`) | both arms RED before (`6 != 3`, tmp survived), GREEN after |
| **PS14** | `_media_playlist_is_ll` — 0 callers, and it fetched a whole upstream playlist to answer a substring | deleted (`457a8e0c`) | `grep` shows no remaining reference; preview-selection law 5 passed |
| **PS21** | `tools/perf_probe.py` imported POSIX-only `resource` inside `cmd_ab` → **every** A/B run on Windows died with `ModuleNotFoundError`; the A/B ruler itself was unusable | dead import removed | real run: A/B/B/A, 4 subprocess pairs |
| **PS17** (partial) | repo `tmp/` had grown to 117.2 MB / 2 206 files of one-off probes and dumps | 71.1 MB / 226 files deleted + 19.7 MB of `__pycache__`/`.pytest_cache` | byte-counted before/after; probe SOURCES kept because receipts cite them as evidence paths |
| **PS29** (partial) | 441 `ponytail:` markers across 120 files referenced a rule pack the owner ordered deleted | markers stripped, comment text kept; the rule pack itself removed from `.github/copilot-instructions.md` | `tsc --noEmit` 0, `ast.parse` 0 errors, vitest 82 passed, pytest 6 passed, grep 0 |

Also landed today, outside the two audits: §146 a settings-read lease (one lock lease, not one per
read; 8×25-thread test), §147 two new governor routes (`/why`, `/admission`) + the skills that use
them, §150 below, §151/§152 the gate runs.

## 2. Refuted

| row | claim | why it is wrong |
|---|---|---|
| **R09** | "0 of 10 live sessions emitted any create-side timing line" | the line exists and fires: **7** `event=session_created` lines in one gate run. The lane grepped `event=session_created.*platform=Twitch.*surface=server`, but the emitted order is `platform=… surface=… event=…`, so that pattern cannot match. What IS true is narrower: no create timing above 500 ms (`TIMED` is conditional) and nothing at all on the player's segment path (`session.py:3903 open_segment_proxy`). |

## 3. Corroborated (two instruments, same object)

| finding | static lane | runtime lane |
|---|---|---|
| the preview warm tier does not survive a boot | PS01 (code + two `du` two minutes apart) | R19 (`preview_root()` listing + the boot log line) — same 5 174 count |
| per-fragment double buffering + a full disk write after the client already got the bytes | PS03 (code) | R11 (1.91-2.13 MB written per Twitch session, 0.37-0.41 MB per YouTube) |
| the playlist body is parsed three times per warm | PS05 (16.9 + 18.0 + 1.3 ms measured) | R07/R08 (hop tables show `upstream_playlist` + `playlist_refresh` as separate server events) |
| a transcribe job leaves hundreds of MB in `%TEMP%` and only a boot reaps it | PS16 (code) | R13 (431 MiB `audio.wav` per job, still there the next morning) |

## 4. Open, ordered by how much of the 3 000 ms budget they can move

| # | row | the cost | why it is first |
|---|---|---|---|
| 1 | ~~**R10**~~ **DONE 0ea7267f** | the player's own segment request (`open_segment_proxy`) emitted no `PREVIEW_TIMING` — every `segment_serve` came from `hls._note_seg`, a different caller | fixed and it paid immediately: first instrumented run carried `server_ms=4532 ttfb_ms=891 body_ms=3641` — a 3.6 s body stall on the player's own path (§153) |
| 2 | ~~**R15**~~ **DONE 90f23c40** | two defects behind one row, both measured by cProfile on 2026-11-05: (a) `load_best_browser_session` walked every browser profile — 19 `_find_files`, 31 190 `os._walk` entries, 4 browsers — for **5.5 s of a 10.6 s cold resolve**, silently; (b) `_yt_live_probe` returned the same `None` for "InnerTube says not live" and "InnerTube failed", so a yt-dlp backoff latch could answer `not_started: True` for a channel that was ON AIR | stale cookies are now served and refreshed by one background thread (resolve with an expired cache: 5.39 s -> **0.26 s**); a failed probe answers "unknown - retrying" and is never memoised (two tests, one per direction) |
| 3 | ~~**PS02**~~ **DONE ee8129a0 + 24aae46d** | 5 171 orphan `[0-9a-f]{16}` session dirs against an empty registry; the reaper iterates in-memory sessions only | the same mechanism as PS01 pointed the other way. **The dangerous half is closed**: the boot sweep judged a directory by its own mtime, so a session that had been playing for 24 h+ (children written every few seconds, parent mtime frozen) was deleted under a running player - it now uses the child-aware predicate (control: fresh-child dir removed before the fix, kept after). **And it now runs every 6 h instead of once per process** (`run_periodic_hygiene`; witness on a live server with a 5 s interval: a planted 25 h dead dir was swept at the next tick while its fresh-child sibling survived) |
| 4 | **PS18** | prefetch budget 1.2 GB on a volume 95 % full (27 GB free of 517) | warm tier + prefetch both fight for the same disk; §148 makes the tier actually persist, which makes this budget real |
| 5 | **R02** | a 200.5 ms network `assert` at import (`youtube_pot_service.py:632`) | boot cost, paid before the first paint of the startup arm |
| 6 | **PS06/PS24/PS05** | ~36 ms of duplicate playlist work + a full `iterdir`+`stat`+`sort` per write at the 100 MB cache cap | 1.2 % of the budget each — real but not the lever |
| 7 | **PS04/PS08/PS09/PS10/PS11** | unbounded `resource_map`, cache-bypassing fetches, 2 threads per buffered fetch, 50 Hz and 200 ms polls | measurable waste, each below the noise of one arm |
| 8 | **R04/R17/R18/R20** | 96 threads / 1 647 handles / 861 MB private idle; 11 pools with 109 workers; no queue-depth counter | a leak-vs-plateau question that needs a 100-session soak |
| 9 | **PS07/PS15/PS16** | 2 Hz `/status` poll, 11 `setInterval` sites, 250 ms postMessage polls | client CPU that competes with the click |
| 10 | **PS03/PS12/PS19/PS22/PS23/PS25/PS26/PS27/PS28/PS30** | doubles-in-RAM, stale cache key, magic latency constants, log-only audit regex, 27 bare `except: pass`, import-in-loop, glob budget, 5 SQL reads per panel row, no prefetch-hit evidence | unchanged, documented, not touched |

## 5. What the merged picture says about the goal

1. **The warm half of the budget was being deleted by the product itself** (PS01/R19). §148 stops the
   deletion; it does not recreate the tier, so proving the win needs click → restart → click. Today's
   live root holds 4 entries with `full_mux_cache` absent — the benefit is **unverified, not disproved**.
2. **The cold half is dominated by machines, not code.** Three gate runs of one build: live#1
   594 / 5 684 / 528 ms with the governor reporting 224 stall windows, 162.5 s of stall and a 10 s
   scheduler gap in the same window. The five timing arms were under 3 000 ms in 2 of 3 runs; the one
   that crossed it did so inside a 10 s machine gap.
3. **The one reproducible product defect left in the gate is `live#1:hold`** — the arm that asks
   whether the preview *keeps* playing. Frozen in 2 of 3 runs, with the server still refreshing
   playlists and the browser no longer asking for segments. That is where the next hour belongs.
4. **Instrumentation gaps precede every remaining argument.** R10 (segment path) and R09's narrow real
   half (no create timing above 500 ms) mean a server-side regression can ship green. Two log lines
   would close both.
